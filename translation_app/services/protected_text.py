"""Read-only validation of game formatting in source strings and translations."""
from collections import Counter
from dataclasses import dataclass
import re


_MARKER_PREFIX = re.compile(r'⟦P[0-9]')
_MARKER_SHAPE = re.compile(r'⟦P[0-9]+_[A-Za-z0-9_]{0,16}⟧')
_TOKENS = re.compile(r"""
    (?P<link_open>\#C\[[^\]\r\n]+\][^\s\#<>:*]+::)
    | (?P<link_close>\*[0-9A-Fa-f]{6}\*[A-Za-z])
    | (?P<hash>\#[A-Za-z]\[[^\]\r\n]*\]|\#c[0-9A-Fa-f]{6}|\#[nr](?![a-z0-9_]))
    | (?P<format_positional>\{(?:[!:][^{}\r\n]+)?\})
    | (?P<braces>\$\{[^{}\r\n]+\}|\{\{[^{}\r\n]+\}\}|\{[^{}\r\n]+\})
    | (?P<printf>%(?:[1-9][0-9]*\$)?[-+\#0']*(?:\*(?:[1-9][0-9]*\$)?|[0-9]+)?
                  (?:\.(?:\*(?:[1-9][0-9]*\$)?|[0-9]*))?(?:hh|ll|[hlLjzt])?[diuoxXfFeEgGaAcspn])
    | (?P<literal>%%|(?<![A-Za-z0-9_])(?:XXX|xxxxx)(?![A-Za-z0-9_]))
    | (?P<declaration><!--[\s\S]*?-->|<!\[CDATA\[[\s\S]*?\]\]>|<![A-Za-z][^<>]*>|<\?[\s\S]*?\?>)
    | (?P<tag></?[A-Za-z_][A-Za-z0-9_.:-]*(?=[\s=/ >])(?:[^<>\r\n"']|"[^"\r\n]*"|'[^'\r\n]*')*>)
    | (?P<break>\r\n|[\r\n\t]|\\[nrt\\])
    | (?P<direction>[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069])
    | (?P<malformed_tag></?[A-Za-z_]|<!|<\?)
    | (?P<malformed_control>\#[A-Za-z]\[|\$\{|\{\{|\{(?=[A-Za-z0-9_])|%[1-9][0-9]*\$)
    | (?P<brace_literal>[{}])
""", re.VERBOSE)
_TAG_NAME = re.compile(r'</?([A-Za-z_][A-Za-z0-9_.:-]*)')
_POSITIONAL = re.compile(r'%[1-9][0-9]*\$')
_UNINDEXED_WIDTH = re.compile(r'\*(?![1-9][0-9]*\$)')
_VOID_TAGS = {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input',
              'meta', 'param', 'source', 'track', 'wbr', 'sprite', 'space', 'page', 'quad', 'pos'}


class ProtectionError(ValueError):
    """A syntax issue safe to report without returning untranslated input."""


@dataclass(frozen=True)
class _Token:
    text: str
    kind: str
    name: str = ''


def _tokens(text):
    for match in _TOKENS.finditer(text):
        raw, kind = match[0], match.lastgroup
        name = ''
        if kind == 'tag':
            name = _TAG_NAME.match(raw)[1].lower()
            if raw.startswith('</'):
                if not re.fullmatch(r'</[A-Za-z_][A-Za-z0-9_.:-]*\s*>', raw):
                    raise ProtectionError('结束标签格式错误')
                kind = 'close'
            elif raw.endswith('/>') or name in _VOID_TAGS:
                kind = 'void'
            else:
                kind = 'open'
        elif kind == 'format_positional' or (kind == 'printf' and
                                             (not _POSITIONAL.match(raw) or _UNINDEXED_WIDTH.search(raw))):
            kind = 'positional'
        elif kind.startswith('malformed_'):
            raise ProtectionError('游戏标签或占位符格式不完整')
        yield _Token(raw, kind, name)


def _structure(tokens, *, collect=True):
    scopes, ordered, stack = Counter(), [], []
    for token in tokens:
        kind = token.kind
        if collect:
            scopes[(token.text, tuple(entry[2] for entry in stack))] += 1
        if kind in {'open', 'link_open'}:
            stack.append((kind, token.name, token.text))
        elif kind in {'close', 'link_close'}:
            opening = 'open' if kind == 'close' else 'link_open'
            if not stack or stack[-1][:2] != (opening, token.name):
                raise ProtectionError('标签开闭配对或嵌套错误')
            stack.pop()
        elif collect and kind in {'positional', 'hash', 'break', 'direction'}:
            ordered.append(token.text)
    if stack:
        raise ProtectionError('标签缺少对应的结束标记')
    return scopes, ordered


def _compare_structure(original, candidate):
    if original[1] != candidate[1]:
        raise ProtectionError('顺序参数或控制符的顺序不匹配')
    if original[0] != candidate[0]:
        raise ProtectionError('变量或标签的嵌套范围不匹配')


def visible_text(text):
    """Project the visible prose without modifying the source or translation."""
    return _TOKENS.sub(lambda match: match[0] if match.lastgroup.startswith('malformed_') else '',
                       _MARKER_SHAPE.sub('', text))


def validate_source(source):
    """Reject malformed game syntax before sending the original text."""
    if _MARKER_PREFIX.search(source):
        raise ProtectionError('原文包含保留的保护标记')
    _structure(_tokens(source), collect=False)


def validate_protected(source, target):
    """Validate raw strings. Swaps of indistinguishable positional tokens are unobservable."""
    if _MARKER_PREFIX.search(source) or _MARKER_PREFIX.search(target):
        raise ProtectionError('最终文本含有未还原的保护标记')
    source_tokens = list(_tokens(source))
    target_tokens = list(_tokens(target))
    source_code = [token.text for token in source_tokens]
    target_code = [token.text for token in target_tokens]
    source_counts, target_counts = Counter(source_code), Counter(target_code)
    if target_counts - source_counts:
        raise ProtectionError('译文新增或重复了游戏控制符')
    if source_counts - target_counts:
        raise ProtectionError('译文缺少原文的游戏控制符')
    _compare_structure(_structure(source_tokens), _structure(target_tokens))
    if visible_text(source).strip() and not visible_text(target).strip():
        raise ProtectionError('译文缺少可见文字')
