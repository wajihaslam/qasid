"""Commands: create-client, create-key, bootstrap-admin-key."""

from __future__ import annotations

import argparse
import sys

from app.core.audit import CLI_ACTOR
from app.core.config import Settings, get_settings
from app.core.db import session_scope
from app.core.models import ApiKey, Client
from app.core.security import ALL_SCOPES, SEND_KEY_SCOPES, TEMPLATE_KEY_SCOPES, Scope
from app.providers.registry import providers_by_name
from app.services.api_keys import ApiKeyError, create_api_key
from app.services.clients import (
    ADMIN_CLIENT_NAME,
    ClientError,
    create_client,
    get_client_by_name,
    use_default_provider,
)


def _csv(value: str | None) -> list[str]:
    return [part.strip() for part in (value or "").split(",") if part.strip()]


def _print_key(label: str, api_key: ApiKey, key: str) -> None:
    print(f"  {label}")
    print(f"    name:   {api_key.name}")
    print(f"    scopes: {', '.join(api_key.scopes)}")
    print(f"    key:    {key}")


def _shown_once() -> None:
    print()
    print("These keys are shown once and cannot be recovered. Store them in a secret manager.")


def _fail(message: str | Exception) -> int:
    messages = message.messages if isinstance(message, ClientError) else [str(message)]
    for line in messages:
        print(f"error: {line}", file=sys.stderr)
    return 1


async def create_client_command(args: argparse.Namespace) -> int:
    settings = get_settings()
    providers = _csv(args.providers)
    try:
        async with session_scope(settings) as session:
            client = await create_client(
                session,
                settings,
                CLI_ACTOR,
                name=args.name,
                allowed_providers=providers,
                default_provider=args.default or (providers[0] if providers else None),
                fallback_providers=_csv(args.fallback),
                default_from_email=args.from_email,
                default_from_name=args.from_name,
                allowed_sender_domains=_csv(args.sender_domains),
                rate_limit_per_minute=args.rate_limit,
            )
            send_key, send_secret = await create_api_key(
                session, CLI_ACTOR, client, "send", SEND_KEY_SCOPES
            )
            template_key, template_secret = await create_api_key(
                session, CLI_ACTOR, client, "templates", TEMPLATE_KEY_SCOPES
            )
    except (ClientError, ApiKeyError) as exc:
        return _fail(exc)

    unconfigured = _unconfigured(settings, client.allowed_providers)
    print(f"Created client {client.name} ({client.id})")
    print(f"  providers: {', '.join(client.allowed_providers) or '-'}"
          f" (default {client.default_provider or '-'},"
          f" fallback {', '.join(client.fallback_providers) or '-'})")
    print(f"  from:      {client.default_from_name} <{client.default_from_email}>")
    print(f"  sender domains: {', '.join(client.allowed_sender_domains)}")
    if unconfigured:
        print(f"  warning: not configured in .env yet: {', '.join(unconfigured)}")
    print()
    _print_key("Send key", send_key, send_secret)
    _print_key("Template key", template_key, template_secret)
    _shown_once()
    return 0


def _unconfigured(settings: Settings, names: list[str]) -> list[str]:
    providers = providers_by_name(settings)
    return [name for name in names if name in providers and not providers[name].is_configured()]


async def create_key_command(args: argparse.Namespace) -> int:
    settings = get_settings()
    try:
        async with session_scope(settings) as session:
            client = await get_client_by_name(session, args.client)
            if client is None:
                return _fail(f"no client named {args.client!r}")
            api_key, secret = await create_api_key(
                session, CLI_ACTOR, client, args.name, _csv(args.scopes)
            )
    except ApiKeyError as exc:
        return _fail(exc)
    print(f"Created key for client {client.name}")
    _print_key("Key", api_key, secret)
    _shown_once()
    return 0


async def bootstrap_admin_key_command(args: argparse.Namespace) -> int:
    settings = get_settings()
    try:
        async with session_scope(settings) as session:
            client: Client | None = await get_client_by_name(session, ADMIN_CLIENT_NAME)
            created = client is None
            if client is None:
                provider = args.provider.strip().lower() if args.provider else None
                client = await create_client(
                    session,
                    settings,
                    CLI_ACTOR,
                    name=ADMIN_CLIENT_NAME,
                    allowed_providers=[provider] if provider else [],
                    default_provider=provider,
                )
            elif args.provider:
                await use_default_provider(session, settings, CLI_ACTOR, client, args.provider)
            api_key, secret = await create_api_key(
                session, CLI_ACTOR, client, args.name, [Scope.ADMIN]
            )
    except (ClientError, ApiKeyError) as exc:
        return _fail(exc)
    if created:
        print(f"Created client {ADMIN_CLIENT_NAME} ({client.id})")
    print(f"  provider: {client.default_provider or '-'}"
          + ("" if client.default_provider else
             "  (alerts cannot be emailed; rerun with --provider to set one)"))
    unconfigured = _unconfigured(settings, list(client.allowed_providers or []))
    if unconfigured:
        print(f"  warning: not configured in .env yet: {', '.join(unconfigured)}")
    _print_key("Admin key", api_key, secret)
    _shown_once()
    return 0


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = subparsers.add_parser(
        "create-client",
        help="create a client and print a send key and a template key",
        description="Create a client. Prints a send key (messages:send, messages:read, "
        "providers:read) and a template key (templates:read, templates:write).",
    )
    p.add_argument("--name", required=True, help="unique slug, e.g. acme")
    p.add_argument("--providers", required=True, help="allowed providers, comma separated")
    p.add_argument("--default", help="default provider (defaults to the first allowed)")
    p.add_argument("--fallback", default="", help="fallback providers in order, comma separated")
    p.add_argument("--from-email", help="default from address (DEFAULT_FROM_EMAIL if unset)")
    p.add_argument("--from-name", help="default from name (DEFAULT_FROM_NAME if unset)")
    p.add_argument(
        "--sender-domains",
        default="",
        help="allowed sender domains, comma separated (the from email's domain if unset)",
    )
    p.add_argument("--rate-limit", type=int, help="messages per minute for this client")
    p.set_defaults(handler=create_client_command)

    p = subparsers.add_parser("create-key", help="create an API key for a client")
    p.add_argument("--client", required=True, help="client name")
    p.add_argument("--name", required=True, help="a label for the key")
    p.add_argument(
        "--scopes", required=True, help=f"comma separated: {', '.join(sorted(ALL_SCOPES))}"
    )
    p.set_defaults(handler=create_key_command)

    p = subparsers.add_parser(
        "bootstrap-admin-key",
        help=f"create the '{ADMIN_CLIENT_NAME}' client if needed and an admin-scope key",
    )
    p.add_argument("--name", default="bootstrap", help="a label for the key")
    p.add_argument(
        "--provider",
        help="make this provider the admin client's default (needed to email alerts to "
        "ALERT_EMAIL); also changes an existing admin client",
    )
    p.set_defaults(handler=bootstrap_admin_key_command)
