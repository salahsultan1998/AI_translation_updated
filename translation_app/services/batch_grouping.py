"""Group related source rows for translation without changing their text."""
from collections import defaultdict
import re
import unicodedata

from .protected_text import visible_text


_VIP_LEVEL = re.compile(r'(?<![a-z0-9_])(s?vip)[ -]?[0-9]+(?![a-z0-9_])')
_CLAUSE_END = re.compile(r'[!?;。]|(?<![0-9])[,.]|[,.](?![0-9])')
_HAN = re.compile(r'[\u3400-\u9fff]')
_REQUEST = re.compile(r'^请(?:你|您)?')
_AFTER = re.compile(r'^在(?:你|您)?(.{4,}?)(?:之后|以后|后)$')
_POSSESSIVE = re.compile(r'(?<=[\u3400-\u9fff])(?:你|您|自己)的(?=[\u3400-\u9fff])')


def _matching_key(source):
    # Keep physical line breaks as boundaries even when dropping game controls.
    prose = visible_text(re.sub(r'[\r\n]+', '。', source))
    text = ' '.join(unicodedata.normalize('NFKC', prose).casefold().split())
    text = _VIP_LEVEL.sub(r'\1<level>', text)
    first = _CLAUSE_END.split(text, maxsplit=1)[0].strip()
    if len(first) < (4 if _HAN.search(first) else 8):
        first = text
    # Match the same phrase in a request or in a following condition.
    after = _AFTER.fullmatch(first)
    phrase = after[1] if after else _REQUEST.sub('', first)
    phrase = _POSSESSIVE.sub('', phrase)
    return phrase if 4 <= len(phrase) <= 256 else None


def related_groups(rows, check_cancelled=None):
    """Return groups in first-occurrence order, preserving each source row."""
    indexed = []
    contexts = defaultdict(set)
    for index, row in enumerate(rows):
        if check_cancelled and index % 256 == 0:
            check_cancelled()
        key = _matching_key(row[1])
        context = row[2].strip()
        indexed.append((row, key, context))
        if key and context:
            contexts[key].add(context)

    groups = {}
    for index, (row, key, context) in enumerate(indexed):
        if check_cancelled and index % 256 == 0:
            check_cancelled()
        if key and not context:
            known = contexts.get(key, ())
            if len(known) == 1:
                context = next(iter(known))
            elif known:
                key = None
        identity = (key, context) if key else (None, index)
        groups.setdefault(identity, []).append(row)
    return list(groups.values())
