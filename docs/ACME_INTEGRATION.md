# Sending Acme's email through Qasid

For the Acme (Rust) developers. Acme creates and checks its own one-time codes; Qasid only
renders a stored template and delivers the email. The full API is in
[openapi.json](openapi.json) and the contract in [SPEC.md](SPEC.md) section 8.

## Configuration

| Variable | Value |
|---|---|
| `EMAIL_SERVICE_URL` | `http://127.0.0.1:48250` while Acme runs on the Qasid server; `https://email-api.example.com` (or whatever name is chosen) once it moves, see [DEPLOYMENT.md](DEPLOYMENT.md#moving-acme-to-another-server) |
| `EMAIL_SERVICE_API_KEY` | The Acme **send key** (`qk_...`) printed by `create-client`. Scopes: `messages:send`, `messages:read`, `providers:read` |

Treat the key as a secret: load it from Acme's secret store or environment, never log it,
never put it in a URL. Every request sends it as `Authorization: Bearer <key>`.

## Sending

`POST {EMAIL_SERVICE_URL}/v1/messages` with a JSON body:

| Field | Notes |
|---|---|
| `to` | 1 to 50 addresses (required). `cc`, `bcc` optional, up to 50 each |
| `template` | template key: `otp-code`, `welcome` or `security-notice` |
| `variables` | the template's variables (see below) |
| `from_email`, `from_name`, `reply_to` | optional; the client defaults are `no-reply@example.com` / `Acme`. `from_email` must be on `example.com` or a subdomain |
| `metadata` | optional string map (max 20 entries) stored with the message, e.g. your request id |

Headers: `Authorization`, `Content-Type: application/json`, and `Idempotency-Key` (see
below). Bodies larger than 5 MiB are refused with 413.

A new message returns **202** with the message; the email is sent in the background,
usually within seconds. Sending the same `Idempotency-Key` again returns **200** with the
original message and sends nothing. Treat both as success.

### `otp-code`

| Variable | Required | Notes |
|---|---|---|
| `otp_code` | yes | **sensitive**: stored and shown only as `••••••` |
| `expires_in_minutes` | yes | number |
| `customer_name` | no | defaults to "there" |
| `purpose` | no | e.g. "verify your email address"; defaults to "continue" |

```http
POST /v1/messages HTTP/1.1
Authorization: Bearer qk_...
Content-Type: application/json
Idempotency-Key: otp-req-7f3c1a9e-5b2d-4e8f-9a61-0c4d2b7e8f10

{
  "to": ["ali@example.com"],
  "template": "otp-code",
  "variables": {
    "otp_code": "482913",
    "expires_in_minutes": 10,
    "customer_name": "Ali",
    "purpose": "verify your email address"
  },
  "metadata": {"otp_request_id": "7f3c1a9e-5b2d-4e8f-9a61-0c4d2b7e8f10"}
}
```

```json
HTTP/1.1 202 Accepted

{
  "id": "3d528a84-4d4d-4673-81eb-2f8c4c9b07dc",
  "status": "queued",
  "to": ["ali@example.com"],
  "cc": [],
  "bcc": [],
  "from_email": "no-reply@example.com",
  "subject": "Your Acme verification code",
  "template": "otp-code",
  "template_version": 1,
  "requested_provider": null,
  "provider_used": null,
  "provider_message_id": null,
  "attempts": 0,
  "last_error": null,
  "metadata": {"otp_request_id": "7f3c1a9e-5b2d-4e8f-9a61-0c4d2b7e8f10"},
  "created_at": "2026-12-15T10:42:00.123456Z",
  "sent_at": null
}
```

The code never comes back in a response or appears in Qasid's database or logs.

### `welcome`

| Variable | Required | Notes |
|---|---|---|
| `customer_name` | yes | also used in the subject |
| `login_url` | yes | e.g. `https://onboarding.example.com` |
| `support_email` | no | defaults to `support@example.com` |

```json
{
  "to": ["ali@example.com"],
  "template": "welcome",
  "variables": {"customer_name": "Ali", "login_url": "https://onboarding.example.com"}
}
```

Use `Idempotency-Key: welcome-<customer id>` so a customer can never get two welcomes.

### `security-notice`

| Variable | Required | Notes |
|---|---|---|
| `event_description` | yes | e.g. "Your account password was changed." |
| `event_time` | yes | already formatted for the reader, e.g. "15 Dec 2026, 10:42 PKT" |
| `customer_name` | no | |
| `support_email` | no | defaults to `support@example.com` |

```json
{
  "to": ["ali@example.com"],
  "template": "security-notice",
  "variables": {
    "event_description": "Your account password was changed.",
    "event_time": "15 Dec 2026, 10:42 PKT",
    "customer_name": "Ali"
  }
}
```

Use the id of the security event as the `Idempotency-Key`.

## Idempotency: use the OTP request id

Every time Acme issues a code it creates an OTP request with its own id. Send that id as
the `Idempotency-Key` (at most 200 characters), e.g. `otp-req-<uuid>`.

- A retry of the **same** send (timeout, 5xx) reuses the key, so the customer never gets
  the same code twice, even when the first attempt did reach Qasid.
- A **resend** issues a new code, which is a new OTP request with a new id, so it is a new
  key and a new email.

Keys are scoped to the Acme client and kept as long as the message (365 days).

## Timeouts and retries

- Connect timeout 3 s, total request timeout 10 s. Accepting a message only stores and
  queues it; it does not wait for the provider.
- Retry only on: network errors and timeouts, **429**, and **5xx**. Never on other 4xx.
- Always retry with the **same** `Idempotency-Key` and the same body.
- Back off: 1 s, 2 s, 4 s (plus a little random jitter), at most 3 retries. On 429, wait for
  the `Retry-After` header (seconds) if it is longer.
- If it still fails, show the customer a "could not send the code, try again" message and
  log the failure (without the code). Do not loop forever.

Once accepted, Qasid itself retries delivery with backoff and falls back to other
providers, so Acme does not need to watch delivery. `GET /v1/messages/{id}` returns the
current `status` (`queued`, `sending`, `sent`, `failed`) if you want it, for example for a
support screen.

## Errors

Errors are RFC 9457 problem details (`Content-Type: application/problem+json`):

```json
{
  "type": "urn:qasid:problem:missing-variables",
  "title": "Unprocessable request",
  "status": 422,
  "detail": "Required template variables are missing.",
  "instance": "/v1/messages",
  "missing": ["expires_in_minutes"]
}
```

Branch on `status` first and on `type` for detail. Error bodies never contain variable values.

| Status | `type` (after `urn:qasid:problem:`) | Meaning | What Acme should do |
|---|---|---|---|
| 401 | `unauthorized` | key missing, wrong or revoked | configuration error: alert ops, do not retry |
| 403 | `forbidden`, `insufficient-scope` | client disabled, or key lacks the scope | configuration error: alert ops, do not retry |
| 413 | `request-too-large` | body over 5 MiB | bug: do not retry |
| 422 | `validation-error` (with `errors`), `missing-variables` (with `missing`), `render-error`, `template-not-found`, `template-not-published`, `sender-domain-not-allowed`, `provider-not-allowed` | the request cannot be sent as is | bug or template problem: log and alert, do not retry |
| 429 | `rate-limited` | over the client's per-minute limit | retry after `Retry-After` |
| 500 | `about:blank` | unexpected error in Qasid | retry with backoff |
| 503 | `no-provider-available` | every provider is off, over quota or down | retry with backoff; ops get an alert |

## Rust example (reqwest + serde)

`Cargo.toml`:

```toml
[dependencies]
reqwest = { version = "0.12", default-features = false, features = ["json", "rustls-tls"] }
serde = { version = "1", features = ["derive"] }
serde_json = "1"
tokio = { version = "1", features = ["time"] }
rand = "0.8"
```

```rust
use std::time::Duration;

use reqwest::{Client, StatusCode};
use serde::{Deserialize, Serialize};

#[derive(Serialize)]
struct SendRequest<'a> {
    to: Vec<&'a str>,
    template: &'a str,
    variables: serde_json::Value,
}

#[derive(Debug, Deserialize)]
pub struct Message {
    pub id: String,
    pub status: String,
}

#[derive(Debug, Deserialize)]
pub struct Problem {
    #[serde(rename = "type")]
    pub kind: String,
    pub status: u16,
    pub detail: Option<String>,
}

#[derive(Debug)]
pub enum EmailError {
    /// Do not retry: configuration or request error (401, 403, 413, 422).
    Rejected(Problem),
    /// Gave up after retries (network errors, 429, 5xx).
    Unavailable(String),
}

pub struct EmailService {
    http: Client,
    base_url: String,
    api_key: String,
}

impl EmailService {
    pub fn from_env() -> Self {
        let http = Client::builder()
            .connect_timeout(Duration::from_secs(3))
            .timeout(Duration::from_secs(10))
            .build()
            .expect("http client");
        Self {
            http,
            base_url: std::env::var("EMAIL_SERVICE_URL").expect("EMAIL_SERVICE_URL"),
            api_key: std::env::var("EMAIL_SERVICE_API_KEY").expect("EMAIL_SERVICE_API_KEY"),
        }
    }

    /// Send the OTP email. `otp_request_id` is the id of the OTP request in Acme.
    pub async fn send_otp(
        &self,
        to: &str,
        otp_code: &str,
        expires_in_minutes: u32,
        otp_request_id: &str,
    ) -> Result<Message, EmailError> {
        let body = SendRequest {
            to: vec![to],
            template: "otp-code",
            variables: serde_json::json!({
                "otp_code": otp_code,
                "expires_in_minutes": expires_in_minutes,
            }),
        };
        self.send(&body, &format!("otp-req-{otp_request_id}")).await
    }

    async fn send(&self, body: &SendRequest<'_>, idempotency_key: &str) -> Result<Message, EmailError> {
        const MAX_RETRIES: u32 = 3;
        let url = format!("{}/v1/messages", self.base_url.trim_end_matches('/'));
        let mut attempt = 0;
        loop {
            let result = self
                .http
                .post(&url)
                .bearer_auth(&self.api_key)
                .header("Idempotency-Key", idempotency_key) // the same key on every retry
                .json(body)
                .send()
                .await;

            let wait = match result {
                Ok(resp) if resp.status().is_success() => {
                    // 202 (new) or 200 (repeat of the same key): both mean "accepted".
                    return resp.json::<Message>().await.map_err(|e| EmailError::Unavailable(e.to_string()));
                }
                Ok(resp) if resp.status() == StatusCode::TOO_MANY_REQUESTS || resp.status().is_server_error() => {
                    let retry_after = resp
                        .headers()
                        .get("retry-after")
                        .and_then(|v| v.to_str().ok())
                        .and_then(|v| v.parse::<u64>().ok());
                    if attempt >= MAX_RETRIES {
                        return Err(EmailError::Unavailable(format!("HTTP {}", resp.status())));
                    }
                    retry_after.map(Duration::from_secs)
                }
                Ok(resp) => {
                    // 4xx other than 429: retrying will not help.
                    let problem = resp.json::<Problem>().await.map_err(|e| EmailError::Unavailable(e.to_string()))?;
                    return Err(EmailError::Rejected(problem));
                }
                Err(e) => {
                    // Network error or timeout: the request may or may not have arrived;
                    // the idempotency key makes the retry safe.
                    if attempt >= MAX_RETRIES {
                        return Err(EmailError::Unavailable(e.to_string()));
                    }
                    None
                }
            };

            let backoff = Duration::from_secs(1 << attempt) + Duration::from_millis(rand::random::<u64>() % 250);
            tokio::time::sleep(wait.map_or(backoff, |w| w.max(backoff))).await;
            attempt += 1;
        }
    }
}
```

Log `message.id` and the OTP request id; never log the code or the API key.

## Limit OTP resends in Acme

Qasid limits each client per minute (60 messages by default) to protect the providers'
quotas, but it cannot tell one customer from another. Acme should limit resends **per
user** before calling Qasid:

- at most **1 code per 60 seconds** per user (show a countdown on the resend button);
- at most **5 codes per hour** per user; after that, ask the user to try later;
- optionally also per recipient address and per IP, so one person cannot use the form to
  flood someone else's inbox.

Return a clear message to the user when a limit is reached; do not call Qasid.
