"""Adapt AI-generated LaTeX delimiters to Telegram's two Markdown dialects."""

import re
from collections.abc import Iterator

import pyromark
from telegramify_markdown.latex_escape.helper import LatexToUnicodeHelper

TELEGRAM_MATH_INSTRUCTIONS = (
    "Write simple arithmetic as ordinary text, e.g. 1 + 1 = 2 or 3 × 4 = 12. "
    "For complex math use Telegram Rich Markdown: $...$ inline and $$...$$ on its own line for display. "
    r"Keep the LaTeX source inside the delimiters. Do not use \(...\) or \[...\]. "
    r"In table cells use inline math and \mid or \vert for vertical bars. Write prices as ordinary text."
)

# The parser supplies UTF-8 byte ranges for code, links, images and HTML blocks.
# Bare URLs and inline HTML code are also protected.
_LITERAL_TEXT = re.compile(
    rb"""(?im)<(?P<tag>code|pre|tg-math|tg-math-block)\b[^>]*>[\s\S]*?</(?P=tag)\s*>"""
    rb"""|(?:\b[a-z][a-z0-9+.-]*://|\bwww\.|\b(?:[a-z0-9-]+\.)+[a-z]{2,}/)[^\s<>\x60]+"""
    rb"""|^ {0,3}\[(?!\^)[^\]\r\n]+\]:[^\r\n]*(?:\r?\n[ \t]+[^\r\n]+)?"""
)
# Try complete math spans before recognizing literal dollar amounts and escapes.
_MATH = re.compile(
    r"(?P<inline>\\\((?:\\(?![()])[^\r\n]|[^\\\r\n])*?\\\))"
    r"|(?P<block>\\\[(?:\\(?![\[\]])[\s\S]|[^\\])*?\\\])"
    r"|(?P<display>(?<!\$)\$\$(?!\$)(?:\\[\s\S]|[^\\$]|\$(?!\$))*?\$\$(?!\$))"
    r"|(?P<dollar>(?<![\d$])\$(?![\s$]|\d[\d.,]*[ \t]+(?:[^\W\d_]+[ \t]+)+\d[\d.,]*\$)"
    r"(?:\\[^\r\n]|[^\\$\r\n])+?(?<!\s)\$(?![\d$]))"
    r"|(?P<padded>(?<![\w$])\$[ \t]+(?:\\[^\r\n]|[^\\$\r\n])+?[ \t]+\$(?![\w$]|[ \t]+\d))"
    r"|(?P<currency>(?<!\$)\$(?=\d)|(?<=\d)\$(?!\$))"
    r"|\\[\\$]"
)
_SIMPLE_COMMANDS = frozenset(
    r"\frac \sqrt \text \times \cdot \div \ne \neq \le \leq \ge \geq \to \rightarrow \longrightarrow".split()
)
_COMPLEX_RESULT = re.compile(r"[\\{}_^$&%#\r\n]")
_MARKDOWN_PUNCTUATION = re.compile(r"([\\\x60*_!#()+.\-[\]<>|~])")
_QUOTE_PREFIX = re.compile(r"(?:[ \t]*>[ \t]?)+")
_LATEX = LatexToUnicodeHelper()


def _literal_ranges(source: bytes, markdown: str) -> Iterator[tuple[int, int]]:
    for event, span in pyromark.events_with_range(markdown, options=pyromark.Options.ENABLE_TABLES):
        if not isinstance(event, dict):
            continue
        start = event.get("Start")
        if (
            "Code" in event
            or "Html" in event
            or "InlineHtml" in event
            or isinstance(start, dict)
            and start.keys() & {"CodeBlock", "Link", "Image"}
        ):
            yield span["start"], span["end"]
    for match in _LITERAL_TEXT.finditer(source):
        yield match.span()


def _simple_unicode(expression: str) -> str | None:
    if set(re.findall(r"\\(?:[a-zA-Z]+|.)", expression)) - _SIMPLE_COMMANDS:
        return None
    try:
        converted = _LATEX.convert(expression)
    except ValueError, KeyError, IndexError, RecursionError:
        return None
    if not converted.strip() or _COMPLEX_RESULT.search(converted):
        return None
    return _MARKDOWN_PUNCTUATION.sub(r"\\\1", converted)


def _legacy_formula(match: re.Match[str], expression: str, display: bool) -> str:
    prefix = match.string[match.string.rfind("\n", 0, match.start()) + 1 : match.start()]
    quote = _QUOTE_PREFIX.match(prefix)
    if quote:
        # Preserve the enclosing Markdown quote without including its markers in the LaTeX.
        expression = re.sub(r"(?m)^(?:[ \t]*>[ \t]?){" + str(quote[0].count(">")) + "}", "", expression)
    expression = expression.strip()
    converted = _simple_unicode(expression)
    if converted is not None:
        return converted
    longest_run = max((len(run) for run in re.findall(r"\x60+", expression)), default=0)
    if display and not prefix.strip(" \t>"):
        fence = "\x60" * max(3, longest_run + 1)
        continuation = quote[0] if quote else prefix
        return ("\n" + continuation).join([f"{fence}latex", *expression.splitlines(), fence])
    fence = "\x60" * (longest_run + 1)
    return f"{fence} {expression} {fence}"


def format_telegram_math(text: str, *, rich: bool) -> str:
    """Keep Markdown source intact around formulas and literal dollar amounts."""
    if "$" not in text and r"\(" not in text and r"\[" not in text:
        return text

    def replace(match: re.Match[str]) -> str:
        original = match[0]
        kind = match.lastgroup
        if kind is None:
            return original
        if kind == "currency":
            # Keep the dollar literal even near another price or formula.
            return r"\$"
        delimiter_length = 1 if kind in {"dollar", "padded"} else 2
        expression = original[delimiter_length:-delimiter_length]
        if not expression.strip():
            return original
        if rich:
            if kind in {"inline", "padded"}:
                return "$" + expression.strip() + "$"
            if kind == "block":
                return "$$" + expression + "$$"
            return original
        return _legacy_formula(match, expression, kind in {"block", "display"})

    source = text.encode("utf-8")
    parts = []
    end = 0
    for start, stop in sorted(_literal_ranges(source, text)):
        if start > end:
            parts.append(_MATH.sub(replace, source[end:start].decode()))
            end = start
        if stop > end:
            parts.append(source[end:stop].decode())
            end = stop
    parts.append(_MATH.sub(replace, source[end:].decode()))
    return "".join(parts)
