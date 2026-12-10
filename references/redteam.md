# Gearbox `/redteam` (`/gearbox:redteam`) Operational Reference

`/redteam` runs a strictly defensive, local-first 2-stage NanoGPT pipeline backed by `scripts/nanogpt_redteam.py` (Python 3.12+ stdlib-only).

## 2-Stage Model Architecture

| Stage | Role | Default Model | Settings | Artifact |
| --- | --- | --- | --- | --- |
| Stage 1 | `redteam-planner` | `deepseek/deepseek-v4.1-flash-1017-uncensored:thinking` | Deep reasoning over immutable redacted repo manifest + prompt | `redteam-plan.md` |
| Stage 2 | `redteam-implementer` | `deepseek/deepseek-v4.1-flash-1017-uncensored` | No `:thinking`, `temperature: 0.2`, consumes immutable prefix + pinned Stage 1 plan | `redteam-result.md` |

Both stages share the exact byte-for-byte pinned prefix `[messages[0], messages[1]]` via `ContextWindowManager` to maximize KV prefix cache hits while pruning older non-pinned middle turns every 8 turns or above `--max-context-tokens` (`140000`).

## Environment Variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `NANOGPT_API_KEY` | *(required for live calls)* | Bearer token for NanoGPT API (never logged; redacted in errors). |
| `NANOGPT_BASE_URL` | `https://api.nano-gpt.com/api/subscription/v1` | NanoGPT OpenAI-compatible base URL (override with `--base-url`; requires HTTPS on `nano-gpt.com` / `*.nano-gpt.com` and rejects userinfo unless `--allow-custom-base-url` is explicitly passed for custom HTTPS endpoints or loopback local tests). |
| `REDTEAM_MAX_COST_USD` | `10.0` | Hard finite estimated USD spend circuit-breaker (override with `--max-cost-usd`; `nan`/`inf`/negative rejected with exit `2`). |
| `REDTEAM_MAX_STEPS` | `120` | Hard LLM call step circuit-breaker (override with `--max-steps`). |

## Safety & Confinement Guardrails

### 1. Zero Data Retention (ZDR) Fail-Closed
- Enabled by default (`--no-zdr` is opt-in only and not recommended).
- **Important server-side prerequisite**: real NanoGPT enforces ZDR server-side via the API key policy. Configure `zdr_policy = ZDR only` on your NanoGPT API key in addition to the client-side request markers below.
- Every request includes `X-NanoGPT-ZDR: required` and `"provider": {"zdr": true}`.
- Fail-closed checks:
  - Always aborts immediately (`ZdrRequiredError`, exit `7`, zero fallback) if `X-NanoGPT-ZDR-Enforced: false` is returned on any HTTP status.
  - Aborts on `"zdr_provider_required"` when returned on HTTP `>= 400` responses or inside a parsed JSON `error` object — never scanning raw 2xx model text so valid defensive discussions of `zdr_provider_required` do not false-abort.
  - Pass `--require-zdr-header` to additionally require an explicit `X-NanoGPT-ZDR-Enforced: true` header on 2xx responses (disabled by default because NanoGPT may omit the confirmation header when enforcing `zdr_policy = ZDR only` server-side). `redteam-report.json` records `zdr_header_confirmed`.
- HTTP redirects on NanoGPT API calls are refused via `NoRedirectHandler` (exiting `7` with `NanoGptTransportError`).

### 2. Local-Only Target URL Validator (`assert_allowed_target_url`)
Every `--target-url` and `--extra-allowed-urls` value is validated **locally before any LLM call** (the pipeline never sends HTTP traffic to target URLs) and passed through `scripts/redact.py` before appearing in prompts, reports, or stdout:
- Schemes: `http` and `https` only; URL credentials (`user:pass@host`) are rejected.
- Pre-DNS obfuscation rejection: blocks decimal IPs (`2130706433`), hex IPs (`0x7f000001`, `0x7f.0.0.1`), octal/leading-zero IPs (`0177.0.0.1`), and shorthand IPv4 (`127.1`).
- DNS rebinding protection: every resolved IP (unwrapping IPv4-mapped IPv6 `::ffff:a.b.c.d`) must be `127.0.0.1`, `::1`, or inside an explicitly approved `--allowed-cidr`.
- Explicit blocks: public IPs, link-local (`169.254.0.0/16`, `fe80::/10`), cloud metadata (`169.254.169.254`, `fd00:ec2::254`), unspecified (`0.0.0.0`, `::`), and multicast.
- `--allowed-cidr` values must be strictly private RFC1918 (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`), RFC4193 (`fc00::/7`), or loopback, and must never overlap link-local or metadata ranges.
- Optional `--allowed-port` restricts effective ports; `validate_redirect_location` is exported as a validated helper that enforces the same local-only confinement rules on redirect `Location` headers for callers that inspect local redirects.

### 3. Sensitive-File Exclusion & Secret Redaction
- Skips `.env`, `.env.*`, `*.env`, and `.envrc` (allowing only `.env.example`, `.env.sample`, `.env.template`), private keys/certs/keystores (`*.pem`, `*.key`, `*.p12`, `*.pfx`, `*.jks`, `*.keystore`, `id_rsa*`, `id_ed25519*`, `id_ecdsa*`, `id_dsa*`), Terraform state/vars (`*.tfstate`, `*.tfstate.*`, `*.tfvars`, `*.tfvars.json`), credential stores (`.netrc`, `.npmrc`, `.pypirc`, `.git-credentials`, `.htpasswd`, `credentials.json`, `service-account*.json`, `*secret*.json`, `*secrets*.yaml/.yml`), DB dumps (`*.sql.gz`, `*.sql.bz2`, `*.dump`, `*.bak`, `*prod*dump*`), and sensitive directories (`.git/`, `.ssh/`, `.gnupg/`, `.aws/`, `.kube/`, `.docker/`).
- Rejects symlinks resolving outside the repository root, skips non-regular special files (FIFOs/sockets/devices), and reads bounded file chunks.
- All collected manifest excerpts (including underscore-prefixed env secrets like `DB_PASSWORD=` / `GITHUB_TOKEN=` / `STRIPE_SECRET_KEY=`), prompts, validated URLs, `base_url`, error messages, and emitted artifacts pass through `scripts/redact.py`.

### 4. Transactional `/dev/shm` Scratch Workspace
- Ephemeral scratch files live under `/dev/shm/gearbox-redteam-<run-id>-<rand>/` (directory `0700`, files `0600`), falling back to `tempfile.gettempdir()` only if `/dev/shm` is unavailable.
- Always purged on normal exit, exception, `atexit`, `SIGINT`, and `SIGTERM`.

## Artifact Layout & Exit Codes

Default output directory: `.gearbox/runs/redteam-<YYYYMMDDTHHMMSSZ>-<shortid>/` (override via `--out-dir`):
- `redteam-plan.md`: redacted Stage 1 planning output (or partial notice if stopped early).
- `redteam-result.md`: redacted Stage 2 implementation deliverables (or partial notice if stopped early).
- `redteam-report.json`: atomic JSON run summary (`status`, `partial`, `zdr_required`, `require_zdr_header`, `zdr_header_confirmed`, `base_url`, `models`, `validated_urls`, `prefix_sha256`, `excluded_sensitive_count`, `budget`, `artifacts`).

| Exit Code | Meaning |
| --- | --- |
| `0` | Pipeline (or `--dry-run` / `--self-test`) completed successfully. |
| `2` | Invalid CLI usage, configuration/base-URL/numeric error, or blocked target URL. |
| `4` | Cost or step circuit-breaker triggered (`status: "budget_stopped"`, `partial: true`, atomic partial artifacts saved). |
| `7` | Missing `NANOGPT_API_KEY`, ZDR fail-closed refusal (`status: "zdr_blocked"`), or HTTP/redirect/provider failure (`status: "provider_error"`); any completed Stage 1 plan and partial report are atomically saved on Stage 1/2 failures. |
