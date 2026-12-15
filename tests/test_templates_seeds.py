"""The Acme seed files validate, render with their samples, and follow the HTML rules."""

from __future__ import annotations

import html as html_lib
import re
from pathlib import Path
from typing import Any

import pytest

from app.cli.templates import load_seeds
from app.rendering.engine import MASK, render, sample_values
from app.services.templates_service import validate_content

ACME = Path(__file__).resolve().parents[1] / "seeds" / "acme"
FOOTER = "You received this email because you have a Acme account."
SEEDS = {seed["key"]: seed for _, seed in load_seeds(ACME)}


def visible_text(markup: str) -> str:
    markup = re.sub(r"<(head|title)\b.*?</\1>", " ", markup, flags=re.S)
    return " ".join(html_lib.unescape(re.sub(r"<[^>]+>", " ", markup)).split())


def rendered(seed: dict[str, Any]) -> Any:
    return render(seed["subject"], seed["html"], seed["text"], seed["variables"],
                  sample_values(seed["variables"]))


def test_all_three_seeds_exist() -> None:
    assert sorted(SEEDS) == ["otp-code", "security-notice", "welcome"]
    for path in ACME.glob("*.json"):
        assert path.stem == SEEDS[path.stem]["key"]


@pytest.mark.parametrize("key", ["otp-code", "welcome", "security-notice"])
def test_seed_validates_and_renders_with_samples(key: str) -> None:
    seed = SEEDS[key]
    validate_content(seed["subject"], seed["html"], seed["text"], seed["variables"])
    result = rendered(seed)
    assert result.real.text and result.real.html
    assert "{{" not in result.real.html and "{{" not in result.real.text


@pytest.mark.parametrize("key", ["otp-code", "welcome", "security-notice"])
def test_seed_html_rules(key: str) -> None:
    markup = rendered(SEEDS[key]).real.html
    lowered = markup.lower()
    assert lowered.count("<table") == 1
    assert 'width="600"' in markup and "max-width:600px" in markup
    assert 'align="center"' in markup
    for forbidden in ("<img", "<script", "<link", "<style", "src=", "url(", "@import",
                      "class=", "<iframe", "background-image"):
        assert forbidden not in lowered, forbidden
    assert "-apple-system" in markup and "Segoe UI" in markup
    assert "#ffffff" in lowered and "#f3f4f6" in lowered
    assert re.search(r">\s*Acme\s*<", markup), "plain-text wordmark"
    assert FOOTER in visible_text(markup)
    # Only links are allowed to point anywhere, and only to the login URL.
    assert re.findall(r"https?://[^\s\"'<]+", markup) == (
        ["https://onboarding.example.com"] * 2 if key == "welcome" else []
    )


@pytest.mark.parametrize("key", ["otp-code", "welcome", "security-notice"])
@pytest.mark.parametrize("use_samples", [True, False])
def test_seed_html_has_the_same_wording_as_text(key: str, use_samples: bool) -> None:
    seed = SEEDS[key]
    values = sample_values(seed["variables"])
    if not use_samples:  # optional variables fall back to their defaults in both versions
        values = {v["name"]: values[v["name"]] for v in seed["variables"] if v["required"]}
    result = render(seed["subject"], seed["html"], seed["text"], seed["variables"], values)
    html_text = visible_text(result.real.html or "")
    for line in (result.real.text or "").splitlines():
        if line.strip():
            assert " ".join(line.split()) in html_text, line


def test_otp_code_is_masked_and_not_in_subject() -> None:
    seed = SEEDS["otp-code"]
    assert "otp_code" not in seed["subject"]
    result = rendered(seed)
    assert result.has_sensitive
    assert "482913" in (result.real.text or "") and "482913" in (result.real.html or "")
    for part in (result.masked.subject, result.masked.html, result.masked.text):
        assert part is not None and "482913" not in part
    assert MASK in (result.masked.text or "") and MASK in (result.masked.html or "")
    assert re.search(r"monospace[^>]*>\s*482913\s*<", result.real.html or "")


def test_welcome_button_links_to_login_url() -> None:
    result = rendered(SEEDS["welcome"])
    assert result.real.subject == "Welcome to Acme, Ali"
    assert re.search(r'<a href="https://onboarding.example.com"[^>]*>Sign in to Acme</a>',
                     result.real.html or "")


def test_optional_defaults_match_the_text() -> None:
    seed = SEEDS["security-notice"]
    values = {"event_description": "Password changed.", "event_time": "now"}
    result = render(seed["subject"], seed["html"], seed["text"], seed["variables"], values)
    for part in (result.real.text or "", visible_text(result.real.html or "")):
        assert "Hi there," in part
        assert "support@example.com" in part


def test_variables_specs() -> None:
    by_key = {key: {v["name"]: v for v in seed["variables"]} for key, seed in SEEDS.items()}
    otp = by_key["otp-code"]
    assert otp["otp_code"]["sensitive"] and otp["otp_code"]["required"]
    assert otp["expires_in_minutes"]["required"] and not otp["expires_in_minutes"]["sensitive"]
    assert not otp["customer_name"]["required"] and not otp["purpose"]["required"]
    assert [n for n, v in by_key["welcome"].items() if v["required"]] == [
        "customer_name", "login_url"]
    assert [n for n, v in by_key["security-notice"].items() if v["required"]] == [
        "event_description", "event_time"]
    sensitive = [n for vs in by_key.values() for n, v in vs.items() if v["sensitive"]]
    assert sensitive == ["otp_code"]
