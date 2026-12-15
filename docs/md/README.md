# Qasid technical documentation (Markdown set)

Machine-readable documentation of the Qasid code base, written for AI agents and tools that
read the repository. Every diagram is Mermaid source in a fenced `mermaid` block; the same
content, with the diagrams drawn, is in [../pdf/](../pdf/) for people.

Verified against `develop` at commit `5265eed` (PR #7, release/v1-check), 2026-12-15.
When code and these files disagree, the code wins, then [../SPEC.md](../SPEC.md).

| # | File | Answers |
|---|---|---|
| 1 | [01-architecture.md](01-architecture.md) | What runs where, which component owns what, how data flows |
| 2 | [02-class-diagram.md](02-class-diagram.md) | Data model (ER), ORM classes, provider hierarchy, services, request contexts |
| 3 | [03-sequence-diagrams.md](03-sequence-diagrams.md) | Send, delivery with retry/fallback, requeue, admin login with 2FA, template publish, key rotation |
| 4 | [04-integration.md](04-integration.md) | How a client system calls the API: auth, endpoints, payloads, errors, retries |
| 5 | [05-setup-local-and-production.md](05-setup-local-and-production.md) | Local (Docker dev profile, bare Python) and production deployment, with topology diagrams |
| 6 | [06-testing.md](06-testing.md) | Unit/integration test suite, CI, smoke test, manual checks |
| 7 | [07-integration-prerequisites.md](07-integration-prerequisites.md) | Everything that must be true before a client system can send real email |
| 8 | [08-rust-integration.md](08-rust-integration.md) | Rust sample code: client module, usage, error handling, tests |
| — | [../postman/](../postman/) | Postman collection (every API operation, with tests) and local/production environments; see 04 §4.13 |

Related documents already in the repo (not duplicated here, linked where relevant):

- [../SPEC.md](../SPEC.md): the contract (source of truth for behaviour).
- [../ACME_INTEGRATION.md](../ACME_INTEGRATION.md): Acme-specific integration, Rust client.
- [../DEPLOYMENT.md](../DEPLOYMENT.md): step-by-step production install.
- [../OPERATIONS.md](../OPERATIONS.md): day-to-day operations (keys, providers, DNS, alerts).
- [../RELEASE_CHECKLIST.md](../RELEASE_CHECKLIST.md): v1 conformance against SPEC.
- [../openapi.json](../openapi.json): generated OpenAPI 3 document of the client API.

## Conventions for agents

- Paths are repository-relative. Symbols are written `module.py::Name`.
- "Client" means a tenant system (for example Acme), not an HTTP client library.
- Provider names: `console`, `resend`, `postmark`, `sendgrid`, `smtp_<name>`.
- Never put real API keys, passwords or OTP codes in examples; use `qk_...` placeholders.
