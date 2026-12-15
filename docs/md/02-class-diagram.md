# 2. Class diagrams

Static structure of the code. Five views:

1. Data model (entity-relationship) — `app/core/models.py`
2. ORM classes and enums — `app/core/models.py`
3. Provider hierarchy — `app/providers/*`
4. Rendering, routing and request contexts — `app/rendering/engine.py`, `app/services/routing.py`, `app/core/security.py`, `app/admin/security.py`
5. Error hierarchy — `app/core/errors.py`, plus the service modules (functions, not classes)

Python modules in `app/services` are mostly function modules, not classes; they are shown
as `<<module>>` with their public functions.

## 2.1 Data model (ER)

Ten tables, all created by `migrations/versions/20261215_0001_foundation_schema.py`.
Overview first, then the columns in three groups.

```mermaid
erDiagram
    clients ||--o{ api_keys : "has"
    clients ||--o{ templates : "owns"
    clients ||--o{ messages : "sends"
    templates ||--o{ template_versions : "versions"
    messages ||--o{ message_events : "timeline"
    admin_users ||--o{ admin_sessions : "signs in"
    provider_settings
    audit_log
```

### Tenancy and delivery

```mermaid
erDiagram
    clients ||--o{ api_keys : "has"
    clients ||--o{ messages : "sends"
    messages ||--o{ message_events : "timeline"
    clients {
        uuid id PK
        string name UK "slug, e.g. acme"
        bool is_active
        string default_from_email
        string default_from_name
        json allowed_sender_domains
        json allowed_providers
        string default_provider
        json fallback_providers "ordered"
        int rate_limit_per_minute "nullable"
        datetime created_at
    }
    api_keys {
        uuid id PK
        uuid client_id FK
        string name
        string prefix "first 12 chars"
        string key_hash UK "sha256 hex"
        json scopes
        bool is_active
        datetime created_at
        datetime last_used_at
        datetime revoked_at
    }
    messages {
        uuid id PK
        uuid client_id FK "UK with idempotency_key"
        string idempotency_key
        json to
        json cc
        json bcc
        string from_email
        string from_name
        string reply_to
        text subject "masked"
        text html_masked
        text text_masked
        bool has_sensitive
        string template_key
        int template_version
        json metadata
        string requested_provider
        string provider_used
        string provider_message_id
        string status "queued sending sent failed"
        int attempts
        text last_error
        datetime created_at
        datetime updated_at
        datetime sent_at
        datetime body_purged_at
    }
    message_events {
        bigint id PK
        uuid message_id FK
        string event
        string provider
        text detail
        datetime created_at
    }
```

### Templates and providers

```mermaid
erDiagram
    clients ||--o{ templates : "owns"
    templates ||--o{ template_versions : "versions"
    clients {
        uuid id PK
        string name UK
    }
    templates {
        uuid id PK
        uuid client_id FK "UK with key"
        string key "slug"
        string name
        text description
        int published_version "nullable"
        int latest_version
        datetime created_at
        datetime updated_at
    }
    template_versions {
        uuid id PK
        uuid template_id FK "UK with version"
        int version
        text subject
        text html
        text text
        json variables "name required sensitive sample"
        string created_by
        datetime created_at
    }
    provider_settings {
        string name PK "e.g. resend, smtp_brevo"
        bool enabled
        datetime updated_at
        string updated_by
    }
```

### Admin users, sessions and audit

```mermaid
erDiagram
    admin_users ||--o{ admin_sessions : "signs in"
    admin_users {
        uuid id PK
        string username UK
        string password_hash "argon2"
        string role "admin editor viewer"
        text totp_secret_encrypted "Fernet"
        bool totp_enabled
        bool is_active
        int failed_logins
        datetime locked_until
        bool must_change_password
        datetime created_at
        datetime last_login_at
    }
    admin_sessions {
        uuid id PK
        uuid user_id FK
        string token_hash UK
        string csrf_token
        datetime created_at
        datetime last_seen_at
        datetime expires_at
        string ip
        string user_agent
        datetime revoked_at
    }
    audit_log {
        bigint id PK
        string actor_type "admin api_key system"
        string actor_id
        string action
        string target_type
        string target_id
        json details
        string ip
        datetime created_at
    }
```

Notes:

- `provider_settings` and `audit_log` have no foreign keys: provider names come from `.env`,
  and audit rows must survive deletion of what they describe.
- Indexes beyond PK/UK: `messages(client_id, created_at)`, `messages(status, created_at)`,
  `audit_log(action)`, `audit_log(created_at)`, all FK columns.
- `Message.metadata_` is the Python attribute for column `metadata` (reserved name in SQLAlchemy).
- All datetimes are `UTCDateTime` (aware UTC, also on SQLite); naive datetimes are rejected.

## 2.2 ORM classes and enums

```mermaid
classDiagram
    direction LR
    class Base {
        <<DeclarativeBase>>
        metadata: MetaData
        type_annotation_map
    }
    class Client
    class ApiKey
    class ProviderSetting
    class Template
    class TemplateVersion
    class Message
    class MessageEvent
    class AdminUser
    class AdminSession
    class AuditLog
    Base <|-- Client
    Base <|-- ApiKey
    Base <|-- ProviderSetting
    Base <|-- Template
    Base <|-- TemplateVersion
    Base <|-- Message
    Base <|-- MessageEvent
    Base <|-- AdminUser
    Base <|-- AdminSession
    Base <|-- AuditLog

    Client "1" --> "*" ApiKey : api_keys
    Template "1" --> "*" TemplateVersion : versions
    Message "1" --> "*" MessageEvent : events

    class MessageStatus {
        <<StrEnum>>
        QUEUED
        SENDING
        SENT
        FAILED
    }
    class MessageEventType {
        <<StrEnum>>
        QUEUED
        ATTEMPT
        SENT
        RETRY_SCHEDULED
        FAILED
        RETRIED_BY_ADMIN
    }
    class AdminRole {
        <<StrEnum>>
        ADMIN
        EDITOR
        VIEWER
    }
    class ActorType {
        <<StrEnum>>
        ADMIN
        API_KEY
        SYSTEM
    }
    class UTCDateTime {
        <<TypeDecorator>>
        process_bind_param()
        process_result_value()
    }
    Message ..> MessageStatus : status
    MessageEvent ..> MessageEventType : event
    AdminUser ..> AdminRole : role
    AuditLog ..> ActorType : actor_type
```

### Message status state machine

```mermaid
stateDiagram-v2
    [*] --> queued : accept_message (API 202)
    queued --> sending : send_message attempt n
    sending --> sent : a provider accepted it
    sending --> queued : retryable failure and attempts < MAX_SEND_ATTEMPTS (retry_scheduled)
    sending --> failed : non-retryable on every provider, or attempts exhausted
    queued --> failed : requeue_stuck and has_sensitive ("content no longer available")
    sending --> failed : requeue_stuck and has_sensitive
    failed --> queued : admin/editor retry (not has_sensitive, body not purged)
    sent --> [*]
    failed --> [*]
```

## 2.3 Provider hierarchy

```mermaid
classDiagram
    direction TB
    class EmailProvider {
        <<abstract>>
        +name: str
        +settings: Settings
        +is_configured()* bool
        +daily_limit() int | None
        +send(email: OutgoingEmail)* SendResult
    }
    class HttpProvider {
        <<abstract>>
        +timeout_seconds: float
        +transport
        +secrets() list
        +error(message, retryable) ProviderError
        +require_configured()
        +post(url, headers, json) Response
        +recipients(email) tuple
    }
    class ResendProvider {
        name = "resend"
        RESEND_API_KEY
        +payload(email) dict
        +send(email) SendResult
    }
    class PostmarkProvider {
        name = "postmark"
        POSTMARK_SERVER_TOKEN
        +payload(email) dict
        +send(email) SendResult
    }
    class SendgridProvider {
        name = "sendgrid"
        SENDGRID_API_KEY
        +payload(email) dict
        +send(email) SendResult
    }
    class SmtpProvider {
        name = "smtp_&lt;conn&gt;"
        +connection: SmtpConnection
        +timeout_seconds: float
        +is_configured() bool
        +send(email) SendResult
    }
    class ConsoleProvider {
        name = "console"
        CONSOLE_PROVIDER_ENABLED
        +send(email) SendResult
    }
    EmailProvider <|-- HttpProvider
    HttpProvider <|-- ResendProvider
    HttpProvider <|-- PostmarkProvider
    HttpProvider <|-- SendgridProvider
    EmailProvider <|-- SmtpProvider
    EmailProvider <|-- ConsoleProvider

    class registry {
        <<module>>
        PROVIDER_CLASSES: dict
        SMTP_PROVIDER_CLASS
        +build_providers(settings) list
        +providers_by_name(settings) dict
        +get_provider(settings, name)
    }
    registry ..> EmailProvider : builds
```

Value objects a provider works with:

```mermaid
classDiagram
    direction LR
    class EmailProvider {
        <<abstract>>
        +send(email) SendResult
    }
    class OutgoingEmail {
        <<dataclass frozen>>
        +message_id: str
        +to: list~str~
        +cc: list~str~
        +bcc: list~str~
        +from_email: str
        +from_name: str | None
        +reply_to: str | None
        +subject: str
        +html: str | None
        +text: str | None
        +headers: dict
        +metadata: dict
        +recipient_count: int
    }
    class SendResult {
        <<dataclass frozen>>
        +provider: str
        +provider_message_id: str | None
    }
    class ProviderError {
        <<Exception>>
        +message: str
        +retryable: bool
        +provider: str | None
    }
    class SmtpConnection {
        <<dataclass frozen>>
        +name: str
        +host: str | None
        +port: int
        +username: str | None
        +password: SecretStr | None
        +starttls: bool
        +use_tls: bool
        +provider_name: str
        +is_configured: bool
    }
    EmailProvider ..> OutgoingEmail : consumes
    EmailProvider ..> SendResult : returns
    EmailProvider ..> ProviderError : raises
    SmtpProvider --> SmtpConnection
    EmailProvider <|-- SmtpProvider
```

Retryable errors (`ProviderError.retryable = True`): timeouts, network errors, HTTP 429
and 5xx, SMTP 4xx. Anything else is permanent for that provider. Error messages are
passed through `http.py::redact` so credentials never reach logs or `last_error`.

Adding a provider: subclass `HttpProvider` (or `EmailProvider`), set `name`, implement
`is_configured` and `send`, add a setting to `app/core/config.py::Settings`, and add one
line to `registry.py::PROVIDER_CLASSES`.

## 2.4 Configuration, rendering, routing and request contexts

```mermaid
classDiagram
    direction LR
    class Settings {
        <<pydantic BaseSettings>>
        environment
        database_url
        redis_url
        app_secret_key: SecretStr
        default_from_email
        default_from_name
        max_send_attempts = 5
        retry_base_seconds = 10
        default_rate_limit_per_minute = 60
        body_retention_days = 30
        message_retention_days = 365
        session_idle_minutes = 30
        session_max_hours = 8
        login_max_failures = 5
        login_lock_minutes = 15
        alert_quota_percent = 80
        alert_email
        console_provider_enabled
        resend_api_key
        postmark_server_token
        sendgrid_api_key
        +smtp: dict~str, SmtpConnection~
        +daily_limits: dict~str, int~
        +is_production: bool
        +provider_names: list~str~
        +daily_limit(provider) int | None
    }
    class VariableSpec {
        <<pydantic BaseModel>>
        name: str
        required: bool = True
        sensitive: bool = False
        sample: Any
    }
    class RenderedContent {
        <<dataclass frozen>>
        subject: str
        html: str | None
        text: str | None
    }
    class RenderResult {
        <<dataclass frozen>>
        real: RenderedContent
        masked: RenderedContent
        has_sensitive: bool
        variables_used: list~str~
    }
    class engine {
        <<module app.rendering.engine>>
        +parse_variables(spec) list~VariableSpec~
        +validate_template(subject, html, text, variables)
        +render(subject, html, text, variables_spec, values) RenderResult
        +clean_subject(subject) str
        +sample_values(spec) dict
    }
    engine ..> VariableSpec
    engine ..> RenderResult
    RenderResult --> RenderedContent

    class ProviderState {
        <<dataclass frozen>>
        name: str
        configured: bool
        enabled: bool
        usage_today: int
        daily_limit: int | None
        +under_quota: bool
        +available: bool
        +as_dict() dict
    }
    class routing {
        <<module app.services.routing>>
        +provider_states(session, redis, settings) dict
        +build_chain(client, requested, states) list~str~
        +resolve_chain(session, redis, settings, client, requested) list~str~
        +set_provider_enabled(session, actor, name, enabled)
    }
    routing ..> ProviderState
    routing ..> Settings

    class AuthContext {
        <<dataclass frozen — API>>
        api_key: ApiKey
        client: Client
        +scopes: list~str~
        +has_scope(*required) bool
    }
    class Scope {
        <<StrEnum>>
        MESSAGES_SEND
        MESSAGES_READ
        TEMPLATES_READ
        TEMPLATES_WRITE
        PROVIDERS_READ
        ADMIN
    }
    class AdminContext {
        <<admin UI request>>
        user: AdminUser
        session: AdminSession
        +role: str
        +can(role) bool
    }
    class Actor {
        <<dataclass frozen>>
        type: ActorType
        id: str | None
        ip: str | None
    }
    AuthContext ..> Scope
    AdminContext ..> Actor : admin_actor()
```

`RenderResult.real` goes only into the arq job payload; `RenderResult.masked` is what is
stored in `messages` and shown in the admin UI.

## 2.5 Error hierarchy (RFC 9457 problem details)

```mermaid
classDiagram
    direction TB
    class Problem {
        <<Exception>>
        status: int
        title: str
        code: str | None
        detail: str | None
        extras: dict
        headers: dict
        +type: str  "urn:qasid:problem:code or about:blank"
        +to_dict(instance) dict
    }
    Problem <|-- BadRequest : 400
    Problem <|-- Unauthorized : 401
    Problem <|-- Forbidden : 403
    Problem <|-- NotFound : 404
    Problem <|-- Conflict : 409
    Problem <|-- RequestTooLarge : 413
    Problem <|-- Unprocessable : 422
    Problem <|-- RateLimited : 429 + Retry-After
    Problem <|-- ServiceUnavailable : 503
    Unprocessable <|-- ProviderNotAllowed
    Unprocessable <|-- ClientError
    ServiceUnavailable <|-- NoProviderAvailable
    Conflict <|-- MessageRetryError
```

`app/core/errors.py::install_error_handlers` turns any `Problem` into an
`application/problem+json` response; FastAPI validation errors become 422 with an
`errors` list of `{field, message, type}` (input values are never echoed).

## 2.6 Service modules (public functions)

The services are function modules. Dependencies between them:

```mermaid
flowchart LR
    msg["messages_service"] --> rl["ratelimit"]
    msg --> rt["routing"]
    msg --> cl["clients"]
    msg --> eng["rendering.engine"]
    rt --> q["quota"]
    al["alerts"] --> msg
    al --> q
    al --> rt
    al --> cl
    cl --> ak["api_keys"]
    tpl["templates_service"] --> eng
```

`admin_auth` uses no other service (only `app/core`).

| Module | Public API |
|---|---|
| `messages_service` | `SendMessageRequest` (pydantic body), `accept_message(session, redis, settings, client, request, idempotency_key) -> (Message, created)`, `get_message`, `list_messages(session, client_id, status, limit)`, `list_events`, `retry_message(session, redis, message_id, actor)`, `enqueue_send(redis, message_id, content)`, `message_to_dict`, `content_from_payload`, `stored_content` |
| `templates_service` | `TemplateContent`, `Preview`, `validate_content(subject, html, text, variables)`, `list_templates`, `find_template`, `get_template`, `list_versions`, `get_version`, `get_published_version(session, client_id, key)`, `create_template(session, actor, client_id, key, …)`, `create_version(session, actor, client_id, key, …)`, `publish_version(session, actor, client_id, key, version)`, `delete_template(session, actor, client_id, key)`, `preview(session, client_id, key, …)` |
| `clients` | `ClientError`, `validate_client`, `validate_routing`, `create_client`, `update_client`, `list_clients`, `get_client`, `get_client_by_name`, `use_default_provider`, `list_keys`, `create_key`, `revoke_key`, `domain_allowed(email, domains)`, `client_to_dict`, `key_to_dict` |
| `api_keys` | `create_api_key(session, actor, client, name, scopes)`, `revoke_api_key(session, actor, key_id)` |
| `routing` | `ProviderState`, `ProviderNotAllowed` (422), `NoProviderAvailable` (503), `provider_states`, `build_chain`, `resolve_chain`, `set_provider_enabled` |
| `quota` | `today()`, `quota_key(provider, day)`, `usage`, `add(redis, provider, recipients)`, `limit`, `under_limit`, `is_under_limit` |
| `ratelimit` | `RateLimitResult`, `client_limit`, `ratelimit_key`, `hit`, `enforce` (raises 429; fails open if Redis is down) |
| `admin_auth` | `role_at_least`, `validate_password`, `hash_password`, `verify_password`, `create_admin_user`, `change_password`, `disable_user`, `reset_totp`, `check_password_step`, `start/load/end_pending_login`, `ip_attempt_allowed`, `verify_totp`, `complete_enrollment`, `create_session`, `load_session`, `revoke_session_by_token`, `revoke_user_sessions`, `logout`, `admin_actor` |
| `alerts` | `Alert`, `quota_alerts`, `failure_alert`, `alert_email_problem`, `send_alert_email`, `raise_alert`, `check_alerts` |

Worker job functions (`app/worker/jobs.py`, `app/worker/maintenance.py`) are plain async
functions registered through each module's `FUNCTIONS` and `CRON_JOBS` lists:
`send_message(ctx, message_id, content)`, `requeue_stuck(ctx)`, `run_retention(ctx)`
(→ `purge_bodies`, `delete_old_messages`, `delete_expired_sessions`), `check_alerts(ctx)`.
