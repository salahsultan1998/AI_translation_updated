"""Compare game controls in source strings and translations."""
from collections import Counter
import re


_MARKER_PREFIX = re.compile(r'⟦P[0-9]')
_MARKER_SHAPE = re.compile(r'⟦P[0-9]+_[A-Za-z0-9_]{0,16}⟧')
_HTML_BREAK = re.compile(r'<br(?=[\s/>])', re.IGNORECASE)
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
    | (?P<tag>(?<!<)</?[A-Za-z_][A-Za-z0-9_.:-]*(?=[\s=/ >])(?:[^<>\r\n"']|"[^"\r\n]*"|'[^'\r\n]*')*>)
    | (?P<line_break>\r\n|[\r\n])
    | (?P<break>\t|\\[nrt\\])
    | (?P<direction>[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069])
    | (?P<malformed_tag>(?<!<)</?[A-Za-z_][^<>\r\n]*(?:>|$)|<!|<\?)
    | (?P<malformed_control>\#[A-Za-z]\[|\$\{|\{\{|\{(?=[A-Za-z0-9_])|%[1-9][0-9]*\$)
    | (?P<brace_literal>[{}])
""", re.VERBOSE)
class ProtectionError(ValueError):
    """A missing or changed game control in a translation."""


def visible_text(text, *, control_separator=''):
    """Project the visible prose without modifying the source or translation."""
    def replace(match):
        if match.lastgroup.startswith('malformed_'):
            return match[0]
        if match.lastgroup == 'tag' and not _HTML_BREAK.match(match[0]):
            return ''
        return control_separator

    return _TOKENS.sub(replace, _MARKER_SHAPE.sub(control_separator, text))


def validate_protected(source, target):
    """Require the translation to preserve game controls and allow line breaks to reflow."""
    if _MARKER_PREFIX.search(target) and not _MARKER_PREFIX.search(source):
        raise ProtectionError('最终文本含有未还原的保护标记')
    source_counts = Counter(match[0] for match in _TOKENS.finditer(source) if match.lastgroup != 'line_break')
    target_counts = Counter(match[0] for match in _TOKENS.finditer(target) if match.lastgroup != 'line_break')
    if target_counts - source_counts:
        raise ProtectionError('译文新增或重复了游戏控制符')
    if source_counts - target_counts:
        raise ProtectionError('译文缺少原文的游戏控制符')
