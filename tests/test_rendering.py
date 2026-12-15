from __future__ import annotations

from typing import Any

import pytest

from app.rendering.engine import (
    MASK,
    MissingVariablesError,
    RenderError,
    TemplateValidationError,
    VariableSpec,
    clean_subject,
    render,
    sample_values,
    validate_template,
)

OTP_VARS: list[dict[str, Any]] = [
    {"name": "name", "required": True, "sensitive": False, "sample": "Amina"},
    {"name": "otp_code", "required": True, "sensitive": True, "sample": "123456"},
    {"name": "minutes", "required": False, "sensitive": False, "sample": 10},
]


def fields(exc: TemplateValidationError) -> list[str]:
    return [error["field"] for error in exc.errors]


# --- validate_template -----------------------------------------------------------------


def test_valid_template_returns_specs() -> None:
    specs = validate_template(
        "Your code, {{ name }}",
        "<p>{{ otp_code }}</p><p>{{ minutes | default(10) }}</p>",
        "{{ otp_code }}",
        OTP_VARS,
    )
    assert [s.name for s in specs] == ["name", "otp_code", "minutes"]
    assert specs[1].sensitive and specs[1].required
    assert not specs[2].required


def test_variable_defaults() -> None:
    spec = VariableSpec(name="x")
    assert (spec.required, spec.sensitive, spec.sample) == (True, False, None)


def test_undeclared_variable_is_rejected() -> None:
    with pytest.raises(TemplateValidationError) as excinfo:
        validate_template("Hi {{ name }}", "<p>{{ secret_thing }}</p>", None, [{"name": "name"}])
    assert excinfo.value.errors == [
        {"field": "html", "message": "variable 'secret_thing' is not declared"}
    ]


def test_undeclared_in_subject_and_text() -> None:
    with pytest.raises(TemplateValidationError) as excinfo:
        validate_template("{{ a }}", None, "{{ b }}", [])
    assert fields(excinfo.value) == ["subject", "text"]


def test_locals_and_loop_variables_are_not_undeclared() -> None:
    validate_template(
        "x",
        "{% set greeting = 'hi' %}{{ greeting }}{% for item in items %}{{ item }}"
        "{{ loop.index }}{% endfor %}{% for i in range(3) %}{{ i }}{% endfor %}",
        None,
        [{"name": "items"}],
    )


def test_syntax_error_is_rejected_with_line() -> None:
    with pytest.raises(TemplateValidationError) as excinfo:
        validate_template("ok", "<p>\n{{ name </p>", None, [{"name": "name"}])
    assert excinfo.value.errors[0]["field"] == "html"
    assert excinfo.value.errors[0]["message"].startswith("line 2:")


def test_unclosed_block_is_rejected() -> None:
    with pytest.raises(TemplateValidationError):
        validate_template("ok", None, "{% if x %}open", [{"name": "x"}])


def test_subject_and_body_required() -> None:
    with pytest.raises(TemplateValidationError) as excinfo:
        validate_template("  ", None, "  ", [])
    assert fields(excinfo.value) == ["subject", "html"]


@pytest.mark.parametrize(
    "variables",
    [
        [{"name": "1abc"}],
        [{"name": "has space"}],
        [{"name": ""}],
        [{"name": "x", "unknown": True}],
        [{"name": "x"}, {"name": "x"}],
        [{"required": True}],
    ],
)
def test_invalid_variable_specs(variables: list[dict[str, Any]]) -> None:
    with pytest.raises(TemplateValidationError) as excinfo:
        validate_template("s", None, "t", variables)
    assert all(f.startswith("variables.") for f in fields(excinfo.value))


# --- render ----------------------------------------------------------------------------


def test_render_real_and_masked() -> None:
    result = render(
        "Your code {{ otp_code }}",
        "<p>Hi {{ name }}, your code is <b>{{ otp_code }}</b></p>",
        "Hi {{ name }}, code {{ otp_code }}",
        OTP_VARS,
        {"name": "Amina", "otp_code": "482913"},
    )
    assert result.has_sensitive
    assert result.real.subject == "Your code 482913"
    assert result.real.html == "<p>Hi Amina, your code is <b>482913</b></p>"
    assert result.real.text == "Hi Amina, code 482913"
    assert result.masked.subject == f"Your code {MASK}"
    assert result.masked.html == f"<p>Hi Amina, your code is <b>{MASK}</b></p>"
    assert result.masked.text == f"Hi Amina, code {MASK}"
    for part in (result.masked.subject, result.masked.html, result.masked.text):
        assert "482913" not in (part or "")


def test_no_sensitive_values_masked_equals_real() -> None:
    result = render("Hi {{ name }}", None, "Hello", [{"name": "name"}], {"name": "Bo"})
    assert not result.has_sensitive
    assert result.masked == result.real
    assert result.real.html is None


def test_optional_sensitive_not_supplied_is_not_sensitive() -> None:
    variables = [{"name": "code", "required": False, "sensitive": True}]
    result = render("s", None, "{{ code | default('none') }}", variables, {})
    assert not result.has_sensitive
    assert result.real.text == "none"


def test_missing_required_variables() -> None:
    with pytest.raises(MissingVariablesError) as excinfo:
        render("s", None, "{{ name }} {{ otp_code }}", OTP_VARS, {"minutes": 5})
    assert excinfo.value.missing == ["name", "otp_code"]
    assert "name" in str(excinfo.value)


def test_none_counts_as_missing() -> None:
    with pytest.raises(MissingVariablesError):
        render("s", None, "{{ name }}", [{"name": "name"}], {"name": None})


def test_optional_variable_default_filter() -> None:
    template = "Expires in {{ minutes | default(10) }} minutes"
    assert render("s", None, template, OTP_VARS[2:], {}).real.text == "Expires in 10 minutes"
    assert render("s", None, template, OTP_VARS[2:], {"minutes": 5}).real.text == (
        "Expires in 5 minutes"
    )


def test_optional_variable_without_default_is_an_error() -> None:
    with pytest.raises(RenderError) as excinfo:
        render("s", None, "{{ minutes }}", OTP_VARS[2:], {})
    assert excinfo.value.field == "text"


def test_undeclared_values_are_ignored() -> None:
    result = render("s", None, "{{ name }}", [{"name": "name"}], {"name": "A", "extra": "B"})
    assert result.real.text == "A"
    assert result.variables_used == ["name"]


def test_html_is_autoescaped_but_text_and_subject_are_not() -> None:
    value = '<script>alert("x")</script> & co'
    result = render(
        "Re: {{ v }}", "<p>{{ v }}</p>", "{{ v }}", [{"name": "v"}], {"v": value}
    )
    assert result.real.html == (
        "<p>&lt;script&gt;alert(&#34;x&#34;)&lt;/script&gt; &amp; co</p>"
    )
    assert result.real.text == value
    assert result.real.subject == f"Re: {value}"


def test_attribute_injection_is_escaped() -> None:
    result = render(
        "s", '<a href="{{ url }}">link</a>', None, [{"name": "url"}], {"url": '" onclick="x'}
    )
    assert result.real.html == '<a href="&#34; onclick=&#34;x">link</a>'


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Hello\nworld", "Hello world"),
        ("Hello\r\nBcc: evil@example.com", "Hello Bcc: evil@example.com"),
        ("  a \n\n  b  ", "a b"),
        ("one line", "one line"),
    ],
)
def test_clean_subject(raw: str, expected: str) -> None:
    assert clean_subject(raw) == expected


def test_subject_newlines_from_values_are_collapsed() -> None:
    result = render(
        "Hi {{ name }}", None, "t", [{"name": "name"}], {"name": "A\r\nBcc: evil@example.com"}
    )
    assert "\n" not in result.real.subject and "\r" not in result.real.subject
    assert result.real.subject == "Hi A Bcc: evil@example.com"


def test_complex_values_and_loops() -> None:
    result = render(
        "s",
        None,
        "{% for item in items %}{{ item.name }}={{ item.qty }};{% endfor %}",
        [{"name": "items"}],
        {"items": [{"name": "a", "qty": 1}, {"name": "b", "qty": 2}]},
    )
    assert result.real.text == "a=1;b=2;"


def test_sample_values() -> None:
    assert sample_values(OTP_VARS) == {"name": "Amina", "otp_code": "123456", "minutes": 10}
    assert sample_values([{"name": "x"}]) == {}


# --- sandbox ---------------------------------------------------------------------------

SANDBOX_ESCAPES = [
    "{{ ''.__class__ }}",
    "{{ ''.__class__.__mro__[1].__subclasses__() }}",
    "{{ x.__class__.__base__ }}",
    "{{ x.__init__.__globals__ }}",
    "{{ cycler.__init__.__globals__.os }}",
    "{{ lipsum.__globals__['os'].popen('id').read() }}",
    "{{ namespace.__init__.__globals__ }}",
    "{{ x.__dict__ }}",
    "{{ ''|attr('__class__') }}",
    "{{ (x|attr('__class__')).__mro__ }}",
    "{{ x.mro() }}",
    "{{ items.append(1) }}",
    "{{ items.pop() }}",
    "{{ conf.update({'a': 1}) }}",
    "{{ range.__self__ }}",
    "{{ 2 ** 1000000 }}",
    "{{ 'a' * 100000000 }}",
    "{% for i in range(10000000) %}{% endfor %}",
    "{{ ''.format.__globals__ }}",
    "{{ '{0.__class__}'.format(x) }}",
]


@pytest.mark.parametrize("payload", SANDBOX_ESCAPES)
def test_sandbox_blocks_escapes(payload: str) -> None:
    variables = [{"name": "x"}, {"name": "items"}, {"name": "conf"}]
    values: dict[str, Any] = {"x": "value", "items": [1, 2], "conf": {"k": "v"}}
    try:
        result = render("s", payload, payload, variables, values)
    except RenderError:
        return  # blocked loudly: good
    # Blocked quietly: unsafe attributes render as undefined/empty, never as internals.
    for output in (result.real.html or "", result.real.text or ""):
        assert "class" not in output
        assert "module" not in output
        assert "uid=" not in output
        assert "function" not in output
    assert values["items"] == [1, 2]
    assert values["conf"] == {"k": "v"}


def test_sandbox_escape_in_subject() -> None:
    with pytest.raises(RenderError) as excinfo:
        render("{{ ''.__class__.__mro__ }}", None, "t", [], {})
    assert excinfo.value.field == "subject"


def test_render_error_does_not_leak_values() -> None:
    with pytest.raises(RenderError) as excinfo:
        render(
            "s", None, "{{ otp_code.missing_attr }}", OTP_VARS[1:2], {"otp_code": "998877"}
        )
    assert "998877" not in str(excinfo.value)


def test_validate_does_not_need_values_and_does_not_execute() -> None:
    # Validation parses only; it never runs code.
    validate_template("s", "{{ x.__class__ }}", None, [{"name": "x"}])
