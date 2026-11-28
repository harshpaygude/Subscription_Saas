# Security & Production Readiness Guide

This document reviews the security posture of the UniSora microservices architecture and lists the concrete changes required before deploying to a public production environment.

---

## 1. Current Security Strengths

Based on the current implementation across `services/`, `packages/service-kit/`, `frontend/`, and `docker-compose.yml`:

| Control | Current Implementation | Reference |
| --- | --- | --- |
| **Network Isolation** | In `docker-compose.yml`, all 6 domain microservices run on the internal `unisora_internal` bridge network without host port bindings; only `gateway` (`:8000`) and `frontend` (`:3000`) bind host ports. Locally, `scripts/start_backend.py` binds exclusively to `127.0.0.1`. | [`docker-compose.yml`](../docker-compose.yml), [`scripts/start_backend.py`](../scripts/start_backend.py) |
| **Edge Header Stripping** | The API Gateway strips client-supplied `X-User-Id`, `X-Organization-Id`, `X-User-Role`, and `X-Internal-Service-Token` headers before forwarding requests. | [`services/gateway/app/main.py`](../services/gateway/app/main.py) |
| **Internal Route Blocking** | External requests to `/internal/*` are rejected at the gateway with `403 Forbidden`. | [`services/gateway/app/main.py`](../services/gateway/app/main.py) |
| **Signed Internal Context** | After verifying the caller's Bearer JWT at the edge, the gateway signs identity claims (`user_id`, `organization_id`, `role`) with HMAC-SHA256 in `X-Internal-Service-Token`. | [`packages/service-kit/unisora_kit/security.py`](../packages/service-kit/unisora_kit/security.py) |
| **Tenant & DB Isolation** | Each microservice owns an isolated logical database (`identity_db`, `subscription_db`, `asset_db`, `lifecycle_db`, `integration_db`, `governance_db`) and scopes queries by `organization_id` from the verified `RequestContext`. | [`docs/DATABASE_OWNERSHIP.md`](./DATABASE_OWNERSHIP.md) |
| **Password Hashing** | Passwords are stored as `password_hash` rather than plaintext. | [`services/identity-service/app/infrastructure/models.py`](../services/identity-service/app/infrastructure/models.py) |
| **Encrypted Provider Secrets** | Third-party API keys (AWS, OpenAI, Gemini, Anthropic) and Azure OAuth tokens are encrypted at rest using Fernet authenticated encryption. | [`services/integration-service/app/infrastructure/crypto.py`](../services/integration-service/app/infrastructure/crypto.py) |
| **Role-Based Access Control** | Administrative routes enforce `ADMIN_ROLES` (`OWNER`, `ADMIN`, `ASSET_MANAGER`). | [`packages/service-kit/unisora_kit/security.py`](../packages/service-kit/unisora_kit/security.py) |
| **Client Log Redaction** | Frontend error diagnostics redact `authorization`, `cookie`, `token`, `secret`, `api_key`, and `password` values and query strings. | [`frontend/lib/api/httpClient.ts`](../frontend/lib/api/httpClient.ts) |

---

## 2. Required Changes for Production

### Priority 1 — Critical Security Changes

1. **Replace All Default & Placeholder Secrets**
   - **Current state:** Development defaults exist in [`packages/service-kit/unisora_kit/config.py`](../packages/service-kit/unisora_kit/config.py) (`dev-insecure-jwt-secret-change-me`, `dev-internal-service-secret-change-me`), [`backend/.env`](../backend/.env), and [`docker-compose.yml`](../docker-compose.yml) (`POSTGRES_USER=postgres`, `POSTGRES_PASSWORD=postgres`).
   - **Required change:**
     - Generate cryptographically random 32+ byte secrets for `JWT_SECRET_KEY`, `INTERNAL_SERVICE_SECRET`, and `AZURE_TOKEN_ENCRYPTION_KEY` (valid Fernet key).
     - Replace default PostgreSQL credentials and store secrets in a secret manager (AWS Secrets Manager, GCP Secret Manager, Vault, etc.) rather than committed files.
     - Fail startup if `ENVIRONMENT=production` detects default/empty secrets.

2. **Enforce HTTPS / TLS Termination**
   - **Current state:** The gateway and frontend communicate over plain HTTP.
   - **Required change:**
     - Place a TLS-terminating reverse proxy or load balancer (Nginx, Caddy, Cloudflare, AWS ALB) in front of the frontend and gateway.
     - Redirect all HTTP traffic to HTTPS and enable HSTS (`Strict-Transport-Security`).
     - Update `FRONTEND_URL` and `AZURE_REDIRECT_URI` to `https://` URLs.

3. **Move Browser JWTs from `localStorage` to `HttpOnly` Cookies**
   - **Current state:** [`frontend/lib/api/httpClient.ts`](../frontend/lib/api/httpClient.ts) reads `localStorage.getItem("access_token")` and attaches `Authorization: Bearer ...`. Any XSS vulnerability would allow JavaScript to steal the token.
   - **Required change:**
     - Issue `HttpOnly; Secure; SameSite=Lax` cookies from `/auth/login` (and add CSRF protection if using cookie auth on state-changing requests), plus a short-lived access token + revocable refresh token flow.

4. **Decouple Credential Encryption Key from `JWT_SECRET_KEY`**
   - **Current state:** [`services/integration-service/app/infrastructure/crypto.py`](../services/integration-service/app/infrastructure/crypto.py) derives the Fernet key for `encrypt_credentials` / `decrypt_credentials` from `settings.jwt_secret_key`. Rotating `JWT_SECRET_KEY` breaks decryption of all stored provider credentials in `integration_db`.
   - **Required change:**
     - Introduce a dedicated `CREDENTIALS_ENCRYPTION_KEY` (with key-versioning / rotation support) separate from `JWT_SECRET_KEY`, and run a one-time re-encryption migration when rotating keys.

5. **Firewall Database & Microservice Ports**
   - **Current state:** [`docker-compose.yml`](../docker-compose.yml) maps `${POSTGRES_PORT:-5432}:5432` to the host. Services `8001`–`8006` also accept direct Bearer JWTs in [`security.py`](../packages/service-kit/unisora_kit/security.py).
   - **Required change:**
     - Remove the host port mapping for PostgreSQL in production (keep Postgres strictly on the private VPC/subnet or internal Docker network).
     - Ensure ports `8001`–`8006` are never exposed to the public internet, and enable SSL/TLS (`sslmode=require`) for managed PostgreSQL connections.

---

### Priority 2 — Hardening & Auth Improvements

6. **Add Timestamp / TTL to `X-Internal-Service-Token`**
   - **Current state:** `create_internal_service_token` in [`packages/service-kit/unisora_kit/security.py`](../packages/service-kit/unisora_kit/security.py) signs `service_name:user_id:organization_id:role` without an issued-at timestamp or expiration.
   - **Required change:** Include a Unix timestamp (`iat`) in the HMAC payload and reject internal tokens older than e.g. 60 seconds to prevent replay if an internal token is ever leaked in logs or traces.

7. **Replace In-Memory Rate Limiting with Redis & Tighten Auth Limits**
   - **Current state:** [`services/gateway/app/rate_limit.py`](../services/gateway/app/rate_limit.py) stores request timestamps in an in-memory `defaultdict(deque)`, which resets on restart and is not shared across multiple gateway replicas. `POST /auth/register` and `POST /auth/login` share the same generic `600/min` limit.
   - **Required change:**
     - Back the rate limiter with Redis so quotas apply globally across replicas.
     - Apply strict per-IP/per-account rate limits (and optional CAPTCHA/bot protection) on `/auth/login`, `/auth/register`, and `/auth/change-password`.

8. **Enforce Password Policy & Account Lockout**
   - **Current state:** [`services/identity-service/app/application/auth_service.py`](../services/identity-service/app/application/auth_service.py) does not enforce password complexity/length rules or progressive lockout after repeated failed logins.
   - **Required change:** Enforce minimum password strength (e.g. 12+ characters), brute-force throttling/lockout, and audit logging on failed login attempts.

9. **Lock Down CORS Origins & Add Security Headers**
   - **Current state:** [`services/gateway/app/main.py`](../services/gateway/app/main.py) always includes `http://localhost:3000` and `http://127.0.0.1:3000` in `allow_origins` alongside `settings.frontend_url`, with `allow_methods=["*"]` and `allow_headers=["*"]`.
   - **Required change:**
     - Allow `localhost` origins only when `ENVIRONMENT=development`.
     - Restrict `allow_origins` to the exact production `https://` origin and add response security headers (`X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Content-Security-Policy`) at the proxy/Next.js layer.

---

### Priority 3 — Operational & Reliability Changes for Production

10. **Proper Database Schema Migrations (Alembic)**
    - **Current state:** Each service creates tables via `Base.metadata.create_all(bind=engine)` inside `init_db()` on startup (e.g. [`services/identity-service/app/infrastructure/db.py`](../services/identity-service/app/infrastructure/db.py)). `create_all` cannot safely modify existing columns/indexes or coordinate across multiple replicas during rolling deploys.
    - **Required change:** Adopt Alembic migrations per service and run them as an explicit pre-deployment job before rolling out new application containers.

11. **Dedicated Background Outbox Worker & Dead-Letter Monitoring**
    - **Current state:** [`packages/service-kit/unisora_kit/events.py`](../packages/service-kit/unisora_kit/events.py) dispatches outbox events synchronously via `httpx.post` and marks events `DEAD_LETTER` after `max_attempts = 3`.
    - **Required change:** Run an asynchronous background worker (or broker such as RabbitMQ/SQS/Kafka) to flush `PENDING` outbox rows with exponential backoff, and add alerting + a replay mechanism for `DEAD_LETTER` events.

12. **Non-Root Container Users & Resource Limits**
    - **Current state:** Service Dockerfiles (e.g. [`services/gateway/Dockerfile`](../services/gateway/Dockerfile), [`services/identity-service/Dockerfile`](../services/identity-service/Dockerfile)) run processes as `root` inside the container.
    - **Required change:** Add a dedicated non-root `USER` in every Dockerfile, pin image digests, set CPU/memory limits, and run vulnerability scanning (e.g. Trivy) in CI.

13. **Backups, Log Aggregation & Audit Retention**
    - **Required change:**
      - Configure automated encrypted PostgreSQL backups and point-in-time recovery (PITR) for all 6 logical databases.
      - Ship structured JSON logs (already tagged with `X-Request-ID` via `CorrelationIdMiddleware`) to centralized logging (CloudWatch, Datadog, Loki) and add Prometheus/OpenTelemetry metrics.

---

## 3. Quick Pre-Production Checklist

- [ ] Strong random `JWT_SECRET_KEY`, `INTERNAL_SERVICE_SECRET`, `CREDENTIALS_ENCRYPTION_KEY`, `AZURE_TOKEN_ENCRYPTION_KEY`, and DB passwords configured in a secret manager
- [ ] HTTPS/TLS termination configured in front of `gateway` and `frontend`
- [ ] `localhost` origins removed from CORS in production mode
- [ ] Ports `5432` and `8001`–`8006` blocked from public internet access
- [ ] Auth tokens moved to `HttpOnly; Secure` cookies with refresh/revocation support
- [ ] Redis-backed rate limiting enabled on gateway and `/auth/*` endpoints
- [ ] Alembic migrations configured per microservice database
- [ ] Automated encrypted PostgreSQL backups & centralized log monitoring active
