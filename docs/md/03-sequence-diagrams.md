# 3. Sequence diagrams

Runtime behaviour of the main flows, traced from the code. Function names are the real
ones; follow them in the files listed under each diagram.

| # | Flow | Main code |
|---|---|---|
| 3.1 | Client sends a message (API accept) | `app/api/routers/messages.py::send_message`, `app/services/messages_service.py::accept_message` |
| 3.2 | Worker delivers it (fallback, retry, quota) | `app/worker/jobs.py::send_message` |
| 3.3 | Lost job recovery | `app/worker/jobs.py::requeue_stuck` |
| 3.4 | Idempotent repeat and concurrent duplicates | `accept_message`, unique `(client_id, idempotency_key)` |
| 3.5 | Admin sign-in with password + TOTP | `app/admin/pages/auth.py`, `app/services/admin_auth.py` |
| 3.6 | Template edit, preview and publish | `app/api/routers/templates.py`, `app/services/templates_service.py` |
| 3.7 | Admin retries a failed message | `app/admin/pages/messages.py`, `messages_service.retry_message` |
| 3.8 | Quota and failure alerts | `app/worker/maintenance.py::check_alerts`, `app/services/alerts.py` |
| 3.9 | API key rotation | `app/api/routers/admin.py`, `app/services/clients.py` |

## 3.1 Client sends a message (API accept)

```mermaid
sequenceDiagram
    autonumber
    participant C as Client system
    participant API as API app<br/>(middleware, router, auth)
    participant S as messages_service<br/>accept_message
    participant RT as ratelimit +<br/>routing
    participant E as rendering<br/>engine
    participant DB as PostgreSQL
    participant Q as Redis / arq

    C->>API: POST /v1/messages<br/>Bearer qk_…, Idempotency-Key
    API->>API: body > 5 MiB → 413
    API->>DB: api_keys by sha256(key)
    API->>API: no key / revoked → 401<br/>missing scope, client off → 403<br/>invalid body (pydantic) → 422
    API->>S: accept_message(client, body, key)
    S->>DB: message with (client_id, Idempotency-Key)?
    alt seen before
        S-->>API: existing message
        API-->>C: 200 OK, original message, nothing sent
    end
    S->>RT: ratelimit.enforce(client)
    RT->>Q: INCR ratelimit:{client}:{minute}
    RT-->>S: over limit → 429 + Retry-After
    S->>S: from_email on an allowed<br/>sender domain? else 422
    S->>RT: routing.resolve_chain(client, provider)
    RT->>DB: provider_settings
    RT->>Q: quota:{provider}:{today}
    RT-->>S: chain, or 422 not allowed,<br/>or 503 none available
    S->>DB: published template version
    S->>E: render(version, variables)
    E-->>S: real + masked content<br/>(missing required → 422)
    S->>DB: INSERT message (masked, queued)<br/>+ event "queued", COMMIT
    S->>Q: enqueue send_message(id, REAL content)<br/>job id send:{id}
    Note over S,Q: Real content lives only in the job payload.<br/>If enqueue fails, requeue_stuck picks the message up.
    S-->>API: new message
    API-->>C: 202 Accepted, status queued
```

Order of checks matters: idempotency first (a repeat never counts against the rate
limit), then rate limit, sender domain, routing (fail fast before rendering), rendering.

## 3.2 Worker delivers the message (fallback, retry, quota)

```mermaid
sequenceDiagram
    autonumber
    participant Q as Redis / arq
    participant W as worker<br/>jobs.send_message
    participant DB as PostgreSQL
    participant RT as routing
    participant P1 as Provider A<br/>(default)
    participant P2 as Provider B<br/>(fallback)

    Q->>W: send_message(message_id, content)
    W->>DB: load message
    alt status already sent or failed
        W-->>Q: return (no-op)
    end
    W->>DB: attempts += 1, status=sending,<br/>event "attempt n", COMMIT
    W->>RT: resolve_chain(client, requested_provider)
    Note over W,RT: Recomputed now: a provider switched off<br/>or over quota since acceptance is skipped.
    RT-->>W: [A, B]
    W->>P1: send(OutgoingEmail)
    alt A accepts
        P1-->>W: SendResult(provider_message_id)
        W->>DB: status=sent, provider_used=A, sent_at,<br/>event "sent", COMMIT
        W->>Q: INCRBY quota:A:{today} recipients (TTL 48 h)
    else A fails
        P1-->>W: ProviderError(retryable?)
        W->>P2: send(OutgoingEmail)
        alt B accepts
            P2-->>W: SendResult
            W->>DB: status=sent, provider_used=B, COMMIT
            W->>Q: INCRBY quota:B:{today}
        else B fails too
            P2-->>W: ProviderError
            alt any error retryable and attempts < MAX_SEND_ATTEMPTS
                W->>DB: status=queued, last_error,<br/>event "retry_scheduled", COMMIT
                W->>Q: raise Retry(defer = RETRY_BASE_SECONDS × 2^(n-1))
            else all permanent, or attempts exhausted
                W->>DB: status=failed, last_error,<br/>event "failed", COMMIT
            end
        end
    end
```

Defaults: `MAX_SEND_ATTEMPTS=5`, `RETRY_BASE_SECONDS=10` → waits 10 s, 20 s, 40 s, 80 s.
`NoProviderAvailable` at send time is treated as retryable (quota resets, provider back on).
A provider raising an unexpected exception is treated as retryable and logged.

## 3.3 Lost job recovery (`cron:requeue_stuck`, every minute)

```mermaid
sequenceDiagram
    autonumber
    participant Cron as arq cron
    participant J as jobs.requeue_stuck
    participant DB as PostgreSQL
    participant Q as Redis / arq

    Cron->>J: run
    J->>DB: SELECT messages WHERE (queued AND updated_at < now-5 min)<br/>OR (sending AND updated_at < now-10 min) LIMIT 500
    loop each stuck message
        J->>Q: Job("send:{id}").status()
        alt job deferred / queued / in progress
            J->>J: skip (it is not lost)
        else has_sensitive or body purged
            J->>DB: status=failed, last_error="content no longer available", COMMIT
        else
            J->>DB: status=queued, event "re-queued after its job was lost", COMMIT
            J->>Q: enqueue send_message with STORED content (masked == real here)
        end
    end
```

## 3.4 Idempotent repeat and concurrent duplicates

```mermaid
sequenceDiagram
    autonumber
    participant C1 as Request 1
    participant C2 as Request 2 (same Idempotency-Key)
    participant S as accept_message
    participant DB as PostgreSQL

    par concurrent
        C1->>S: send (key K)
        C2->>S: send (key K)
    end
    S->>DB: SELECT by (client, K) → none (both)
    S->>DB: INSERT message (request 1) → OK
    S->>DB: INSERT message (request 2) → IntegrityError (unique client_id, idempotency_key)
    S->>DB: ROLLBACK, SELECT by (client, K)
    S-->>C1: 202 + message
    S-->>C2: 200 + same message (only one job enqueued)
```

## 3.5 Admin sign-in with password and TOTP

```mermaid
sequenceDiagram
    autonumber
    actor U as Operator (browser via SSH tunnel)
    participant A as admin app<br/>pages/auth.py
    participant AA as services.admin_auth
    participant R as Redis
    participant DB as PostgreSQL

    U->>A: GET /login
    A-->>U: form + pre-login CSRF cookie (double submit)
    U->>A: POST /login (username, password, csrf)
    A->>R: ip_attempt_allowed(ip) (10 per 5 min)
    alt too many from this IP
        A-->>U: 429
    end
    A->>AA: check_password_step
    AA->>DB: user, locked? disabled? argon2 verify
    alt failure
        AA->>DB: failed_logins += 1 (lock after LOGIN_MAX_FAILURES), audit
        A-->>U: 401 generic "sign-in failed"
    end
    A->>R: start_pending_login(user) (5 min)
    alt TOTP already enrolled
        A-->>U: 303 → /login/2fa (pending cookie)
        U->>A: POST /login/2fa (code)
    else first sign-in
        A-->>U: 303 → /login/2fa/setup
        A-->>U: QR code (secret Fernet-encrypted with APP_SECRET_KEY)
        U->>A: POST /login/2fa/setup (code)
    end
    A->>AA: verify_totp (reused / older codes refused)
    AA->>DB: create_session (token hash, csrf_token, expires_at)<br/>reset failed_logins, last_login_at, audit "login"
    A->>R: end_pending_login
    A-->>U: 303 → / (or /account/password if must_change_password)<br/>session cookie HttpOnly, SameSite=Strict, Secure in prod
    Note over U,A: Every later POST/PUT/PATCH/DELETE must carry the session's CSRF token<br/>(CSRFMiddleware). Session ends after 30 min idle or 8 h.
```

## 3.6 Template edit, preview and publish (API)

```mermaid
sequenceDiagram
    autonumber
    participant T as Template author<br/>(template key or admin UI)
    participant API as /v1/templates router
    participant TS as templates_service
    participant E as rendering.engine
    participant DB as PostgreSQL

    T->>API: PUT /v1/templates/otp-code {subject, html, text, variables}
    API->>TS: create_version(client_id, key, content)
    TS->>E: validate_template (syntax, undeclared variables, sizes)
    E-->>TS: ok or 422 with errors[]
    TS->>DB: INSERT template_versions (version = latest+1)<br/>templates.latest_version += 1, audit, COMMIT
    API-->>T: template (published_version unchanged)
    T->>API: POST /v1/templates/otp-code/preview {version, variables?}
    API->>TS: preview (given values, else samples)
    TS->>E: render
    API-->>T: masked + real-with-samples rendering
    T->>API: POST /v1/templates/otp-code/versions/4/publish
    API->>TS: publish_version(4)
    TS->>DB: templates.published_version = 4, audit, COMMIT
    API-->>T: template
    Note over T,DB: Only the published version is used for sending.<br/>Publishing an older version is a rollback.
```

In the admin UI the same service functions run; the HTML preview is stored in Redis under
a 10-minute token bound to the user and shown in `<iframe sandbox="" src="/preview/<token>">`.

## 3.7 Admin retries a failed message

```mermaid
sequenceDiagram
    autonumber
    actor U as Editor / admin
    participant A as admin pages/messages.py
    participant S as messages_service.retry_message
    participant DB as PostgreSQL
    participant Q as Redis / arq

    U->>A: POST /messages/{id}/retry (CSRF token)
    A->>A: require_role(editor)
    A->>S: retry_message(id, actor)
    S->>DB: load message
    alt not failed / has_sensitive / body purged
        S-->>A: 409 MessageRetryError (reason)
        A-->>U: explanation ("ask the client system to send again")
    end
    S->>DB: status=queued, attempts=0, last_error=null,<br/>events retried_by_admin + queued, audit "message.retry", COMMIT
    S->>Q: enqueue send_message with stored content
    A-->>U: message detail (queued)
```

## 3.8 Quota and failure alerts (`cron:alerts`, every 5 minutes)

```mermaid
sequenceDiagram
    autonumber
    participant Cron as arq cron
    participant AL as services.alerts.check_alerts
    participant Q as Redis
    participant DB as PostgreSQL
    participant MS as messages_service

    Cron->>AL: run
    AL->>Q: usage per provider today
    AL->>DB: already raised today? (audit_log alert.quota)
    AL->>DB: last 50 finished messages: failed share > 20 % (≥ 10 finished)?
    AL->>DB: already raised this hour? (audit_log alert.failures)
    loop each new alert
        AL->>AL: log WARNING "ALERT …"
        AL->>DB: audit_log (actor system)
        opt ALERT_EMAIL set and "admin" client has a provider
            AL->>MS: accept_message (admin client, raw email, idempotency per period)
        end
    end
```

## 3.9 API key rotation (zero downtime)

```mermaid
sequenceDiagram
    autonumber
    actor Op as Operator
    participant API as /v1/admin (admin key)
    participant DB as PostgreSQL
    participant V as Client system

    Op->>API: POST /v1/admin/clients/{id}/keys {name, scopes}
    API->>DB: INSERT api_keys (sha256 only), audit
    API-->>Op: full key qk_… (shown once)
    Op->>V: deploy new key, restart
    Note over V,DB: Old and new keys both valid meanwhile
    Op->>API: GET /v1/admin/clients/{id}/keys
    API-->>Op: last_used_at per key (new key in use?)
    Op->>API: DELETE /v1/admin/keys/{old id}
    API->>DB: revoked_at = now, is_active = false, audit
    Note over V,API: Old key → 401 from now on
```
