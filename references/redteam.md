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
| `NANOGPT_BASE_URL` | `https://api.nano-gpt.com/api/subscription/v1` | NanoGPT OpenAI-compatible base URL (override with `--base-url`). |
| `REDTEAM_MAX_COST_USD` | `10.0` | Hard estimated USD spend circuit-breaker (override with `--max-cost-usd`). |
| `REDTEAM_MAX_STEPS` | `120` | Hard LLM call step circuit-breaker (override with `--max-steps`). |

## Safety & Confinement Guardrails

### 1. Zero Data Retention (ZDR) Fail-Closed
- Enabled by default (`--no-zdr` is opt-in only and not recommended).
- Every request includes `X-NanoGPT-ZDR: required` and `"provider": {"zdr": true}`.
- If NanoGPT returns `zdr_provider_required` (in error code/type/message/body) or `X-NanoGPT-ZDR-Enforced: false`, `NanoGptClient` raises `ZdrRequiredError` immediately with **zero fallback** and exits `7`.
- HTTP redirects are disabled via `NoRedirectHandler`.

### 2. Local-Only Target URL Validator (`assert_allowed_target_url`)
Every `--target-url` and `--extra-allowed-urls` value is validated **before any LLM call**:
- Schemes: `http` and `https` only; URL credentials (`user:pass@host`) are rejected.
- Pre-DNS obfuscation rejection: blocks decimal IPs (`2130706433`), hex IPs (`0x7f000001`, `0x7f.0.0.1`), octal/leading-zero IPs (`0177.0.0.1`), and shorthand IPv4 (`127.1`).
- DNS rebinding protection: every resolved IP (unwrapping IPv4-mapped IPv6 `::ffff:a.b.c.d`) must be `127.0.0.1`, `::1`, or inside an explicitly approved `--allowed-cidr`.
- Explicit blocks: public IPs, link-local (`169.254.0.0/16`, `fe80::/10`), cloud metadata (`169.254.169.254`, `fd00:ec2::254`), unspecified (`0.0.0.0`, `::`), and multicast.
- `--allowed-cidr` values must be strictly private RFC1918 (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`), RFC4193 (`fc00::/7`), or loopback, and must never overlap link-local or metadata ranges.
- Optional `--allowed-port` restricts effective ports; `validate_redirect_location` enforces the same rules on redirect `Location` headers.

### 3. Sensitive-File Exclusion & Secret Redaction
- Skips `.env` and `.env.*` (allowing only `.env.example`, `.env.sample`, `.env.template`), private keys/certs (`*.pem`, `*.key`, `*.p12`, `*.pfx`, `*.jks`, `id_rsa*`, `id_ed25519*`, `id_ecdsa*`, `id_dsa*`), credential stores (`.netrc`, `.npmrc`, `.pypirc`, `credentials.json`, `service-account*.json`, `*secret*.json`, `*secrets*.yaml/.yml`), DB dumps (`*.sql.gz`, `*.sql.bz2`, `*.dump`, `*.bak`, `*prod*dump*`), and sensitive directories (`.git/`, `.ssh/`, `.gnupg/`, `.aws/`).
- All collected manifest excerpts, prompts, and emitted artifacts pass through `scripts/redact.py`.

### 4. Transactional `/dev/shm` Scratch Workspace
- Ephemeral scratch files live under `/dev/shm/gearbox-redteam-<run-id>-<rand>/` (directory `0700`, files `0600`), falling back to `tempfile.gettempdir()` only if `/dev/shm` is unavailable.
- Always purged on normal exit, exception, `atexit`, `SIGINT`, and `SIGTERM`.

## Artifact Layout & Exit Codes

Default output directory: `.gearbox/runs/redteam-<YYYYMMDDTHHMMSSZ>-<shortid>/` (override via `--out-dir`):
- `redteam-plan.md`: redacted Stage 1 planning output (or partial notice if stopped early).
- `redteam-result.md`: redacted Stage 2 implementation deliverables (or partial notice if stopped early).
- `redteam-report.json`: atomic JSON run summary (`status`, `partial`, `models`, `validated_urls`, `prefix_sha256`, `excluded_sensitive_count`, `budget`, `artifacts`).

| Exit Code | Meaning |
| --- | --- |
| `0` | Pipeline (or `--dry-run` / `--self-test`) completed successfully. |
| `2` | Invalid CLI usage, configuration error, or blocked target URL. |
| `4` | Cost or step circuit-breaker triggered (`status: "budget_stopped"`, `partial: true`, atomic partial artifacts saved). |
| `7` | Provider error, missing `NANOGPT_API_KEY`, ZDR fail-closed refusal, or HTTP/transport failure. |
