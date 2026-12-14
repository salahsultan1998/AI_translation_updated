"""Background translation engine, independent of Flask and browser state."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import nullcontext
import csv
import json
import logging
import math
import os
from pathlib import Path
import re
import time
import threading

import requests

from . import provider_runtime
from .batch_grouping import related_groups
from .protected_text import ProtectionError, validate_protected, visible_text
from .resources import load_resources as _resources
from .settings import DEFAULT_BATCH_SIZE
from .translation_state import Checkpoint, TranslationValidationError, check_cancelled, fingerprint, output_lock
from .projects import load_prompt_pair, validate_direction
from .spreadsheets import read_mapped_rows, write_translations

_PROTECTED_INSTRUCTIONS = (
    "Keep each game's tags, placeholders and controls exactly as written, including their counts, "
    "attributes and nesting. Preserve literal game controls such as #n and \\n. Actual line breaks "
    "may be adjusted for readability. Keep unnumbered arguments in order. Named or numbered "
    "arguments may move with the target language's grammar if their meaning and tag scope stay intact. "
    "When a placeholder is part of a game identifier such as S{1} or VIP{level}, keep the entire "
    "identifier together and position it with its translated label. Do not add new tags or placeholders."
)
_REPAIR_INSTRUCTIONS = (
    "Retranslate these rows from source_text. Use draft_text and issue to see what failed validation. "
    "Correct the reported issue, keep appropriate terminology and follow the supplied context. "
    "Return the usual translations JSON."
)
_MAX_BATCH_SIZE = 50
_ENGLISH_SPACING = re.compile(r'[^\S\r\n\v\f\x85\u2028\u2029]+')
_ENGLISH_PUNCTUATION = str.maketrans({'‘': "'", '’': "'", '‐': '-', '‑': '-'})
_CASE_SENSITIVE_SOURCE = re.compile(r'\[case-sensitive\]', re.IGNORECASE)


def _english_glossary_text(text):
    return _ENGLISH_SPACING.sub(' ', text.translate(_ENGLISH_PUNCTUATION))


def _english_glossary_pattern(text):
    # Keep contractions and hyphenated words intact, while allowing a possessive suffix.
    return re.compile(r"(?<!\w)(?<!\w['-])" + re.escape(text) + r"(?!\w)(?!-\w)(?!'(?![sS]\b)\w)")


class _ContextIndex:
    def __init__(self, terms, memory, source_language='chinese'):
        self.terms, self.memory = terms, memory
        self.english_terms = None
        if source_language == 'english':
            self.english_terms = {}
            for term, value in terms.items():
                spelling = _english_glossary_text(term)
                if not spelling.strip():
                    continue
                ordinary, exact = self.english_terms.setdefault(spelling.casefold(), ([], {}))
                for row in self._variants(value):
                    note = row.get('note') or ''
                    entry = dict(row, source_term=term, note=_CASE_SENSITIVE_SOURCE.sub('', note).strip())
                    if _CASE_SENSITIVE_SOURCE.search(note):
                        entry['exact_case'] = True
                        exact.setdefault(_english_glossary_pattern(spelling), []).append(entry)
                    else:
                        ordinary.append(entry)
            self.english_patterns = {key: _english_glossary_pattern(key) for key in self.english_terms}
        self.sources = []
        self.scoped_sources = {}
        for source, value in memory.items():
            options = self._variants(value)
            if any(not self._scoped(row) for row in options):
                self.sources.append(source)
            for row in options:
                if row.get('scene'):
                    self.scoped_sources.setdefault(row['scene'].casefold(), set()).add(source)
                if row.get('string_key'):
                    self.scoped_sources.setdefault(row['string_key'], set()).add(source)
        self.automaton = None
        self.rapid = None
        try:
            import ahocorasick
            keys = self.english_terms if self.english_terms is not None else terms
            if keys:
                self.automaton = ahocorasick.Automaton()
                for term in keys:
                    if term:
                        self.automaton.add_word(term, term)
                if len(self.automaton):
                    self.automaton.make_automaton()
                else:
                    self.automaton = None
        except ImportError:
            pass
        try:
            from rapidfuzz import process, fuzz
            self.rapid = (process, fuzz)
        except ImportError:
            pass
        self._references = {}

    @staticmethod
    def _variants(value):
        if isinstance(value, list):
            return value
        if isinstance(value, str):
            return [{'target': value, 'verified': True}]
        return [value] if isinstance(value, dict) else []

    @staticmethod
    def _scoped(row):
        return row.get('scene') or row.get('string_key')

    def _applicable(self, value, context):
        variants = self._variants(value)
        if context:
            keys = [row for row in variants if row.get('string_key') == context]
            if keys:
                return keys
            scene = context.casefold()
            matches = [row for row in variants if row.get('scene', '').casefold() == scene]
            if matches:
                return matches
        return [row for row in variants if not self._scoped(row)]

    def _term_matches(self, source, context):
        if self.english_terms is not None:
            yield from self._english_term_matches(source, context)
            return
        matches = (term for _, term in self.automaton.iter(source)) if self.automaton else (
            term for term in self.terms if term and term in source)
        for term in matches:
            for row in self._applicable(self.terms[term], context):
                yield term, row

    def _english_term_matches(self, source, context):
        text = _english_glossary_text(visible_text(source, control_separator='\n'))
        folded = text.casefold()
        if self.automaton:
            matches = {key for end, key in self.automaton.iter(folded)
                       if self.english_patterns[key].match(folded, end + 1 - len(key))}
        else:
            matches = {key for key, pattern in self.english_patterns.items() if pattern.search(folded)}
        for key in matches:
            ordinary, exact = self.english_terms[key]
            remainder = text
            for pattern, entries in exact.items():
                if not pattern.search(text):
                    continue
                selected = [row for row in self._applicable(ordinary + entries, context) if row.get('exact_case')]
                if selected:
                    # Reserve the matching spelling without hiding a separate ordinary occurrence.
                    remainder = pattern.sub('\n', remainder)
                    for row in selected:
                        yield row['source_term'], row
            if ordinary and (remainder == text or self.english_patterns[key].search(remainder.casefold())):
                for row in self._applicable(ordinary, context):
                    yield row['source_term'], row

    def exact_target(self, source):
        options = self._variants(self.memory.get(source))
        if (len(options) == 1 and options[0].get('verified') and not self._scoped(options[0])
                and not any(self._term_matches(source, ''))):
            return options[0]['target']
        return None

    def references(self, source, context=''):
        key = source, context
        if key in self._references:
            return self._references[key]
        terms = set()
        for term, row in self._term_matches(source, context):
            note = row.get('note')
            terms.add(f"{term} : {row['target']}" + (f" (Rule: {note})" if note else ""))
        sources = self.sources
        if context:
            specific = self.scoped_sources.get(context, set()) | self.scoped_sources.get(context.casefold(), set())
            if specific:
                sources = list(dict.fromkeys([*sorted(specific), *sources]))
        if self._applicable(self.memory.get(source), context):
            memory_matches = [source]
        elif self.rapid:
            process, fuzz = self.rapid
            memory_matches = [value for value, _, _ in process.extract(
                source, sources, scorer=fuzz.WRatio, limit=2, score_cutoff=85)]
        else:
            from difflib import get_close_matches
            memory_matches = get_close_matches(source, sources, n=2, cutoff=.85)
        memories = set()
        for match in memory_matches:
            targets = {row['target'] for row in self._applicable(self.memory[match], context)}
            if len(targets) == 1:
                memories.add(f"{match} -> {targets.pop()}")
        result = terms, memories
        if len(self._references) >= 256:
            self._references.pop(next(iter(self._references)))
        self._references[key] = result
        return result

    def build(self, rows):
        pieces, found_terms, found_memory = [], {}, {}
        for row_id, source, context in rows:
            terms, memory = self.references(source, context)
            for target, references in ((found_terms, terms), (found_memory, memory)):
                for reference in references:
                    target.setdefault(reference, []).append(str(row_id))
        for heading, references in (("GLOSSARY TERMS", found_terms), ("TRANSLATION MEMORY", found_memory)):
            if references:
                lines = [f"- [rows {','.join(ids)}] {reference}" for reference, ids in sorted(references.items())]
                pieces.append(f"### {heading}:\n" + "\n".join(lines))
        return "\n\n".join(pieces)


def _timing(settings, step, **values):
    logging.getLogger(__name__).info('[timing] job=%s step=%s %s',
        settings.get('_job_id', 'standalone'), step,
        ' '.join(f'{key}={value}' for key, value in values.items()))


def _call_model(rows, system_prompt, target_language, context, settings):
    prepared_at = time.perf_counter()
    data = _request_data(rows, system_prompt, target_language, context, settings)
    _timing(settings, "prepare_request", seconds=f"{time.perf_counter() - prepared_at:.4f}", rows=len(rows))
    logger = logging.getLogger(__name__)
    job_id = settings.get('_job_id', 'standalone')
    messages = data['messages']
    logger.info('[prompt] job=%s rows=%s system_chars=%s user_chars=%s total_chars=%s estimated_input_tokens=%s',
                job_id, len(rows), len(messages[0]['content']), len(messages[1]['content']),
                sum(len(item['content']) for item in messages),
                sum(_estimate_tokens(item['content']) + 8 for item in messages))
    if os.getenv('TRANSLATION_LOG_PROMPTS', 'true').lower() in {'1', 'true', 'yes', 'on'}:
        for item in messages:
            logger.info('[prompt] job=%s role=%s BEGIN\n%s\n[prompt] job=%s role=%s END',
                        job_id, item['role'], item['content'], job_id, item['role'])
    key = os.environ.get("OPENROUTER_API_KEY")
    if not key:
        raise ValueError("未配置翻译服务密钥")
    endpoint = os.getenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1").rstrip("/") + "/chat/completions"
    model = data['model']
    fallback = os.getenv("OPENROUTER_FALLBACK_MODEL", model)
    response = None
    transient_statuses = {429, 500, 502, 503, 504}
    attempts = 1 if settings.get('_repairs') else 3
    for attempt in range(attempts):
        check_cancelled(settings)
        waiting = time.perf_counter()
        sent = None
        status, usage = None, {}
        try:
            with provider_runtime.request_slot(settings):
                check_cancelled(settings)
                sent = time.perf_counter()
                _timing(settings, 'request_start', attempt=attempt + 1, model=data['model'],
                        rows=len(rows), reasoning_enabled=data['reasoning']['enabled'],
                        slot_wait_seconds=f'{sent - waiting:.4f}')
                response = provider_runtime.post(endpoint, headers={"Authorization": f"Bearer {key}"},
                                                 json=data, timeout=(10, 90))
            status = response.status_code
            if status < 400:
                try:
                    body = response.json()
                    if not isinstance(body, dict):
                        raise ValueError
                except ValueError:
                    raise ValueError('翻译服务返回的格式无效') from None
                raw_usage = body.get('usage')
                if isinstance(raw_usage, dict):
                    usage = {key: value for key, value in raw_usage.items()
                             if key in {'prompt_tokens', 'completion_tokens'}
                             and type(value) is int and value >= 0}
                break
            if status not in transient_statuses:
                raise RuntimeError(f"翻译服务拒绝请求（HTTP {status}），请检查模型和服务配置")
            if attempt == attempts - 1:
                raise RuntimeError(f"翻译服务暂不可用（HTTP {status}），请稍后重试")
        except requests.ConnectTimeout:
            if attempt == attempts - 1:
                raise RuntimeError("无法连接翻译服务，请稍后重试") from None
        except requests.ReadTimeout:
            # An uncertain, potentially charged request is never replayed automatically.
            raise RuntimeError("翻译服务响应超时，请检查网络后重新提交") from None
        except requests.RequestException:
            raise RuntimeError("翻译服务连接中断，请检查网络后重新提交") from None
        finally:
            if sent is not None:
                _timing(settings, 'request_end', attempt=attempt + 1, status=status,
                        seconds=f'{time.perf_counter() - sent:.4f}', **usage)
            record = settings.get('_record_request')
            if record and sent is not None:
                record({'seconds': time.perf_counter() - sent, 'wait_seconds': sent - waiting,
                        'status': status, 'usage': usage})
        if attempt == 1 and fallback != model:
            data["model"] = fallback
        delay = 2 ** attempt
        if response is not None and status == 429:
            try:
                delay = max(delay, min(30, float(response.headers.get('Retry-After', '0'))))
            except (ValueError, TypeError):
                pass
        _timing(settings, 'retry_wait', seconds=delay)
        event = settings.get('_cancel_event')
        if event is None:
            time.sleep(delay)
        elif event.wait(delay):
            check_cancelled(settings)
    try:
        content = body["choices"][0]["message"]["content"]
        content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content.strip(), flags=re.IGNORECASE)
        return json.loads(content)["translations"]
    except (ValueError, TypeError, KeyError, IndexError, AttributeError):
        raise ValueError("翻译服务返回的格式无效") from None


def _request_data(rows, system_prompt, target_language, context, settings):
    model = settings.get("model") or os.getenv("OPENROUTER_MODEL", "qwen/qwen3.6-flash")
    payload_rows = [{"row_id": row_id, "source_text": source, "context": ctx} for row_id, source, ctx in rows]
    instruction = settings.get("instructions", "")
    temporary = settings.get('custom_instructions', '').strip()
    row_scope = 'Use each reference only for the listed row IDs.\n' if context else ''
    user = (f"### TARGET LANGUAGE: {target_language}\n\n### REFERENCE CONTEXT:\n{row_scope}{context}\n\n"
            f"### INSTRUCTIONS:\n{instruction}\n\n")
    if temporary:
        user += f'### TEMPORARY INSTRUCTIONS:\n{temporary}\n\n'
    user += _PROTECTED_INSTRUCTIONS + '\n\n'
    if groups := settings.get('_related_groups'):
        user += (
            "Keep terminology consistent for the same concept within each related row group. "
            "Respect each row's context, meaning and grammar. "
            f"Related row IDs: {json.dumps(groups)}\n\n"
        )
    repairs = settings.get('_repairs')
    if repairs:
        user += _REPAIR_INSTRUCTIONS + '\n\n'
        for item in payload_rows:
            item.update(repairs[item['row_id']])
    user += '### SOURCE TEXT:\n' + json.dumps(payload_rows, ensure_ascii=False)
    system = system_prompt
    return {"model": model, "messages": [{"role": "system", "content": system},
            {"role": "user", "content": user}], "temperature": 0.2,
            "response_format": {"type": "json_object"},
            "reasoning": {"enabled": False},
            "max_tokens": settings.get('_output_budget', 4000)}


def _response_by_row(row_ids, response):
    if not isinstance(response, list):
        raise ValueError("翻译结果格式无效")
    by_row = {}
    duplicates = set()
    for item in response:
        if not isinstance(item, dict) or type(item.get("row_id")) is not int:
            raise ValueError("翻译结果行号无效")
        row_id, text = item["row_id"], item.get("translated_text")
        if row_id not in row_ids:
            raise ValueError("翻译结果行号无效")
        if row_id in by_row:
            duplicates.add(row_id)
        by_row[row_id] = text if isinstance(text, str) else ''
    return by_row, duplicates


def _check_saved_rows(rows, response):
    expected = {row[0]: row[1] for row in rows}
    output, duplicates = _response_by_row(expected.keys(), response)
    if duplicates or output.keys() != expected.keys() or any(not text.strip() for text in output.values()):
        raise ValueError("翻译结果缺失、重复或为空")
    for row_id, text in output.items():
        validate_protected(expected[row_id], text)
    return output


def _validate_rows(rows, response):
    by_row, duplicates = _response_by_row({row_id for row_id, _, _ in rows}, response)
    output, failures = {}, {}
    for row_id, source, _ in rows:
        draft = by_row.get(row_id, '')
        if row_id in duplicates or not draft.strip():
            failures[row_id] = {'draft_text': '', 'issue': '翻译结果缺失、重复或为空'}
            continue
        try:
            validate_protected(source, draft)
        except ProtectionError as error:
            failures[row_id] = {'draft_text': draft, 'issue': str(error)}
        else:
            output[row_id] = draft
    if failures:
        print('\n'.join(f'第 {row_id + 1} 行校对失败：{failure["issue"]}；文本：{failure["draft_text"]!r}' for row_id, failure in failures.items()), flush=True)
    return output, failures


def _estimate_tokens(text):
    # A language-aware heuristic, not a model tokenizer. Leave ample room for
    # target expansion; provider usage is recorded separately when available.
    return math.ceil(sum(.25 if ord(char) < 128 else 1 for char in text))


def _output_estimate(rows):
    return sum(2 * _estimate_tokens(source) + 48 for _, source, _ in rows)


def _prepare_batches(rows, batch_size, smart):
    unique, seen, aliases = [], {}, {}
    for row_id, source, context in rows:
        key = (source, context)
        if key in seen:
            aliases[row_id] = seen[key]
        else:
            seen[key] = row_id
            unique.append((row_id, source, context))
    groups = related_groups(unique) if smart else ((row,) for row in unique)
    return [batch for batch, _ in _iter_batches(groups, batch_size, smart)], aliases


def _iter_batches(groups, batch_size, smart):
    budget = provider_runtime.int_setting('TRANSLATION_OUTPUT_TOKEN_BUDGET', 4000, 256, 32000)
    batch, boundaries, output_tokens = [], [], 0
    for group in groups:
        for start in range(0, len(group), _MAX_BATCH_SIZE):
            chunk = group[start:start + _MAX_BATCH_SIZE]
            tokens = _output_estimate(chunk) if smart else 0
            if batch and (len(batch) + len(chunk) > batch_size or output_tokens + tokens > budget):
                yield batch, boundaries
                batch, boundaries, output_tokens = [], [], 0
            if batch:
                boundaries.append(len(batch))
            batch.extend(chunk)
            output_tokens += tokens
    if batch:
        yield batch, boundaries


def _fits_budget(rows, prompt, language, context, settings, input_budget):
    data = _request_data(rows, prompt, language, context, settings)
    input_tokens = sum(_estimate_tokens(item['content']) + 8 for item in data['messages'])
    return input_tokens <= input_budget and _output_estimate(rows) <= settings['_output_budget']


def _budget_batches(batch, boundaries, build_context, prompt, language, settings, input_budget, row_issues=None):
    context = build_context(batch)
    edges = [0, *boundaries, len(batch)]
    groups = [[row[0] for row in batch[start:end]]
              for start, end in zip(edges, edges[1:]) if end - start > 1]
    options = dict(settings, _related_groups=groups) if groups else settings
    if _fits_budget(batch, prompt, language, context, options, input_budget):
        yield batch, context, options
    elif len(batch) > 1:
        # Split between related groups before splitting inside one.
        middle = len(batch) // 2
        if boundaries:
            middle = min(boundaries, key=lambda point: abs(point - middle))
        left = [point for point in boundaries if point < middle]
        right = [point - middle for point in boundaries if point > middle]
        yield from _budget_batches(batch[:middle], left, build_context, prompt, language, settings, input_budget, row_issues)
        yield from _budget_batches(batch[middle:], right, build_context, prompt, language, settings, input_budget, row_issues)
    else:
        reason = '翻译输入超过 Token 预算，请缩短原文、上下文或补充要求'
        if row_issues is None:
            raise ValueError(reason)
        row_issues[batch[0][0]] = reason


def _repair_rows(rows, failures, send, prompt, language, build_context, settings, input_budget):
    repair_settings = dict(settings, model=settings['_repair_model'], _repairs=failures)
    pending = [[row for row in rows if row[0] in failures]]
    output, unresolved = {}, {}
    while pending:
        group = pending.pop()
        row_id = group[0][0]
        context = build_context(group)
        if not _fits_budget(group, prompt, language, context, repair_settings, input_budget):
            if len(group) == 1:
                unresolved[row_id] = '修复请求超过 Token 预算'
            else:
                middle = len(group) // 2
                pending.extend((group[middle:], group[:middle]))
            continue
        try:
            check_cancelled(settings)
            raw = send(group, prompt, language, context, repair_settings)
            repaired, invalid = _validate_rows(group, raw)
        except (RuntimeError, ValueError):
            for failed_id, _, _ in group:
                unresolved[failed_id] = f'{failures[failed_id]["issue"]}，修复请求失败'
            continue
        unresolved.update((failed_id, item['issue']) for failed_id, item in invalid.items())
        output.update(repaired)
    return output, unresolved


def translate_file(input_path, output_path, project_id, language, mappings, settings, progress_callback=None,
                   *, provider=None, resource_loader=None):
    """Bounded parallel translation with validated, job-local recovery checkpoints."""
    def write(results, issues, options):
        target = Path(output_path)
        temp = target.with_name(target.stem + '.tmp' + target.suffix)
        report = target.with_suffix('.errors.csv')
        report_temp = temp.with_suffix('.errors.csv')
        try:
            write_translations(input_path, temp, mappings, results)
            if issues:
                with report_temp.open('w', encoding='utf-8-sig', newline='') as stream:
                    writer = csv.writer(stream)
                    writer.writerow(['工作表', 'Excel 行号', '未翻译原因'])
                    writer.writerows((f'工作表「{name}」', row_id + 2, reason)
                                     for name, row_id, reason in issues)
            check_cancelled(options)
            if issues:
                report_temp.replace(report)
            else:
                report.unlink(missing_ok=True)
            temp.replace(target)
        finally:
            temp.unlink(missing_ok=True)
            report_temp.unlink(missing_ok=True)

    _, summary = _translate(lambda: read_mapped_rows(input_path, mappings), project_id, language,
                            settings, progress_callback, provider, resource_loader,
                            output_path=output_path, mappings=mappings, write=write)
    return summary


def translate_rows(rows, project_id, language, settings):
    """Translate in-memory (row_id, source, context) rows using the same pipeline as files."""
    results, _ = _translate(lambda: {'rows': rows}, project_id, language, settings)
    return results['rows']


def _translate(read, project_id, language, settings, progress=None, provider=None, loader=None,
               *, output_path=None, mappings=None, write=None):
    settings = dict(settings or {})
    settings.setdefault('_cancel_event', threading.Event())
    performance = {'timings': {}, 'records': [], 'rows': 0, 'stage': 'waiting',
                   'stage_started': time.perf_counter()}
    settings['_performance'] = performance
    started = time.perf_counter()
    succeeded = False
    try:
        with output_lock(output_path, settings) if output_path is not None else nullcontext():
            result = _translate_mapped(read, project_id, language, settings, progress, provider, loader,
                                       output_path, mappings, write)
            succeeded = True
            return result
    finally:
        _timing(settings, performance['stage'] + '_end',
                seconds=f"{time.perf_counter() - performance['stage_started']:.4f}")
        _timing(settings, 'total', seconds=f'{time.perf_counter() - started:.4f}', succeeded=succeeded)
        logging.getLogger(__name__).info('Translation attempt: %s', json.dumps({
            'job_id': settings.get('_job_id'), 'succeeded': succeeded, 'stage': performance['stage'],
            'rows': performance['rows'], 'duration_seconds': round(time.perf_counter() - started, 4),
            'timings': {key: round(value, 4) for key, value in performance['timings'].items()},
            'requests': _request_summary(performance['records'])}))


def _translate_mapped(read, project_id, language, settings, progress, provider, loader,
                      output_path, mappings, write):
    started = time.perf_counter()
    performance = settings['_performance']
    timings, requests_metrics = performance['timings'], performance['records']
    metrics_lock = threading.Lock()

    def record_request(item):
        with metrics_lock:
            requests_metrics.append(item)

    settings['_record_request'] = record_request
    stage_callback = settings.get('_stage_callback')

    def stage(name):
        check_cancelled(settings)
        if name != performance['stage']:
            now = time.perf_counter()
            _timing(settings, performance['stage'] + '_end',
                    seconds=f"{now - performance['stage_started']:.4f}")
            performance['stage'], performance['stage_started'] = name, now
            _timing(settings, name + '_start')
        if stage_callback:
            stage_callback(name)

    project, lang, source_language = validate_direction(project_id, language, settings.get('source_language', 'chinese'))
    settings['source_language'] = source_language
    batch_size = settings.get('batch_size', DEFAULT_BATCH_SIZE)
    if type(batch_size) is not int or not 1 <= batch_size <= _MAX_BATCH_SIZE:
        raise ValueError('每批行数必须在 1 到 50 之间')
    concurrency = provider_runtime.int_setting('TRANSLATION_CONCURRENCY', 50, 1, 128)
    input_budget = provider_runtime.int_setting('TRANSLATION_INPUT_TOKEN_BUDGET', 6000, 256, 64000)
    settings['_output_budget'] = provider_runtime.int_setting('TRANSLATION_OUTPUT_TOKEN_BUDGET', 4000, 256, 32000)
    settings['_repair_model'] = os.getenv('OPENROUTER_REPAIR_MODEL', '').strip() or 'openai/gpt-6-luna-pro'
    stage('reading')
    mark = time.perf_counter()
    mapped = read()
    # Global IDs avoid sheet-local row-number collisions and allow cross-sheet
    # deduplication. Context remains part of the key, as in the original engine.
    unique, positions, seen, offset = [], {}, {}, 0
    for name, rows in mapped.items():
        for row_id, source, context in rows:
            key = (source, context)
            if key not in seen:
                seen[key] = offset + row_id
                unique.append((seen[key], source, context))
            positions[(name, row_id)] = seen[key]
        offset += max((row[0] for row in rows), default=-1) + 1
    if not unique:
        raise ValueError('没有可翻译的源文本')
    performance['rows'] = len(positions)
    timings['read_seconds'] = time.perf_counter() - mark
    if 'system_prompt' not in settings or 'instructions' not in settings:
        pair = load_prompt_pair(project_id, language)
        settings.setdefault('system_prompt', pair['system'])
        settings.setdefault('instructions', pair['instructions'])
    prompt = settings['system_prompt']
    # Provisional progress is visible even while resources are being loaded.
    if progress:
        progress(0, len(unique))
    stage('resources')
    mark = time.perf_counter()
    terms, memory, _ = (loader or _resources)(project, lang, settings)
    timings['resources_seconds'] = time.perf_counter() - mark
    stage('planning')
    mark = time.perf_counter()
    checkpoint = None
    if output_path is not None:
        identity = {
            'version': 3, 'rows': unique, 'positions': list(positions.items()),
            'project': project_id, 'database': project.get('database_id'),
            'language': language, 'target': lang['database_name'], 'mappings': mappings,
            'prompt': prompt, 'model': settings.get('model') or os.getenv('OPENROUTER_MODEL', 'qwen/qwen3.6-flash'),
            'endpoint': os.getenv('OPENROUTER_BASE_URL', 'https://openrouter.ai/api/v1'),
            'fallback': os.getenv('OPENROUTER_FALLBACK_MODEL', ''),
            'repair_model': settings['_repair_model'],
            'reasoning': {'enabled': False},
            'instructions': settings['instructions'],
            'custom_instructions': settings.get('custom_instructions', ''),
            'exact_memory': bool(settings.get('use_exact_memory')),
            'terms': terms, 'memory': memory,
        }
        if source_language != 'chinese':
            identity['source_language'] = source_language
        checkpoint = Checkpoint(output_path, fingerprint(identity))
    try:
        translated = checkpoint.read() if checkpoint else {}
        # Checkpoints are private, but still validate them before trusting data.
        valid = _check_saved_rows([row for row in unique if row[0] in translated], [
            {'row_id': row_id, 'translated_text': text} for row_id, text in translated.items()])
        translated = valid
        restored = len(translated)
        index = _ContextIndex(terms, memory, source_language)
        index_lock = threading.Lock()

        def build_context(rows):
            with index_lock:
                return index.build(rows)

        exact = {}
        if settings.get('use_exact_memory') and not settings.get('custom_instructions', '').strip():
            for row in unique:
                row_id, source, context = row
                target = index.exact_target(source) if row_id not in translated and not context else None
                if target:
                    try:
                        exact.update(_check_saved_rows([row], [{'row_id': row_id, 'translated_text': target}]))
                    except ValueError:
                        pass  # Unsafe memory is a reference only, never a fast-path result.
        if exact:
            if checkpoint:
                checkpoint.save(exact)
            translated.update(exact)
        row_issues = {}
        pending_rows = []
        for row_index, (row_id, source, context) in enumerate(unique):
            if row_index % 256 == 0:
                check_cancelled(settings)
            if row_id in translated:
                continue
            pending_rows.append((row_id, source, context))
        smart = bool(settings.get('use_smart_budget', True))
        groups = (related_groups(pending_rows, check_cancelled=lambda: check_cancelled(settings))
                  if smart else ((row,) for row in pending_rows))

        def plans():
            for batch, boundaries in _iter_batches(groups, batch_size, smart):
                check_cancelled(settings)
                prepared_at = time.perf_counter()
                for plan in _budget_batches(batch, boundaries, build_context, prompt, lang['database_name'],
                                            settings, input_budget, row_issues if write is not None else None):
                    _timing(settings, 'context_and_budget', rows=len(plan[0]),
                            seconds=f'{time.perf_counter() - prepared_at:.4f}')
                    yield plan
                    prepared_at = time.perf_counter()

        timings['planning_seconds'] = time.perf_counter() - mark
        completed = len(translated) + len(row_issues)
        if progress:
            progress(completed, len(unique))
        stage('translating')
        mark = time.perf_counter()
        error = None
        iterator = iter(plans())
        batch_count = 0

        def run(plan):
            check_cancelled(settings)
            batch, context, options = plan
            send = provider or _call_model
            raw = send(batch, prompt, lang['database_name'], context, options)
            checked_at = time.perf_counter()
            result, failures = _validate_rows(batch, raw)
            _timing(settings, 'validate_response', rows=len(batch),
                    seconds=f'{time.perf_counter() - checked_at:.4f}')
            unresolved = {}
            if failures:
                repaired, unresolved = _repair_rows(batch, failures, send, prompt,
                                                    lang['database_name'], build_context, settings, input_budget)
                result.update(repaired)
            return result, unresolved

        # Only keep concurrency requests in flight, so failure never leaves an
        # unbounded queue of potentially billable calls. Drain already sent calls
        # and save valid responses even when a neighbouring batch fails.
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            active = {}

            def submit():
                nonlocal error, batch_count
                try:
                    plan = next(iterator, None)
                except Exception as failure:
                    error = failure
                    settings['_cancel_event'].set()
                    return False
                if plan is not None:
                    active[pool.submit(run, plan)] = plan
                    batch_count += 1
                    return True
                return False

            for _ in range(concurrency):
                if not submit():
                    break
            last_check = time.monotonic()
            while active:
                done, _ = wait(active, timeout=.25, return_when=FIRST_COMPLETED)
                if error is None and time.monotonic() - last_check > 1:
                    try:
                        stage('translating')
                    except Exception as failure:
                        error = failure
                        settings['_cancel_event'].set()
                    last_check = time.monotonic()
                for future in done:
                    active.pop(future)
                    try:
                        output, unresolved = future.result()
                        if checkpoint and output:
                            saved_at = time.perf_counter()
                            checkpoint.save(output)
                            _timing(settings, 'checkpoint_save', rows=len(output),
                                    seconds=f'{time.perf_counter() - saved_at:.4f}')
                        translated.update(output)
                        if unresolved and write is None:
                            row_id = min(unresolved)
                            raise TranslationValidationError(f'第 {row_id + 1} 行译文校验失败：{unresolved[row_id]}')
                        row_issues.update((row_id, f'重翻失败：{reason}') for row_id, reason in unresolved.items())
                        completed = len(translated) + len(row_issues)
                        if error is None and progress:
                            progress(completed, len(unique))
                    except Exception as failure:
                        if error is None:
                            error = failure
                            settings['_cancel_event'].set()
                if error is None:
                    for _ in done:
                        if not submit():
                            break
        timings['translation_seconds'] = time.perf_counter() - mark
        if error:
            raise error
        if progress and completed < len(unique):
            progress(len(unique), len(unique))
        stage('writing')
        mark = time.perf_counter()
        results = {name: {} for name in mapped}
        issues = []
        retryable_rows = 0
        for (name, row_id), representative in positions.items():
            if representative in row_issues:
                issues.append((name, row_id, row_issues[representative]))
                retryable_rows += 1
            else:
                results[name][row_id] = translated[representative]
        if write:
            write(results, issues, settings)
        timings['write_seconds'] = time.perf_counter() - mark
        summary = {'rows': len(positions), 'batches': batch_count, 'sheets': len(mapped),
                   'translated_rows': len(positions) - len(issues), 'failed_rows': len(issues),
                   'retryable_rows': retryable_rows,
                   'unique_rows': len(unique), 'deduplicated_rows': len(positions) - len(unique),
                   'restored_rows': restored, 'memory_rows': len(exact), 'concurrency': concurrency,
                   'timings': {key: round(value, 4) for key, value in timings.items()},
                   'duration_seconds': round(time.perf_counter() - started, 4),
                   'requests': _request_summary(requests_metrics)}
        return results, summary
    finally:
        if checkpoint:
            checkpoint.close()


def _request_summary(records):
    durations = sorted(item['seconds'] for item in records)
    return {'attempts': len(records),
            'rate_limits': sum(item['status'] == 429 for item in records),
            'http_errors': sum(item['status'] is not None and item['status'] >= 400 for item in records),
            'request_seconds': round(sum(durations), 4),
            'slot_wait_seconds': round(sum(item['wait_seconds'] for item in records), 4),
            'p95_seconds': round(durations[math.ceil(.95 * len(durations)) - 1], 4) if durations else 0,
            'prompt_tokens': sum(item['usage'].get('prompt_tokens', 0) or 0 for item in records),
            'completion_tokens': sum(item['usage'].get('completion_tokens', 0) or 0 for item in records)}
