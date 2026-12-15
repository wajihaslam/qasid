"""Sandboxed template rendering (SPEC section 10).

* ``validate_template`` checks syntax and that every variable used is declared.
* ``render`` produces the real content and a masked copy in which sensitive values are
  replaced by ``MASK``. Only the masked copy may be stored or shown.

Templates run in Jinja2's immutable sandbox with StrictUndefined. HTML is autoescaped;
subject and text are not. Error messages name variables but never include their values.
"""

from __future__ import annotations

import operator
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from jinja2 import StrictUndefined, TemplateSyntaxError, meta
from jinja2.exceptions import SecurityError, TemplateError, UndefinedError
from jinja2.sandbox import ImmutableSandboxedEnvironment
from pydantic import BaseModel, ConfigDict, Field, ValidationError

MASK = "••••••"
MAX_OUTPUT_CHARS = 1_000_000
MAX_POWER_EXPONENT = 100
_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
# Every character str.splitlines() treats as a line break: email libraries refuse them in
# headers (or split on them), so a subject must not keep any.
_NEWLINES = re.compile(r"\s*[\r\n\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029]+\s*")
# Other control characters (NUL, ESC, DEL, ...) have no place in a header either.
_CONTROL = re.compile(r"[\x00-\x08\x0e-\x1b\x1f\x7f]")
# For header values that are not cleaned but refused (display names): line breaks and
# control characters, tab excepted.
_HEADER_UNSAFE = re.compile(r"[\x00-\x08\x0a-\x1f\x7f\x85\u2028\u2029]")


class VariableSpec(BaseModel):
    """One declared template variable: {name, required, sensitive, sample}."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=_NAME.pattern)
    required: bool = True
    sensitive: bool = False
    sample: Any = None


class TemplateValidationError(ValueError):
    """The template cannot be saved. ``errors`` is a list of {field, message}."""

    def __init__(self, errors: list[dict[str, str]]) -> None:
        self.errors = errors
        super().__init__("; ".join(f"{e['field']}: {e['message']}" for e in errors))


class MissingVariablesError(ValueError):
    """Required variables were not supplied at render time."""

    def __init__(self, missing: Sequence[str]) -> None:
        self.missing = list(missing)
        super().__init__("missing required variables: " + ", ".join(self.missing))


class RenderError(ValueError):
    """The template failed while rendering (sandbox violation, bad value type, ...)."""

    def __init__(self, field: str, message: str) -> None:
        self.field = field
        self.message = message
        super().__init__(f"{field}: {message}")


@dataclass(frozen=True)
class RenderedContent:
    subject: str
    html: str | None
    text: str | None


@dataclass(frozen=True)
class RenderResult:
    real: RenderedContent
    masked: RenderedContent
    has_sensitive: bool
    variables_used: list[str] = field(default_factory=list)


class _Sandbox(ImmutableSandboxedEnvironment):
    """Immutable sandbox that also refuses huge ``**`` and ``*`` results."""

    intercepted_binops = frozenset({"**", "*"})

    def call_binop(self, context: Any, operator_name: str, left: Any, right: Any) -> Any:
        if operator_name == "**":
            if isinstance(right, int | float) and abs(right) > MAX_POWER_EXPONENT:
                raise SecurityError("exponent too large")
            return operator.pow(left, right)
        if operator_name == "*":
            for seq, count in ((left, right), (right, left)):
                if (
                    isinstance(seq, str | list | tuple)
                    and isinstance(count, int)
                    and len(seq) * count > MAX_OUTPUT_CHARS
                ):
                    raise SecurityError("repeated sequence too large")
            return operator.mul(left, right)
        return super().call_binop(context, operator_name, left, right)


def _make_env(autoescape: bool) -> _Sandbox:
    return _Sandbox(
        autoescape=autoescape,
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=False,
    )


_HTML_ENV = _make_env(autoescape=True)
_PLAIN_ENV = _make_env(autoescape=False)


def _env_for(part: str) -> _Sandbox:
    return _HTML_ENV if part == "html" else _PLAIN_ENV


def parse_variables(
    variables_spec: Iterable[Mapping[str, Any] | VariableSpec],
) -> list[VariableSpec]:
    """Validate a variables list. Raises TemplateValidationError."""
    specs: list[VariableSpec] = []
    errors: list[dict[str, str]] = []
    seen: set[str] = set()
    for index, raw in enumerate(variables_spec):
        try:
            spec = raw if isinstance(raw, VariableSpec) else VariableSpec.model_validate(raw)
        except ValidationError as exc:
            for err in exc.errors():
                loc = ".".join(str(part) for part in err["loc"])
                errors.append({"field": f"variables.{index}.{loc}", "message": err["msg"]})
            continue
        if spec.name in seen:
            errors.append(
                {"field": f"variables.{index}.name", "message": f"duplicate variable {spec.name!r}"}
            )
            continue
        seen.add(spec.name)
        specs.append(spec)
    if errors:
        raise TemplateValidationError(errors)
    return specs


def _parts(subject: str | None, html: str | None, text: str | None) -> dict[str, str]:
    return {
        name: source
        for name, source in (("subject", subject), ("html", html), ("text", text))
        if source is not None
    }


def validate_template(
    subject: str | None,
    html: str | None,
    text: str | None,
    variables_spec: Iterable[Mapping[str, Any] | VariableSpec],
) -> list[VariableSpec]:
    """Check a template before it is saved; return the parsed variable specs.

    Rejects: an empty subject, no body, syntax errors, and variables used but not declared.
    """
    errors: list[dict[str, str]] = []
    try:
        specs = parse_variables(variables_spec)
    except TemplateValidationError as exc:
        errors.extend(exc.errors)
        specs = []
    declared = {spec.name for spec in specs}

    if not subject or not subject.strip():
        errors.append({"field": "subject", "message": "subject is required"})
    if not (html and html.strip()) and not (text and text.strip()):
        errors.append({"field": "html", "message": "html or text is required"})

    for part, source in _parts(subject, html, text).items():
        env = _env_for(part)
        try:
            ast = env.parse(source)
        except TemplateSyntaxError as exc:
            errors.append({"field": part, "message": f"line {exc.lineno}: {exc.message}"})
            continue
        used = meta.find_undeclared_variables(ast) - set(env.globals)
        for name in sorted(used - declared):
            errors.append({"field": part, "message": f"variable {name!r} is not declared"})

    if errors:
        raise TemplateValidationError(errors)
    return specs


def _render_part(part: str, source: str, context: Mapping[str, Any]) -> str:
    try:
        output = _env_for(part).from_string(source).render(context)
    except UndefinedError as exc:
        raise RenderError(part, f"undefined value: {exc.message}") from None
    except SecurityError as exc:
        raise RenderError(part, f"not allowed in templates: {exc}") from None
    except TemplateError as exc:
        raise RenderError(part, str(exc.message or type(exc).__name__)) from None
    except (TypeError, ValueError, ArithmeticError, LookupError) as exc:
        raise RenderError(part, f"{type(exc).__name__} while rendering") from None
    if len(output) > MAX_OUTPUT_CHARS:
        raise RenderError(part, "rendered output is too large")
    return output


def header_safe(value: str) -> bool:
    """True when ``value`` can go into an email header as is (no line breaks or controls).

    Used for display names (a send's from_name, a client's default_from_name), which are
    refused rather than silently changed.
    """
    return _HEADER_UNSAFE.search(value) is None


def clean_subject(subject: str) -> str:
    """Collapse line breaks (and the whitespace around them) to single spaces.

    Also removes other control characters, so a subject can never inject a header.
    """
    return _CONTROL.sub("", _NEWLINES.sub(" ", subject)).strip()


def render(
    subject: str,
    html: str | None,
    text: str | None,
    variables_spec: Iterable[Mapping[str, Any] | VariableSpec],
    values: Mapping[str, Any] | None,
) -> RenderResult:
    """Render real and masked content.

    Only declared variables are passed to the template; undeclared values are ignored.
    Optional variables that are not supplied stay undefined, so templates should use
    ``{{ name | default('...') }}`` for them. Raises MissingVariablesError or RenderError.
    """
    specs = parse_variables(variables_spec)
    values = dict(values or {})
    missing = [s.name for s in specs if s.required and values.get(s.name) is None]
    if missing:
        raise MissingVariablesError(missing)

    real_ctx: dict[str, Any] = {}
    masked_ctx: dict[str, Any] = {}
    has_sensitive = False
    for spec in specs:
        if spec.name not in values or values[spec.name] is None:
            continue
        real_ctx[spec.name] = values[spec.name]
        if spec.sensitive:
            masked_ctx[spec.name] = MASK
            has_sensitive = True
        else:
            masked_ctx[spec.name] = values[spec.name]

    sources = _parts(subject, html, text)

    def _render_all(context: Mapping[str, Any]) -> RenderedContent:
        out = {part: _render_part(part, source, context) for part, source in sources.items()}
        return RenderedContent(
            subject=clean_subject(out["subject"]),
            html=out.get("html"),
            text=out.get("text"),
        )

    real = _render_all(real_ctx)
    masked = _render_all(masked_ctx) if has_sensitive else real
    return RenderResult(
        real=real, masked=masked, has_sensitive=has_sensitive, variables_used=sorted(real_ctx)
    )


def sample_values(variables_spec: Iterable[Mapping[str, Any] | VariableSpec]) -> dict[str, Any]:
    """Values for a preview built from each variable's sample (unset samples are skipped)."""
    return {s.name: s.sample for s in parse_variables(variables_spec) if s.sample is not None}
