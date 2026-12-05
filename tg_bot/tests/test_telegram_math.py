import pyromark
import pytest
from telegramify_markdown import convert

from tg_bot.utils.telegram_math import format_telegram_math


def math_events(text):
    options = pyromark.Options.ENABLE_MATH | pyromark.Options.ENABLE_TABLES
    return [
        event
        for event in pyromark.events(text, options=options)
        if isinstance(event, dict) and event.keys() & {"InlineMath", "DisplayMath"}
    ]


@pytest.mark.parametrize(
    ("source", "expected", "event"),
    [
        (r"\(1+1=2\)", "$1+1=2$", {"InlineMath": "1+1=2"}),
        (r"\( \frac{1}{2} \)", r"$\frac{1}{2}$", {"InlineMath": r"\frac{1}{2}"}),
        (r"$x_{12}^2$", r"$x_{12}^2$", {"InlineMath": "x_{12}^2"}),
        ("$2 x + 3$", "$2 x + 3$", {"InlineMath": "2 x + 3"}),
        (r"$ \sqrt{x^2+1} $", r"$\sqrt{x^2+1}$", {"InlineMath": r"\sqrt{x^2+1}"}),
        (r"\[ 11\neq 2. \]", r"$$ 11\neq 2. $$", {"DisplayMath": r" 11\neq 2. "}),
        (r"\[0 \longrightarrow 1\]", r"$$0 \longrightarrow 1$$", {"DisplayMath": r"0 \longrightarrow 1"}),
        (
            r"\[1\text{ яблоко}+1\text{ яблоко}=2\text{ яблока}.\]",
            r"$$1\text{ яблоко}+1\text{ яблоко}=2\text{ яблока}.$$",
            {"DisplayMath": r"1\text{ яблоко}+1\text{ яблоко}=2\text{ яблока}."},
        ),
        (
            "$$\n" + r"\int_0^1 x^2\,dx" + "\n$$",
            "$$\n" + r"\int_0^1 x^2\,dx" + "\n$$",
            {"DisplayMath": "\n" + r"\int_0^1 x^2\,dx" + "\n"},
        ),
        (
            r"\[\begin{pmatrix}1&2\\3&4\end{pmatrix}\]",
            r"$$\begin{pmatrix}1&2\\3&4\end{pmatrix}$$",
            {"DisplayMath": r"\begin{pmatrix}1&2\\3&4\end{pmatrix}"},
        ),
    ],
)
def test_rich_math_uses_native_delimiters_and_preserves_latex(source, expected, event):
    result = format_telegram_math(source, rich=True)
    assert result == expected
    assert math_events(result) == [event]
    assert format_telegram_math(result, rich=True) == result


@pytest.mark.parametrize(
    "literal",
    [
        r"`$10 and \(x\)`",
        r"``\(x\), $x$, \[\frac{1}{2}\]``",
        r"<code>\(x\) $x$</code>",
        r"<https://example.com/$x$>",
        r"https://example.com/?price=$50&math=\(x\)",
        r"example.com/$x$",
        r"[ссылка](https://example.com/$x$ 'title \(x\)')",
        r"[ref]: https://example.com/$x$",
        r"\\(x\\) и \$10",
        "```python\n" + r"x = '\[\frac{1}{2}\]' # $10" + "\n```",
        "> ~~~~\n> " + r"\(x\) $x$" + "\n> ~~~~",
        "    " + r"\(x\) $x$",
    ],
)
def test_literal_regions_are_unchanged(literal):
    assert format_telegram_math(literal, rich=True) == literal
    assert format_telegram_math(literal, rich=False) == literal


def test_mixed_markdown_preserves_structure_and_dollar_prices():
    text = (
        "# Суммы\n\n"
        r"> **Цена** $10 и $2,500.50, диапазон $5–$8 или 5$–8$. Считаем \(x^2\)."
        "\n\n"
        r"| [Тема](https://example.com/$tool$) | Значение |"
        "\n"
        r"|---|---|"
        "\n"
        r"| `\(x\)` | \(a \mid b\) |"
        "\n\n"
        "- Уже посчитали $4+5$."
    )
    rich = format_telegram_math(text, rich=True)
    assert rich == (
        text.replace(r"\(x^2\)", "$x^2$")
        .replace(r"\(a \mid b\)", r"$a \mid b$")
        .replace("$10", r"\$10")
        .replace("$2,500.50", r"\$2,500.50")
        .replace("$5–$8", r"\$5–\$8")
        .replace("5$–8$", r"5\$–8\$")
    )
    assert math_events(rich) == [{"InlineMath": "x^2"}, {"InlineMath": r"a \mid b"}, {"InlineMath": "4+5"}]
    plain, _ = convert(format_telegram_math(text, rich=False), latex_escape=False)
    assert "Цена $10 и $2,500.50, диапазон $5–$8 или 5$–8$. Считаем x²." in plain
    assert r"\(x\)" in plain


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (r"\[\frac{1}{2}\]", "½"),
        (r"$x_{12}^2$", "x₁₂²"),
        (r"\(\sqrt{9}\)", "√9̅"),
        (r"$2 \times 3 \div 4 \neq 5 \le 6 \ge 7 \to 8$", "2 × 3 ÷ 4 ≠ 5 ≤ 6 ≥ 7 → 8"),
        (r"\[1\text{ яблоко}+1\text{ яблоко}=2\text{ яблока}.\]", "1 яблоко+1 яблоко=2 яблока."),
    ],
)
def test_simple_legacy_math_is_readable(source, expected):
    plain, _ = convert(format_telegram_math(source, rich=False), latex_escape=False)
    assert plain == expected


@pytest.mark.parametrize(
    ("source", "expression"),
    [
        (r"$\int_0^1 x^2\,dx$", r"\int_0^1 x^2\,dx"),
        (
            r"> \[" "\n> " r"\begin{pmatrix}1&2\\" "\n> " r"3&4\end{pmatrix}" "\n" r"> \]",
            r"\begin{pmatrix}1&2\\" + "\n" + r"3&4\end{pmatrix}",
        ),
    ],
)
def test_complex_legacy_math_keeps_original_expression(source, expression):
    plain, entities = convert(format_telegram_math(source, rich=False), latex_escape=False)
    assert plain.strip() == expression
    assert any(entity.type in {"code", "pre"} for entity in entities)
