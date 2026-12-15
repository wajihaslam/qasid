# 8. Rust integration sample code

Sample Rust code for a client system (such as Acme) that sends email through Qasid. It
implements the contract in [04-integration.md](04-integration.md): authentication,
idempotency, the retry policy, problem details, and typed helpers for the three Acme
templates (`otp-code`, `welcome`, `security-notice`).

The module (8.4), the example program (8.5) and the tests (8.6) were copied out of this page
and built with Rust 1.100 on 2026-12-15: no warnings, 13 tests passing. The short snippets in
8.5 are fragments (they use your own variables) and are not compiled on their own. The code
has not yet been run against a live Qasid. Copy it into your project and adapt it.

## 8.1 How the client behaves

```mermaid
sequenceDiagram
    autonumber
    participant App as Acme code
    participant QC as QasidClient
    participant API as Qasid API

    App->>QC: send_otp(OtpEmail)
    QC->>QC: build body, key = otp-req-<request id>
    loop up to 1 + 3 attempts
        QC->>API: POST /v1/messages (Bearer key, same Idempotency-Key)
        alt 202 or 200
            API-->>QC: message
            QC-->>App: Ok(Accepted { message, created })
        else 401, 403, 404, 409, 413, 422
            API-->>QC: problem+json
            QC-->>App: Err(Rejected(problem)), no retry
        else 429, 5xx, timeout, network error
            QC->>QC: wait 1 s, 2 s, 4 s + jitter (at least Retry-After)
        end
    end
    QC-->>App: Err(Unavailable { attempts, reason, problem })
```

| Outcome | Returned | What the application should do |
|---|---|---|
| 202 Accepted | `Ok(Accepted { created: true, .. })` | done; log `message.id` |
| 200 OK (same idempotency key seen before) | `Ok(Accepted { created: false, .. })` | done; nothing was sent again |
| 401 / 403 | `Err(Error::Rejected(p))` | key or client problem: alert ops, do not retry |
| 404 / 409 / 413 / 422 | `Err(Error::Rejected(p))` | request or template bug: log `p.code()`, alert, do not retry |
| 429 / 5xx / timeout / network, after retries | `Err(Error::Unavailable { .. })` (`is_temporary()`) | tell the user to try again later |
| bad arguments (empty key, > 50 recipients) | `Err(Error::Config(_))` | bug: nothing was sent |

## 8.2 Dependencies

Add to `Cargo.toml`:

```toml
[dependencies]
reqwest = { version = "0.12", default-features = false, features = ["json", "rustls-tls"] }
serde = { version = "1", features = ["derive"] }
serde_json = "1"
thiserror = "1"
tokio = { version = "1", features = ["macros", "rt-multi-thread", "time"] }
rand = "0.8"
```

For the tests in [8.6](#86-tests), also:

```toml
[dev-dependencies]
tokio = { version = "1", features = ["macros", "rt-multi-thread", "time"] }
wiremock = "0.6"
```

## 8.3 Configuration

| Variable | Value |
|---|---|
| `EMAIL_SERVICE_URL` | `http://127.0.0.1:48250` when Acme runs on the Qasid server; the HTTPS proxy URL otherwise |
| `EMAIL_SERVICE_API_KEY` | the client's **send key** (`qk_...`, scopes `messages:send`, `messages:read`, `providers:read`) |

Load the key from your secret store or environment. Never log it, never put it in a URL.
Defaults in `Config::new`: connect timeout 3 s, request timeout 10 s, 3 retries, backoff
starting at 1 s.

## 8.4 The client module (`src/qasid.rs`)

Save as `src/qasid.rs` and add `mod qasid;` to `main.rs` or `lib.rs`.

````rust
//! Sample Rust client for the Qasid email API (v1).
//!
//! Qasid accepts a message (`202 Accepted`) and delivers it in the background with provider
//! fallback and retries, so a client only has to get the message *accepted*. This client:
//!
//! * authenticates with `Authorization: Bearer qk_...` (the key is never printed: its
//!   `Debug` output is redacted);
//! * sends an `Idempotency-Key` on every send and reuses it on every retry, so a retry can
//!   never send the same email twice;
//! * retries only network errors, timeouts, `429` (honouring `Retry-After`) and `5xx`, with
//!   exponential backoff and jitter; every other `4xx` is returned at once as
//!   [`Error::Rejected`] with the RFC 9457 problem details;
//! * treats `202` (new message) and `200` (repeat of the same key) both as success.
//!
//! ```ignore
//! # async fn run() -> Result<(), crate::qasid::Error> {
//! use crate::qasid::{Config, OtpEmail, QasidClient};
//!
//! let client = QasidClient::new(Config::from_env()?)?;
//! let accepted = client
//!     .send_otp(&OtpEmail {
//!         to: "customer@example.com",
//!         otp_code: "482913",
//!         expires_in_minutes: 10,
//!         customer_name: Some("Ali"),
//!         purpose: Some("verify your email address"),
//!         otp_request_id: "7f3c1a9e-5b2d-4e8f-9a61-0c4d2b7e8f10",
//!     })
//!     .await?;
//! println!("queued as {}", accepted.message.id);
//! # Ok(()) }
//! ```

// A sample: an application rarely uses every helper below.
#![allow(dead_code)]

use std::collections::BTreeMap;
use std::fmt;
use std::time::Duration;

use rand::Rng;
use reqwest::header::{HeaderMap, RETRY_AFTER};
use reqwest::{Method, RequestBuilder, StatusCode};
use serde::de::DeserializeOwned;
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};

/// Longest `Idempotency-Key` Qasid accepts.
pub const MAX_IDEMPOTENCY_KEY_LEN: usize = 200;
/// Most recipients Qasid accepts in each of `to`, `cc` and `bcc`.
pub const MAX_RECIPIENTS: usize = 50;
/// Longest wait honoured from a `Retry-After` header.
const MAX_RETRY_AFTER: Duration = Duration::from_secs(60);

// --- configuration ------------------------------------------------------------------------

/// An API key. `Debug` and `Display` never show it.
#[derive(Clone)]
pub struct ApiKey(String);

impl ApiKey {
    pub fn new(key: impl Into<String>) -> Result<Self, Error> {
        let key = key.into().trim().to_owned();
        if !key.starts_with("qk_") {
            return Err(Error::Config("API key must start with qk_".into()));
        }
        Ok(Self(key))
    }

    fn expose(&self) -> &str {
        &self.0
    }
}

impl fmt::Debug for ApiKey {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let prefix: String = self.0.chars().take(7).collect();
        write!(f, "ApiKey({prefix}…redacted)")
    }
}

/// Client settings. Start from [`Config::new`] or [`Config::from_env`] and adjust fields.
#[derive(Debug, Clone)]
pub struct Config {
    /// e.g. `http://127.0.0.1:48250` or `https://email-api.example.com`
    pub base_url: String,
    pub api_key: ApiKey,
    /// TCP/TLS connect timeout. Default 3 s.
    pub connect_timeout: Duration,
    /// Whole-request timeout. Default 10 s.
    pub timeout: Duration,
    /// Retries after the first attempt (network errors, 429, 5xx). Default 3.
    pub max_retries: u32,
    /// First backoff; doubles per retry (1 s, 2 s, 4 s), plus up to 250 ms of jitter.
    pub backoff_base: Duration,
}

impl Config {
    pub fn new(base_url: impl Into<String>, api_key: ApiKey) -> Self {
        Self {
            base_url: base_url.into().trim_end_matches('/').to_owned(),
            api_key,
            connect_timeout: Duration::from_secs(3),
            timeout: Duration::from_secs(10),
            max_retries: 3,
            backoff_base: Duration::from_secs(1),
        }
    }

    /// Reads `EMAIL_SERVICE_URL` and `EMAIL_SERVICE_API_KEY`.
    pub fn from_env() -> Result<Self, Error> {
        let var = |name: &str| {
            std::env::var(name).map_err(|_| Error::Config(format!("{name} is not set")))
        };
        Ok(Self::new(
            var("EMAIL_SERVICE_URL")?,
            ApiKey::new(var("EMAIL_SERVICE_API_KEY")?)?,
        ))
    }
}

// --- request and response types ----------------------------------------------------------

/// Body of `POST /v1/messages`. Build one with [`SendRequest::template`] or
/// [`SendRequest::content`], then set the optional fields.
#[derive(Debug, Clone, Serialize)]
pub struct SendRequest {
    pub to: Vec<String>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub cc: Vec<String>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub bcc: Vec<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub template: Option<String>,
    #[serde(skip_serializing_if = "Map::is_empty")]
    pub variables: Map<String, Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub subject: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub html: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub text: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub from_email: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub from_name: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub reply_to: Option<String>,
    /// Use only this provider (422 if not allowed for the client, 503 if unavailable).
    #[serde(skip_serializing_if = "Option::is_none")]
    pub provider: Option<String>,
    /// Up to 20 string entries, stored with the message (e.g. your request id).
    #[serde(skip_serializing_if = "BTreeMap::is_empty")]
    pub metadata: BTreeMap<String, String>,
}

impl SendRequest {
    /// A stored template, rendered by Qasid with `variables`.
    pub fn template(to: impl Into<String>, template: impl Into<String>) -> Self {
        Self::empty(to.into(), Some(template.into()))
    }

    /// Your own content: a subject plus `html` and/or `text`.
    pub fn content(
        to: impl Into<String>,
        subject: impl Into<String>,
        html: Option<String>,
        text: Option<String>,
    ) -> Self {
        let mut req = Self::empty(to.into(), None);
        req.subject = Some(subject.into());
        req.html = html;
        req.text = text;
        req
    }

    fn empty(to: String, template: Option<String>) -> Self {
        Self {
            to: vec![to],
            cc: Vec::new(),
            bcc: Vec::new(),
            template,
            variables: Map::new(),
            subject: None,
            html: None,
            text: None,
            from_email: None,
            from_name: None,
            reply_to: None,
            provider: None,
            metadata: BTreeMap::new(),
        }
    }

    /// Sets one template variable (any JSON value: string, number, bool).
    pub fn var(mut self, name: &str, value: impl Into<Value>) -> Self {
        self.variables.insert(name.to_owned(), value.into());
        self
    }

    /// Sets a template variable only when `value` is `Some`.
    pub fn var_opt(self, name: &str, value: Option<impl Into<Value>>) -> Self {
        match value {
            Some(v) => self.var(name, v),
            None => self,
        }
    }

    pub fn meta(mut self, key: impl Into<String>, value: impl Into<String>) -> Self {
        self.metadata.insert(key.into(), value.into());
        self
    }

    fn check(&self) -> Result<(), Error> {
        let too_many = [&self.to, &self.cc, &self.bcc]
            .iter()
            .any(|l| l.len() > MAX_RECIPIENTS);
        if self.to.is_empty() || too_many {
            return Err(Error::Config(format!(
                "to must have 1 to {MAX_RECIPIENTS} addresses"
            )));
        }
        Ok(())
    }
}

/// Message status as reported by Qasid.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum MessageStatus {
    Queued,
    Sending,
    Sent,
    Failed,
    /// A status this client does not know yet (forward compatibility).
    #[serde(other)]
    Unknown,
}

impl MessageStatus {
    /// `sent` or `failed`: Qasid will not change it any more on its own.
    pub fn is_final(self) -> bool {
        matches!(self, Self::Sent | Self::Failed)
    }
}

/// A message as returned by the API. `subject` is masked when it held sensitive values.
#[derive(Debug, Clone, Deserialize)]
pub struct Message {
    pub id: String,
    pub status: MessageStatus,
    pub to: Vec<String>,
    pub cc: Vec<String>,
    pub bcc: Vec<String>,
    pub from_email: String,
    pub subject: String,
    pub template: Option<String>,
    pub template_version: Option<i64>,
    pub requested_provider: Option<String>,
    pub provider_used: Option<String>,
    pub provider_message_id: Option<String>,
    pub attempts: i64,
    pub last_error: Option<String>,
    #[serde(default)]
    pub metadata: BTreeMap<String, String>,
    pub created_at: String,
    pub sent_at: Option<String>,
}

/// A successful send.
#[derive(Debug, Clone)]
pub struct Accepted {
    pub message: Message,
    /// `true` for a new message (202), `false` when the idempotency key matched an earlier
    /// message (200) and nothing was sent again. Both are success.
    pub created: bool,
}

/// One of the client's providers (`GET /v1/providers`).
#[derive(Debug, Clone, Deserialize)]
pub struct Provider {
    pub name: String,
    pub available: bool,
    pub is_default: bool,
    pub fallback_position: Option<i64>,
}

#[derive(Deserialize)]
struct Items<T> {
    items: Vec<T>,
}

/// RFC 9457 problem details (`application/problem+json`).
#[derive(Debug, Clone, Deserialize)]
pub struct Problem {
    /// e.g. `urn:qasid:problem:missing-variables`, or `about:blank`
    #[serde(rename = "type", default = "about_blank")]
    pub kind: String,
    #[serde(default)]
    pub title: Option<String>,
    pub status: u16,
    #[serde(default)]
    pub detail: Option<String>,
    /// Extra members such as `errors` (validation), `missing` (variables),
    /// `allowed_sender_domains`, `allowed_providers`.
    #[serde(flatten)]
    pub extra: Map<String, Value>,
}

fn about_blank() -> String {
    "about:blank".into()
}

impl Problem {
    /// The part after `urn:qasid:problem:`, e.g. `missing-variables`.
    pub fn code(&self) -> &str {
        self.kind
            .strip_prefix("urn:qasid:problem:")
            .unwrap_or(&self.kind)
    }

    /// For `missing-variables`: the names of the missing variables.
    pub fn missing_variables(&self) -> Vec<String> {
        self.extra
            .get("missing")
            .and_then(Value::as_array)
            .map(|a| {
                a.iter()
                    .filter_map(|v| v.as_str().map(str::to_owned))
                    .collect()
            })
            .unwrap_or_default()
    }

    fn fallback(status: StatusCode) -> Self {
        Self {
            kind: about_blank(),
            title: status.canonical_reason().map(str::to_owned),
            status: status.as_u16(),
            detail: None,
            extra: Map::new(),
        }
    }
}

impl fmt::Display for Problem {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{} {}", self.status, self.code())?;
        if let Some(detail) = &self.detail {
            write!(f, ": {detail}")?;
        }
        Ok(())
    }
}

// --- errors -------------------------------------------------------------------------------

#[derive(Debug, thiserror::Error)]
pub enum Error {
    /// Bad configuration or arguments; nothing was sent.
    #[error("configuration: {0}")]
    Config(String),
    /// Qasid refused the request (401, 403, 404, 409, 413, 422). Retrying will not help:
    /// log it and alert. 401/403 mean a key or client problem; 422 a request or template bug.
    #[error("rejected by Qasid: {0}")]
    Rejected(Box<Problem>),
    /// Gave up after retries: network errors, timeouts, 429 or 5xx. Safe to try again later
    /// with the same idempotency key.
    #[error("Qasid unavailable after {attempts} attempt(s): {reason}")]
    Unavailable {
        attempts: u32,
        reason: String,
        problem: Option<Box<Problem>>,
    },
    /// The response could not be read (unexpected body).
    #[error("unexpected response: {0}")]
    Decode(String),
}

impl Error {
    /// True when a later call (with the same idempotency key) may succeed.
    pub fn is_temporary(&self) -> bool {
        matches!(self, Self::Unavailable { .. })
    }
}

// --- the client ---------------------------------------------------------------------------

/// Qasid API client. Cheap to clone; create one and share it.
#[derive(Debug, Clone)]
pub struct QasidClient {
    http: reqwest::Client,
    config: Config,
}

impl QasidClient {
    pub fn new(config: Config) -> Result<Self, Error> {
        let http = reqwest::Client::builder()
            .connect_timeout(config.connect_timeout)
            .timeout(config.timeout)
            .user_agent(concat!("qasid-client-rust/", env!("CARGO_PKG_VERSION")))
            .build()
            .map_err(|e| Error::Config(e.to_string()))?;
        Ok(Self { http, config })
    }

    /// `POST /v1/messages`. `idempotency_key` should come from the business event (OTP
    /// request id, user id, security event id) and must be the same on every retry.
    pub async fn send(
        &self,
        request: &SendRequest,
        idempotency_key: &str,
    ) -> Result<Accepted, Error> {
        let key = idempotency_key.trim();
        if key.is_empty() || key.len() > MAX_IDEMPOTENCY_KEY_LEN {
            return Err(Error::Config(format!(
                "idempotency key must be 1 to {MAX_IDEMPOTENCY_KEY_LEN} characters"
            )));
        }
        request.check()?;
        let (status, message) = self
            .call::<Message>(Method::POST, "/v1/messages", |rb| {
                rb.header("Idempotency-Key", key).json(request)
            })
            .await?;
        Ok(Accepted {
            message,
            created: status == StatusCode::ACCEPTED,
        })
    }

    /// `GET /v1/messages/{id}` (scope `messages:read`).
    pub async fn get_message(&self, id: &str) -> Result<Message, Error> {
        let path = format!("/v1/messages/{id}");
        Ok(self.call::<Message>(Method::GET, &path, |rb| rb).await?.1)
    }

    /// `GET /v1/messages?status=&limit=`, newest first (scope `messages:read`).
    pub async fn list_messages(
        &self,
        status: Option<&str>,
        limit: u32,
    ) -> Result<Vec<Message>, Error> {
        let mut query = vec![("limit", limit.clamp(1, 200).to_string())];
        if let Some(s) = status {
            query.push(("status", s.to_owned()));
        }
        let list = self
            .call::<Items<Message>>(Method::GET, "/v1/messages", |rb| rb.query(&query))
            .await?;
        Ok(list.1.items)
    }

    /// `GET /v1/providers` (scope `providers:read`).
    pub async fn providers(&self) -> Result<Vec<Provider>, Error> {
        Ok(self
            .call::<Items<Provider>>(Method::GET, "/v1/providers", |rb| rb)
            .await?
            .1
            .items)
    }

    /// `GET /health` (no auth). Ok when the API and its database are up.
    pub async fn health(&self) -> Result<(), Error> {
        self.call::<Value>(Method::GET, "/health", |rb| rb)
            .await
            .map(|_| ())
    }

    /// Polls a message until it is `sent` or `failed`, or `max_wait` passes. Not needed for
    /// sending (Qasid delivers on its own); useful for tests and support screens.
    pub async fn wait_until_final(&self, id: &str, max_wait: Duration) -> Result<Message, Error> {
        let deadline = tokio::time::Instant::now() + max_wait;
        loop {
            let message = self.get_message(id).await?;
            if message.status.is_final() || tokio::time::Instant::now() >= deadline {
                return Ok(message);
            }
            tokio::time::sleep(Duration::from_millis(500)).await;
        }
    }

    /// Sends one request with the retry policy. `build` adds headers and body.
    async fn call<T: DeserializeOwned>(
        &self,
        method: Method,
        path: &str,
        build: impl Fn(RequestBuilder) -> RequestBuilder,
    ) -> Result<(StatusCode, T), Error> {
        let url = format!("{}{}", self.config.base_url, path);
        let mut attempt: u32 = 0;
        loop {
            attempt += 1;
            let request = build(
                self.http
                    .request(method.clone(), &url)
                    .bearer_auth(self.config.api_key.expose()),
            );
            // Outcome of this attempt: done, or retry after an optional server-given wait.
            let (reason, problem, retry_after) = match request.send().await {
                Ok(resp) if resp.status().is_success() => {
                    let status = resp.status();
                    let body = resp
                        .json::<T>()
                        .await
                        .map_err(|e| Error::Decode(e.to_string()))?;
                    return Ok((status, body));
                }
                Ok(resp) => {
                    let status = resp.status();
                    let retry_after = retry_after(resp.headers());
                    let problem = resp
                        .json::<Problem>()
                        .await
                        .unwrap_or_else(|_| Problem::fallback(status));
                    if !(status == StatusCode::TOO_MANY_REQUESTS || status.is_server_error()) {
                        return Err(Error::Rejected(Box::new(problem)));
                    }
                    (problem.to_string(), Some(Box::new(problem)), retry_after)
                }
                // Timeout or network error: the request may or may not have arrived; the
                // idempotency key makes the retry safe.
                Err(e) => (without_url(e), None, None),
            };
            if attempt > self.config.max_retries {
                return Err(Error::Unavailable {
                    attempts: attempt,
                    reason,
                    problem,
                });
            }
            let backoff = self.config.backoff_base * 2u32.pow(attempt - 1)
                + Duration::from_millis(rand::thread_rng().gen_range(0..250));
            tokio::time::sleep(retry_after.map_or(backoff, |w| w.max(backoff))).await;
        }
    }
}

fn retry_after(headers: &HeaderMap) -> Option<Duration> {
    let secs = headers
        .get(RETRY_AFTER)?
        .to_str()
        .ok()?
        .trim()
        .parse::<u64>()
        .ok()?;
    Some(Duration::from_secs(secs).min(MAX_RETRY_AFTER))
}

/// reqwest errors include the URL; keep the message short and free of query strings.
fn without_url(e: reqwest::Error) -> String {
    let kind = if e.is_timeout() {
        "timeout"
    } else if e.is_connect() {
        "connection failed"
    } else {
        "request failed"
    };
    format!("{kind}: {}", e.without_url())
}

// --- typed helpers for the Acme templates (seeds/acme/*.json) ---------------------------

/// `otp-code` template. `otp_code` is a sensitive variable: Qasid stores and shows it only
/// as `••••••`. Never log it on your side either.
#[derive(Debug, Clone, Copy)]
pub struct OtpEmail<'a> {
    pub to: &'a str,
    pub otp_code: &'a str,
    pub expires_in_minutes: u32,
    pub customer_name: Option<&'a str>,
    pub purpose: Option<&'a str>,
    /// Acme's id for this OTP request; becomes the idempotency key `otp-req-<id>`.
    pub otp_request_id: &'a str,
}

/// `welcome` template.
#[derive(Debug, Clone, Copy)]
pub struct WelcomeEmail<'a> {
    pub to: &'a str,
    pub customer_name: &'a str,
    pub login_url: &'a str,
    pub support_email: Option<&'a str>,
    /// Becomes the idempotency key `welcome-<id>`: one welcome per customer, ever.
    pub customer_id: &'a str,
}

/// `security-notice` template.
#[derive(Debug, Clone, Copy)]
pub struct SecurityNoticeEmail<'a> {
    pub to: &'a str,
    pub event_description: &'a str,
    /// Already formatted for the reader, e.g. "15 Dec 2026, 10:42 PKT".
    pub event_time: &'a str,
    pub customer_name: Option<&'a str>,
    pub support_email: Option<&'a str>,
    /// Becomes the idempotency key `security-<id>`.
    pub security_event_id: &'a str,
}

impl QasidClient {
    pub async fn send_otp(&self, email: &OtpEmail<'_>) -> Result<Accepted, Error> {
        let request = SendRequest::template(email.to, "otp-code")
            .var("otp_code", email.otp_code)
            .var("expires_in_minutes", email.expires_in_minutes)
            .var_opt("customer_name", email.customer_name)
            .var_opt("purpose", email.purpose)
            .meta("otp_request_id", email.otp_request_id);
        self.send(&request, &format!("otp-req-{}", email.otp_request_id))
            .await
    }

    pub async fn send_welcome(&self, email: &WelcomeEmail<'_>) -> Result<Accepted, Error> {
        let request = SendRequest::template(email.to, "welcome")
            .var("customer_name", email.customer_name)
            .var("login_url", email.login_url)
            .var_opt("support_email", email.support_email)
            .meta("customer_id", email.customer_id);
        self.send(&request, &format!("welcome-{}", email.customer_id))
            .await
    }

    pub async fn send_security_notice(
        &self,
        email: &SecurityNoticeEmail<'_>,
    ) -> Result<Accepted, Error> {
        let request = SendRequest::template(email.to, "security-notice")
            .var("event_description", email.event_description)
            .var("event_time", email.event_time)
            .var_opt("customer_name", email.customer_name)
            .var_opt("support_email", email.support_email)
            .meta("security_event_id", email.security_event_id);
        self.send(&request, &format!("security-{}", email.security_event_id))
            .await
    }
}
````

## 8.5 Using it

### Sending an OTP with full error handling

A complete program (`src/main.rs` with `mod qasid;`): health check, list providers, send an
OTP, wait for delivery, then show that repeating the send is a no-op.

```rust
//! Send an OTP email through Qasid and wait until it is delivered.
//!
//!   EMAIL_SERVICE_URL=http://127.0.0.1:48250 \
//!   EMAIL_SERVICE_API_KEY=qk_... \
//!   cargo run -- customer@example.com
//!
//! Against the dev stack the email shows up in Mailpit: http://127.0.0.1:48251

mod qasid;

use std::time::Duration;

use crate::qasid::{Config, Error, OtpEmail, QasidClient};

#[tokio::main]
async fn main() {
    let to = std::env::args()
        .nth(1)
        .unwrap_or_else(|| "customer@example.com".into());
    if let Err(e) = run(&to).await {
        eprintln!("error: {e}");
        std::process::exit(1);
    }
}

async fn run(to: &str) -> Result<(), Error> {
    let client = QasidClient::new(Config::from_env()?)?;
    client.health().await?;

    for p in client.providers().await? {
        println!(
            "provider {:<14} available={:<5} default={:<5} fallback={:?}",
            p.name, p.available, p.is_default, p.fallback_position
        );
    }

    // In Acme these come from the OTP request it just created.
    let otp_request_id = format!("demo-{}", std::process::id());
    let code = format!("{:06}", rand_code());

    let result = client
        .send_otp(&OtpEmail {
            to,
            otp_code: &code,
            expires_in_minutes: 10,
            customer_name: Some("Ali"),
            purpose: Some("verify your email address"),
            otp_request_id: &otp_request_id,
        })
        .await;

    let accepted = match result {
        Ok(a) => a,
        Err(Error::Rejected(problem)) => {
            // Do not retry: configuration or request bug. Log the type, never the code.
            eprintln!("rejected: {problem}");
            if !problem.missing_variables().is_empty() {
                eprintln!("missing variables: {:?}", problem.missing_variables());
            }
            return Err(Error::Rejected(problem));
        }
        Err(e) if e.is_temporary() => {
            // Tell the user "could not send the code, try again" and log it.
            eprintln!("temporarily unavailable: {e}");
            return Err(e);
        }
        Err(e) => return Err(e),
    };

    println!(
        "{} message {} (subject: {:?})",
        if accepted.created {
            "queued"
        } else {
            "already queued earlier:"
        },
        accepted.message.id,
        accepted.message.subject,
    );

    // Not needed in production: Qasid retries and falls back on its own.
    let message = client
        .wait_until_final(&accepted.message.id, Duration::from_secs(30))
        .await?;
    println!(
        "status={:?} provider={:?} attempts={} last_error={:?}",
        message.status, message.provider_used, message.attempts, message.last_error
    );

    // Sending again with the same OTP request id is a no-op that returns the same message.
    let again = client
        .send_otp(&OtpEmail {
            to,
            otp_code: &code,
            expires_in_minutes: 10,
            customer_name: Some("Ali"),
            purpose: Some("verify your email address"),
            otp_request_id: &otp_request_id,
        })
        .await?;
    println!(
        "repeat: created={} same id={}",
        again.created,
        again.message.id == message.id
    );
    Ok(())
}

/// Demo only. Acme generates real codes with a CSPRNG and stores their hash.
fn rand_code() -> u32 {
    use rand::Rng;
    rand::thread_rng().gen_range(0..1_000_000)
}
```

Run it against the dev stack; the email appears in Mailpit (http://127.0.0.1:48251):

```sh
EMAIL_SERVICE_URL=http://127.0.0.1:48250 EMAIL_SERVICE_API_KEY=qk_... \
  cargo run -- you@example.com
```

### Welcome and security notice

```rust
use crate::qasid::{SecurityNoticeEmail, WelcomeEmail};

// One welcome per customer, ever: the key is welcome-<customer id>.
client
    .send_welcome(&WelcomeEmail {
        to: &customer.email,
        customer_name: &customer.name,
        login_url: "https://onboarding.example.com",
        support_email: None, // template default: support@example.com
        customer_id: &customer.id,
    })
    .await?;

// The key is security-<event id>.
client
    .send_security_notice(&SecurityNoticeEmail {
        to: &customer.email,
        event_description: "Your account password was changed.",
        event_time: "15 Dec 2026, 10:42 PKT",
        customer_name: Some(&customer.name),
        support_email: None,
        security_event_id: &event.id,
    })
    .await?;
```

### Any template, or your own content

```rust
use crate::qasid::SendRequest;

let request = SendRequest::template("ali@example.com", "welcome")
    .var("customer_name", "Ali")
    .var("login_url", "https://onboarding.example.com")
    .meta("customer_id", "c-42");
client.send(&request, "welcome-c-42").await?;

let raw = SendRequest::content("ops@example.com", "Daily report", None, Some("All good.".into()));
client.send(&raw, "report-2026-12-15").await?;
```

### Checking status (optional)

Qasid delivers, retries and falls back on its own; Acme does not need to poll. For a
support screen:

```rust
use crate::qasid::MessageStatus;

let message = client.get_message(&message_id).await?;
match message.status {
    MessageStatus::Sent => { /* message.provider_used, message.sent_at */ }
    MessageStatus::Failed => { /* message.last_error */ }
    _ => { /* queued or sending */ }
}
```

### Sharing the client

`QasidClient` is cheap to clone (it wraps one connection pool). Build it once at startup,
for example in your application state, and clone it into handlers. Do not build one per
request.

## 8.6 Tests

Tests against a mock HTTP server ([wiremock](https://crates.io/crates/wiremock)), so they need
neither Qasid nor network. Save as `tests/qasid_client.rs` (if the client lives in a library
crate) and adjust the `use` line to your crate name. `cargo test` runs them in about 3 s.

What they check: the exact request (auth header, idempotency key, body); optional variables
left out; 200 is a repeat; 401 and 422 are not retried; 503 and 429 are retried with the same
key; giving up after 4 attempts; timeouts are retried; status and provider lists decode; an
unknown status does not break decoding; invalid arguments are refused before sending; the
key never appears in `Debug` output.

```rust
use std::time::Duration;

use qasid_client::{ApiKey, Config, Error, MessageStatus, OtpEmail, QasidClient, SendRequest};
use serde_json::{json, Value};
use wiremock::matchers::{body_partial_json, header, method, path};
use wiremock::{Mock, MockServer, Request, ResponseTemplate};

const KEY: &str = "qk_test_0123456789abcdefghijklmnopqrstuvwxyz";

fn client(server: &MockServer) -> QasidClient {
    let mut config = Config::new(server.uri(), ApiKey::new(KEY).unwrap());
    config.backoff_base = Duration::from_millis(10); // keep tests fast
    config.timeout = Duration::from_millis(500);
    QasidClient::new(config).unwrap()
}

fn message(status: &str) -> Value {
    json!({
        "id": "3d528a84-4d4d-4673-81eb-2f8c4c9b07dc", "status": status,
        "to": ["ali@example.com"], "cc": [], "bcc": [],
        "from_email": "no-reply@example.com", "subject": "Your Acme verification code",
        "template": "otp-code", "template_version": 1, "requested_provider": null,
        "provider_used": null, "provider_message_id": null, "attempts": 0, "last_error": null,
        "metadata": {"otp_request_id": "r1"}, "created_at": "2026-12-15T10:42:00Z", "sent_at": null
    })
}

fn problem(status: u16, code: &str, extra: Value) -> ResponseTemplate {
    let mut body = json!({"type": format!("urn:qasid:problem:{code}"), "title": "x", "status": status, "detail": "d"});
    body.as_object_mut()
        .unwrap()
        .extend(extra.as_object().unwrap().clone());
    ResponseTemplate::new(status).set_body_raw(body.to_string(), "application/problem+json")
}

fn otp() -> OtpEmail<'static> {
    OtpEmail {
        to: "ali@example.com",
        otp_code: "482913",
        expires_in_minutes: 10,
        customer_name: None,
        purpose: None,
        otp_request_id: "r1",
    }
}

#[tokio::test]
async fn send_otp_posts_template_with_auth_and_idempotency_key() {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .and(path("/v1/messages"))
        .and(header("authorization", format!("Bearer {KEY}").as_str()))
        .and(header("idempotency-key", "otp-req-r1"))
        .and(body_partial_json(json!({
            "to": ["ali@example.com"], "template": "otp-code",
            "variables": {"otp_code": "482913", "expires_in_minutes": 10},
            "metadata": {"otp_request_id": "r1"}
        })))
        .respond_with(ResponseTemplate::new(202).set_body_json(message("queued")))
        .expect(1)
        .mount(&server)
        .await;

    let accepted = client(&server).send_otp(&otp()).await.unwrap();
    assert!(accepted.created);
    assert_eq!(accepted.message.status, MessageStatus::Queued);
}

#[tokio::test]
async fn optional_variables_are_left_out_when_none() {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(202).set_body_json(message("queued")))
        .mount(&server)
        .await;
    client(&server).send_otp(&otp()).await.unwrap();
    let body: Value = server.received_requests().await.unwrap()[0]
        .body_json()
        .unwrap();
    let vars = body["variables"].as_object().unwrap();
    assert!(!vars.contains_key("customer_name") && !vars.contains_key("purpose"));
    assert!(body.get("cc").is_none() && body.get("subject").is_none());
}

#[tokio::test]
async fn status_200_is_an_idempotent_repeat() {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(200).set_body_json(message("sent")))
        .mount(&server)
        .await;
    let accepted = client(&server).send_otp(&otp()).await.unwrap();
    assert!(!accepted.created);
    assert_eq!(accepted.message.status, MessageStatus::Sent);
}

#[tokio::test]
async fn unprocessable_is_rejected_without_retry() {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .respond_with(problem(
            422,
            "missing-variables",
            json!({"missing": ["expires_in_minutes"]}),
        ))
        .expect(1)
        .mount(&server)
        .await;
    match client(&server).send_otp(&otp()).await {
        Err(Error::Rejected(p)) => {
            assert_eq!(p.status, 422);
            assert_eq!(p.code(), "missing-variables");
            assert_eq!(
                p.missing_variables(),
                vec!["expires_in_minutes".to_string()]
            );
        }
        other => panic!("expected Rejected, got {other:?}"),
    }
}

#[tokio::test]
async fn unauthorized_is_rejected_without_retry() {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .respond_with(problem(401, "unauthorized", json!({})))
        .expect(1)
        .mount(&server)
        .await;
    let err = client(&server).send_otp(&otp()).await.unwrap_err();
    assert!(matches!(err, Error::Rejected(ref p) if p.code() == "unauthorized"));
    assert!(!err.is_temporary());
}

/// Fails `failures` times with `status`, then accepts. Records every Idempotency-Key.
struct Flaky {
    status: u16,
    failures: usize,
    calls: std::sync::Mutex<Vec<String>>,
}

impl wiremock::Respond for Flaky {
    fn respond(&self, request: &Request) -> ResponseTemplate {
        let mut calls = self.calls.lock().unwrap();
        calls.push(
            request
                .headers
                .get("idempotency-key")
                .unwrap()
                .to_str()
                .unwrap()
                .to_owned(),
        );
        if calls.len() <= self.failures {
            problem(self.status, "no-provider-available", json!({}))
                .insert_header("Retry-After", "0")
        } else {
            ResponseTemplate::new(202).set_body_json(message("queued"))
        }
    }
}

#[tokio::test]
async fn server_errors_are_retried_with_the_same_key() {
    let server = MockServer::start().await;
    let flaky = std::sync::Arc::new(Flaky {
        status: 503,
        failures: 2,
        calls: Default::default(),
    });
    Mock::given(method("POST"))
        .respond_with(ArcResponder(flaky.clone()))
        .mount(&server)
        .await;

    let accepted = client(&server).send_otp(&otp()).await.unwrap();
    assert!(accepted.created);
    let calls = flaky.calls.lock().unwrap();
    assert_eq!(calls.len(), 3);
    assert!(calls.iter().all(|k| k == "otp-req-r1"));
}

#[tokio::test]
async fn rate_limit_is_retried() {
    let server = MockServer::start().await;
    let flaky = std::sync::Arc::new(Flaky {
        status: 429,
        failures: 1,
        calls: Default::default(),
    });
    Mock::given(method("POST"))
        .respond_with(ArcResponder(flaky.clone()))
        .mount(&server)
        .await;
    client(&server).send_otp(&otp()).await.unwrap();
    assert_eq!(flaky.calls.lock().unwrap().len(), 2);
}

#[tokio::test]
async fn gives_up_after_max_retries() {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .respond_with(problem(503, "no-provider-available", json!({})))
        .expect(4) // first attempt + 3 retries
        .mount(&server)
        .await;
    let err = client(&server).send_otp(&otp()).await.unwrap_err();
    match &err {
        Error::Unavailable {
            attempts, problem, ..
        } => {
            assert_eq!(*attempts, 4);
            assert_eq!(problem.as_ref().unwrap().code(), "no-provider-available");
        }
        other => panic!("expected Unavailable, got {other:?}"),
    }
    assert!(err.is_temporary());
}

#[tokio::test]
async fn timeouts_are_retried() {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .respond_with(ResponseTemplate::new(202).set_delay(Duration::from_secs(2)))
        .expect(4)
        .mount(&server)
        .await;
    let err = client(&server).send_otp(&otp()).await.unwrap_err();
    assert!(
        matches!(err, Error::Unavailable { attempts: 4, ref reason, .. } if reason.starts_with("timeout"))
    );
}

#[tokio::test]
async fn reads_status_and_providers() {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path("/v1/messages/abc"))
        .respond_with(ResponseTemplate::new(200).set_body_json(message("sent")))
        .mount(&server)
        .await;
    Mock::given(method("GET"))
        .and(path("/v1/providers"))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({"items": [
            {"name": "resend", "available": true, "is_default": true, "fallback_position": null},
            {"name": "smtp_brevo", "available": false, "is_default": false, "fallback_position": 1}
        ]})))
        .mount(&server)
        .await;
    let c = client(&server);
    assert_eq!(
        c.get_message("abc").await.unwrap().status,
        MessageStatus::Sent
    );
    let providers = c.providers().await.unwrap();
    assert_eq!(providers.len(), 2);
    assert_eq!(providers[1].fallback_position, Some(1));
}

#[tokio::test]
async fn unknown_status_does_not_break_decoding() {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .respond_with(ResponseTemplate::new(200).set_body_json(message("bounced")))
        .mount(&server)
        .await;
    assert_eq!(
        client(&server).get_message("x").await.unwrap().status,
        MessageStatus::Unknown
    );
}

#[tokio::test]
async fn invalid_arguments_fail_before_sending() {
    let server = MockServer::start().await;
    let c = client(&server);
    let req = SendRequest::content("a@example.com", "Hi", None, Some("Hello".into()));
    assert!(matches!(c.send(&req, "").await, Err(Error::Config(_))));
    assert!(matches!(
        c.send(&req, &"k".repeat(201)).await,
        Err(Error::Config(_))
    ));
    let mut many = req.clone();
    many.to = (0..51).map(|i| format!("u{i}@example.com")).collect();
    assert!(matches!(c.send(&many, "k").await, Err(Error::Config(_))));
    assert!(server.received_requests().await.unwrap().is_empty());
}

#[test]
fn api_key_is_never_printed() {
    let key = ApiKey::new(KEY).unwrap();
    let shown = format!("{key:?}");
    assert!(!shown.contains("0123456789"), "{shown}");
    assert!(ApiKey::new("not-a-key").is_err());
    let config = Config::new("http://x/", key);
    assert!(!format!("{config:?}").contains("0123456789"));
    assert_eq!(config.base_url, "http://x");
}

/// wiremock needs an owned responder; share the Flaky state through an Arc.
struct ArcResponder(std::sync::Arc<Flaky>);

impl wiremock::Respond for ArcResponder {
    fn respond(&self, request: &Request) -> ResponseTemplate {
        self.0.respond(request)
    }
}
```

Without a local Rust toolchain:

```sh
docker run --rm -v "$PWD:/src" -w /src rust:1 cargo test
```

## 8.7 Checklist for the Acme team

- [ ] `EMAIL_SERVICE_URL` and `EMAIL_SERVICE_API_KEY` come from the secret store
- [ ] one `QasidClient` built at startup and shared
- [ ] OTP sends use the OTP request id; a resend creates a new OTP request (new key)
- [ ] `Rejected` errors alert ops; `Unavailable` errors show "try again" to the user
- [ ] per-user resend limits are enforced before calling Qasid (see
      [../ACME_INTEGRATION.md](../ACME_INTEGRATION.md#limit-otp-resends-in-acme))
- [ ] the OTP code and the API key never appear in logs
- [ ] tested end to end against the dev stack with Mailpit
