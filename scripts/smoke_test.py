#!/usr/bin/env python3
"""End-to-end smoke test against a running Qasid stack with Mailpit (compose profile "dev").

    python3 scripts/smoke_test.py            # from the project directory, stack running

Steps: check /health; get an admin key (bootstrap-admin-key through the CLI in the api
container, or QASID_ADMIN_KEY); create a temporary client and key through the admin API;
create and publish a template; send it to a unique address through Mailpit's SMTP provider;
poll until the message is sent; find the email through Mailpit's API and check its content;
then clean up: delete the email and the template, revoke the keys and disable the client
(clients cannot be deleted in v1). Prints PASS or FAIL per step; exits 1 on any failure.

Standard library only, so it runs with any Python 3.9+ on the host.

Environment (all optional):
  QASID_API_URL       default http://127.0.0.1:${API_PORT:-48250}
  MAILPIT_URL         default http://127.0.0.1:${MAILPIT_WEB_PORT:-48251}
  QASID_ADMIN_KEY     an admin-scope key; when unset one is made with bootstrap-admin-key
                      and revoked at the end
  SMOKE_PROVIDER      provider to send with, default smtp_mailpit
  SMOKE_FROM_DOMAIN   sender domain, default qasid.local
  SMOKE_TIMEOUT       seconds to wait for delivery, default 60
"""

from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

API_URL = os.environ.get(
    "QASID_API_URL", f"http://127.0.0.1:{os.environ.get('API_PORT', '48250')}"
).rstrip("/")
MAILPIT_URL = os.environ.get(
    "MAILPIT_URL", f"http://127.0.0.1:{os.environ.get('MAILPIT_WEB_PORT', '48251')}"
).rstrip("/")
PROVIDER = os.environ.get("SMOKE_PROVIDER", "smtp_mailpit")
FROM_DOMAIN = os.environ.get("SMOKE_FROM_DOMAIN", "qasid.local")
TIMEOUT = float(os.environ.get("SMOKE_TIMEOUT", "60"))
PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

RUN = f"{time.strftime('%Y%m%d%H%M%S', time.gmtime())}-{secrets.token_hex(3)}"
CLIENT_NAME = f"smoke-{RUN}"
RECIPIENT = f"smoke-{RUN}@example.com"
# Letters that cannot occur in a UUID or timestamp, so a match is never a coincidence.
CODE = f"zq{secrets.randbelow(10**6):06d}"


class StepError(Exception):
    pass


class HttpError(StepError):
    def __init__(self, method: str, url: str, status: int, body: str) -> None:
        super().__init__(f"{method} {url} -> HTTP {status}: {body[:300]}")
        self.status = status


def http(
    method: str,
    url: str,
    body: Any = None,
    key: str | None = None,
    headers: dict[str, str] | None = None,
) -> Any:
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, method=method)  # noqa: S310
    request.add_header("Accept", "application/json")
    if data is not None:
        request.add_header("Content-Type", "application/json")
    if key:
        request.add_header("Authorization", f"Bearer {key}")
    for name, value in (headers or {}).items():
        request.add_header(name, value)
    try:
        with urllib.request.urlopen(request, timeout=15) as response:  # noqa: S310
            raw = response.read()
            content_type = response.headers.get("Content-Type", "")
    except urllib.error.HTTPError as exc:
        raise HttpError(method, url, exc.code, exc.read().decode(errors="replace")) from None
    except urllib.error.URLError as exc:
        raise StepError(f"{method} {url}: {exc.reason}") from None
    if not raw:
        return None
    if "json" in content_type:
        return json.loads(raw)
    return raw.decode(errors="replace")


def api(method: str, path: str, key: str, body: Any = None, **headers: str) -> Any:
    return http(method, API_URL + path, body, key, headers)


# --- state shared between steps and cleanup -------------------------------------------------

state: dict[str, Any] = {}


def step_health() -> str:
    result = http("GET", f"{API_URL}/health")
    if result.get("status") != "ok":
        raise StepError(f"unexpected health response {result}")
    return f"{API_URL} is healthy"


def step_admin_key() -> str:
    key = os.environ.get("QASID_ADMIN_KEY")
    if key:
        state["admin_key"] = key
        return "using QASID_ADMIN_KEY"
    command = [
        "docker", "compose", "exec", "-T", "api",
        "python", "-m", "app.cli", "bootstrap-admin-key", "--name", CLIENT_NAME,
    ]
    result = subprocess.run(  # noqa: S603
        command, cwd=PROJECT_DIR, capture_output=True, text=True, timeout=120, check=False
    )
    if result.returncode != 0:
        raise StepError(f"bootstrap-admin-key failed: {result.stderr.strip()[:300]}")
    match = re.search(r"key:\s+(qk_\S+)", result.stdout)
    if not match:
        raise StepError("bootstrap-admin-key printed no key")
    state["admin_key"] = match.group(1)
    state["revoke_admin_key"] = True
    return "created a temporary admin key with bootstrap-admin-key"


def step_create_client() -> str:
    client = api("POST", "/v1/admin/clients", state["admin_key"], {
        "name": CLIENT_NAME,
        "allowed_providers": [PROVIDER],
        "default_provider": PROVIDER,
        "default_from_email": f"smoke@{FROM_DOMAIN}",
        "default_from_name": "Qasid smoke test",
        "allowed_sender_domains": [FROM_DOMAIN],
    })
    state["client_id"] = client["id"]
    key = api("POST", f"/v1/admin/clients/{client['id']}/keys", state["admin_key"], {
        "name": "smoke", "scopes": ["messages:send", "messages:read", "templates:write"],
    })
    state["key"] = key["key"]
    state["key_id"] = key["id"]
    return f"client {CLIENT_NAME} with a key"


def step_create_template() -> str:
    api("POST", "/v1/templates", state["key"], {
        "key": "smoke-test",
        "name": "Smoke test",
        "subject": "Qasid smoke test {{ run }}",
        "html": "<p>Smoke test {{ run }}. Your code is <b>{{ code }}</b>.</p>",
        "text": "Smoke test {{ run }}. Your code is {{ code }}.",
        "variables": [
            {"name": "run", "required": True, "sensitive": False, "sample": "x"},
            {"name": "code", "required": True, "sensitive": True, "sample": "000000"},
        ],
        "publish": True,
    })
    state["template"] = True
    return "template smoke-test created and published"


def step_send() -> str:
    message = api(
        "POST", "/v1/messages", state["key"],
        {"to": [RECIPIENT], "template": "smoke-test",
         "variables": {"run": RUN, "code": CODE}},
        **{"Idempotency-Key": f"smoke-{RUN}"},
    )
    state["message_id"] = message["id"]
    if CODE in json.dumps(message):
        raise StepError("the API response contains the sensitive code")
    return f"message {message['id']} accepted ({message['status']})"


def step_wait_sent() -> str:
    deadline = time.monotonic() + TIMEOUT
    status = "?"
    while time.monotonic() < deadline:
        message = api("GET", f"/v1/messages/{state['message_id']}", state["key"])
        status = message["status"]
        if status == "sent":
            return f"sent via {message['provider_used']} after {message['attempts']} attempt(s)"
        if status == "failed":
            raise StepError(f"the message failed: {message['last_error']}")
        time.sleep(1)
    raise StepError(f"still {status} after {TIMEOUT:.0f}s (is the worker running?)")


def step_mailpit() -> str:
    query = urllib.parse.urlencode({"query": f'to:"{RECIPIENT}"'})
    deadline = time.monotonic() + 20
    found: list[dict[str, Any]] = []
    while time.monotonic() < deadline and not found:
        found = http("GET", f"{MAILPIT_URL}/api/v1/search?{query}").get("messages") or []
        if not found:
            time.sleep(1)
    if not found:
        raise StepError(f"no email to {RECIPIENT} in Mailpit at {MAILPIT_URL}")
    state["mailpit_ids"] = [m["ID"] for m in found]
    email = http("GET", f"{MAILPIT_URL}/api/v1/message/{found[0]['ID']}")
    if email.get("Subject") != f"Qasid smoke test {RUN}":
        raise StepError(f"unexpected subject {email.get('Subject')!r}")
    if CODE not in (email.get("Text") or "") or CODE not in (email.get("HTML") or ""):
        raise StepError("the email does not contain the real code")
    sender = (email.get("From") or {}).get("Address")
    if sender != f"smoke@{FROM_DOMAIN}":
        raise StepError(f"unexpected sender {sender!r}")
    return "email arrived with the right subject, sender and code"


def step_stored_masked() -> str:
    # The stored copy must hold the mask, never the code.
    message = api("GET", f"/v1/messages/{state['message_id']}", state["key"])
    if CODE in json.dumps(message):
        raise StepError("the stored message exposes the sensitive code")
    return "the API exposes no sensitive value"


# --- cleanup --------------------------------------------------------------------------------


def cleanup() -> list[tuple[str, bool, str]]:
    results: list[tuple[str, bool, str]] = []

    def attempt(name: str, action: Callable[[], None]) -> None:
        try:
            action()
            results.append((name, True, ""))
        except Exception as exc:
            results.append((name, False, str(exc)))

    admin_key = state.get("admin_key")
    if state.get("mailpit_ids"):
        attempt("delete the email from Mailpit", lambda: http(
            "DELETE", f"{MAILPIT_URL}/api/v1/messages", {"IDs": state["mailpit_ids"]}))
    if state.get("template"):
        attempt("delete the template", lambda: api(
            "DELETE", "/v1/templates/smoke-test", state["key"]))
    if admin_key and state.get("key_id"):
        attempt("revoke the client's key", lambda: api(
            "DELETE", f"/v1/admin/keys/{state['key_id']}", admin_key))
    if admin_key and state.get("client_id"):
        attempt("disable the client", lambda: api(
            "PATCH", f"/v1/admin/clients/{state['client_id']}", admin_key, {"is_active": False}))
    if admin_key and state.get("revoke_admin_key"):
        def revoke_admin() -> None:
            admin = next(c for c in api("GET", "/v1/admin/clients", admin_key)["items"]
                         if c["name"] == "admin")
            keys = api("GET", f"/v1/admin/clients/{admin['id']}/keys", admin_key)["items"]
            mine = next(k for k in keys if k["name"] == CLIENT_NAME and k["is_active"])
            api("DELETE", f"/v1/admin/keys/{mine['id']}", admin_key)

        attempt("revoke the temporary admin key", revoke_admin)
    return results


STEPS: list[tuple[str, Callable[[], str]]] = [
    ("API health", step_health),
    ("admin key", step_admin_key),
    ("create a temporary client and key", step_create_client),
    ("create a template", step_create_template),
    ("send to Mailpit", step_send),
    ("wait until sent", step_wait_sent),
    ("email arrived in Mailpit", step_mailpit),
    ("stored copy is masked", step_stored_masked),
]


def main() -> int:
    print(f"Qasid smoke test {RUN}: API {API_URL}, Mailpit {MAILPIT_URL}, provider {PROVIDER}")
    failed = False
    for name, run in STEPS:
        if failed:
            print(f"SKIP  {name}")
            continue
        try:
            detail = run()
            print(f"PASS  {name}: {detail}")
        except Exception as exc:
            failed = True
            print(f"FAIL  {name}: {exc}")
    for name, ok, detail in cleanup():
        print(f"{'PASS' if ok else 'FAIL'}  cleanup: {name}{': ' + detail if detail else ''}")
        failed = failed or not ok
    print("RESULT: FAIL" if failed else "RESULT: PASS")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
