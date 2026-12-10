# Gearbox `/redteam` (`/gearbox:redteam`) Operational Reference

`/redteam` runs a strictly defensive, local-first **4-stage hybrid funnel** backed by `scripts/nanogpt_redteam.py` (Python 3.12+ stdlib-only) that keeps **100% of target repository source code out of NanoGPT** by default, uses fast non-thinking Flash for wide Stage 3 sweeps, and escalates only unresolved high-potential leads to `:thinking` in Stage 4.

## 4-Stage Hybrid Funnel (`--planner gemini`, default)

| Stage | Role | Model Resolution | Mode / Guardrails | Artifact |
| --- | --- | --- | --- | --- |
| Stage 1 | `Architecture Mapper` | `agy_models.resolve_config()["gemini_models"]["economy"]` (default `gemini-4-hydrogen-low`, override `--mapper-model`) | Read-only `agy --mode plan`, schema `schemas/repo-inventory.schema.json`; excludes `.git`, `node_modules`, builds, `.env*`, keys, dumps, and `--prompt-file` | `repo-inventory.json` |
| Stage 2 | `AppSec Surface Synthesizer` | `agy_models.resolve_config()["gemini_models"]["frontier"]` (default `gemini-4-carbon-high`, override `--synthesizer-model`) | Read-only `agy --mode plan`, schema `schemas/security-surface.schema.json`; host-side `sanitize_security_surface` strips every public domain/URL and redacts secrets | `security-surface.json` |
| Stage 3 | `Fast Sweep` | NanoGPT `deepseek/deepseek-v4.1-flash-1017-uncensored` (no `:thinking`, `temperature: 0.2`) | ZDR fail-closed, **Zero-Code-To-NanoGPT** (`--allow-runner-repo-read` default `False`), ~65% step budget (`--stage3-max-steps`), confined local-only tools, immutable 2-message prefix `[messages[0], messages[1]]` | `stage3-handoff.json` |
| Stage 4 | `Deep Escalation` | NanoGPT `deepseek/deepseek-v4.1-flash-1017-uncensored:thinking` (`temperature: 0.6`, timeout `120s`, override `--stage4-model`) | Enabled by default (`--no-stage4-escalation` disables); ZDR fail-closed, **Zero-Code-To-NanoGPT**, remaining ~35% step budget (`--stage4-max-steps`) bounded by shared cumulative `BudgetGuard`, immutable 3-message prefix `[messages[0], messages[1], messages[2]]`, strict multi-turn `reasoning_content`/`<think>` scrubbing | `redteam-findings.json`, `redteam-report.md`, `redteam-result.md`, `redteam-report.json` |

### Backward-Compatible Fallback (`--planner nanogpt`)

Passing `--planner nanogpt` preserves the 2-stage NanoGPT flow (`deepseek/deepseek-v4.1-flash-1017-uncensored:thinking` -> `deepseek/deepseek-v4.1-flash-1017-uncensored` @ `temperature: 0.2`), emitting `redteam-plan.md`, `redteam-result.md`, and `redteam-report.json`.

## Stage Contracts & Zero-Code-To-NanoGPT

1. **Stage 1 (`repo-inventory.json`)**: Purely factual software-engineering inventory with four required arrays:
   - `http_surfaces`: HTTP routes, controllers, Server Actions, middlewares/proxies, CSP/header configs.
   - `baas_surfaces`: client-exposed PostgREST tables/views, RPC functions, Storage buckets, Auth endpoints.
   - `sql_migrations`: critical SQL migration extracts (RLS `USING`/`WITH CHECK`, triggers, `SECURITY DEFINER`, `FOR UPDATE`, `CHECK`).
   - `internal_services_and_quotas`: HTML/PDF renderers, image processors, payment webhooks, email senders, quota/plan config files.
2. **Stage 2 (`security-surface.json`)**: Principal AppSec Reviewer matrix covering:
   - `stack_and_services` (frameworks, expected local ports, internal workers, session/cookie mechanism, proxy headers)
   - `auth_roles_matrix` (`tenant_a_admin`, `tenant_a_lowpriv`, `tenant_b_admin`, `anon`, `revoked_member`)
   - `verification_scenarios` ordered by criticality across all 5 invariant domains:
     1. `multi_tenant_isolation` (multi-tenant & role/BaaS/path isolation)
     2. `concurrency_toctou` (TOCTOU concurrency quotas/webhooks)
     3. `renderer_parser_isolation` (renderer/parser local callback witness `127.0.0.1:19999` + size/pixel/CSV isolation)
     4. `session_state_integrity` (session/signed-cookie/state-machine integrity)
     5. `relay_proxy_headers` (outbound relay quotas, proxy IP extraction, CSP/HSTS headers)
3. **Host-Side Public-Domain Neutralizer (`sanitize_security_surface`)**:
   - Recursively normalizes every `http://`/`https://` URL whose host is not `127.0.0.1`, `::1`, `localhost`, or an IP inside `--allowed-cidr`: URLs with paths become relative paths (`/api/...`, `/rest/v1/...`, stripping query secrets); bare origins become `http://127.0.0.1`.
   - Normalizes bare public domains (e.g. `suivi-nc.fr`, `app.prod-saas.com`, `api.stripe.com`, `xyz.supabase.co`) and non-local IPv4 literals to `127.0.0.1` while preserving source filenames and code extensions (`middleware.ts`, `migrations/001_rls.sql`, `next.config.mjs`, `docker-compose.yml`, `README.md`, `package.json`, `index.html`).
   - Applies `scripts/redact.py` (`redact_obj`) and records `neutralized_public_refs_count` in `redteam-report.json`.
4. **Stage 3 Prefix Isolation & Deterministic `stage3-handoff.json`**:
   - `messages[0]`: external `--prompt-file` content (excluded from Stage 1 scan and never shown to Stages 1/2), or a built-in local dynamic invariant-verification prompt if omitted.
   - `messages[1]`: sanitized `security-surface.json`, validated local target URLs, local witness URL (`http://127.0.0.1:<port>`), and optional `--auth-context-file` (all URLs validated via `assert_allowed_target_url`; auth tokens redacted in all persisted artifacts).
   - Zero raw source code, zero `repo-inventory.json`, zero `.env*`, and zero filesystem-reading tools unless `--allow-runner-repo-read` is explicitly passed.
   - At the end of Stage 3, host code deterministically builds, validates (`schemas/stage3-handoff.schema.json`), neutralizes (`sanitize_security_surface`), scrubs (`redact_with_extra_secrets`), and atomically persists `stage3-handoff.json` with:
     - `confirmed_findings`: already proven & replayed in Stage 3 (do not retest in isolation).
     - `hard_closed_surfaces`: scenarios returning strictly consistent `401`/`403` authorization rejections (no status variation, no witness hits, no canaries).
     - `escalation_leads`: prioritized high-potential leads (`validation_400_422`, `intermittent_500`, `parallel_divergence`, `rich_parser_or_multistep`, `unverified_or_partial`) with `observed_statuses`, `latency_spread_ms`, and capped redacted `error_excerpts`.
5. **Stage 4 Deep Escalation (`:thinking`) & Multi-Turn Hygiene**:
   - Cleanly short-circuits (zero NanoGPT calls) when `--no-stage4-escalation` is set (`stage4_status: "disabled"`), `escalation_leads` is empty (`stage4_status: "skipped_no_leads"`), or remaining cumulative step/USD budget is exhausted (`stage4_status: "skipped_budget_exhausted"`).
   - Uses a **3-message immutable pinned prefix** in `ContextWindowManager`:
     - `messages[0]`: external `--prompt-file` augmented with a concise Stage 4 escalation directive, or built-in defensive Stage 4 prompt.
     - `messages[1]`: projected `security-surface.json` + local auth context + witness URL.
     - `messages[2]`: sanitized `stage3-handoff.json`.
   - **Multi-turn `:thinking` hygiene**: `strip_reasoning_from_assistant_message` and `strip_think_tags` scrub `reasoning_content`, `reasoning`, `thinking` keys and `<think>...</think>` blocks (including unclosed trailing `<think>...`) from all historical assistant messages on every Stage 4 turn and defensively inside `NanoGptClient.chat_completion`, preventing HTTP 400 provider errors and context blowup.
   - Sliding-window pruning compacts middle turns every 8 turns or above `--max-context-tokens` (`140000`) while keeping all pinned prefix messages byte-for-byte immutable and keeping assistant `tool_calls` paired atomically with their `tool` responses.
6. **Consolidation & Deduplication**:
   - Every verified finding is tagged with `discovered_by_stage` (`"stage3"` or `"stage4"`).
   - Stage 3 and Stage 4 findings are consolidated and deduplicated by normalized `(scenario_id, invariant_broken, location_or_endpoint)` (recording `corroborated_by_stages`) into `redteam-findings.json` (`stage3_count`, `stage4_count`, `total_count`) and `redteam-report.md` (funnel summary + per-finding Stage 3/4 attribution).

## Confined Stage 3 & Stage 4 Local-Only Tools

Zero shell execution and zero payload generators exist in Stages 3 and 4. Only stdlib-only local verification tools are exposed:

- **`local_http_request` (alias `http_probe`)**: Single HTTP request guarded by `assert_allowed_target_url` + `_LocalNoRedirectHandler` (blocks redirects without following, `redirect_blocked: true`), max 16 KB body truncation, returning `status`, `latency_ms`, `headers`, `body_excerpt`, `truncated`, `canaries_detected` (`CANARY_[A-Z0-9_-]+`), and `redirect_blocked`.
- **`local_parallel_requests` (alias `race_burst`)**: 5..30 synchronized parallel requests using `threading.Barrier` + `ThreadPoolExecutor`; validates every URL upfront before spawning threads and returns `count`, `status_counts`, `min_latency_ms`, `max_latency_ms`, and `canaries_detected`.
- **`check_callback_witness`**: Queries `LocalCallbackWitness` (`ThreadingHTTPServer` bound strictly to `127.0.0.1` on `--witness-port`, default `19999`; `0` for ephemeral; `--no-witness` to disable) cleaned up transactionally on exit, exception, `atexit`, `SIGINT`, and `SIGTERM`.
- **`record_verified_finding`**: Persists a finding to `redteam-findings.json` ONLY when `dynamic_evidence` is non-empty, `replay_confirmed` is strictly `true`, and `evidence_call_ids` cites `>= 2` distinct recorded ledger calls for that scenario; rejects theoretical or unreplayed claims.
- Per-scenario retry cap: `--max-scenario-retries` (default `8`, reset for Stage 4 leads).

## CLI Flags & Environment Variables

| Flag | Default | Purpose |
| --- | --- | --- |
| `--planner {gemini,nanogpt}` | `gemini` | Select 4-stage hybrid funnel or legacy 2-stage NanoGPT fallback. |
| `--mapper-model <slug>` | `agy_models` `economy` (`gemini-4-hydrogen-low`) | Stage 1 model override. |
| `--synthesizer-model <slug>` | `agy_models` `frontier` (`gemini-4-carbon-high`) | Stage 2 model override. |
| `--agy-bin <bin>` | `agy` | Antigravity CLI binary override (ignores repo-local config). |
| `--no-stage4-escalation` | `False` | Disable Stage 4 Deep Escalation (`:thinking`) in `--planner gemini` mode. |
| `--stage4-model <slug>` | `deepseek/deepseek-v4.1-flash-1017-uncensored:thinking` | Stage 4 Deep Escalation model override. |
| `--stage4-temperature <float>` | `0.6` | Stage 4 sampling temperature (`0.0 <= t <= 2.0`). |
| `--stage4-timeout <float>` | `120.0` | Stage 4 HTTP request timeout in seconds (`> 0`). |
| `--stage3-max-steps <int>` | `~65%` of `--max-steps` (`78` of `120`) | Optional Stage 3 step budget override. |
| `--stage4-max-steps <int>` | remaining `~35%` (`42` of `120`) | Optional Stage 4 step budget override (always bounded by shared cumulative `--max-steps`). |
| `--allow-runner-repo-read` | `False` | Opt-in bounded redacted file reader for Stages 3/4 (Zero-Code-To-NanoGPT is default). |
| `--prompt-file <path>` | *(none)* | External Stage 3/4 `messages[0]` prompt (excluded from Stage 1 scan). |
| `--auth-context-file <path>` | *(none)* | Optional local test URLs, role tokens/headers, `CANARY_*` markers, and `witness_url`. |
| `--witness-port <int>` / `--no-witness` | `19999` / `False` | Loopback callback witness port (`0` for ephemeral) or disable witness listener. |
| `--max-scenario-retries <int>` | `8` | Per-scenario local tool retry cap. |

| Variable | Default | Purpose |
| --- | --- | --- |
| `NANOGPT_API_KEY` | *(required for live calls)* | Bearer token for NanoGPT API (never logged; redacted in errors). |
| `NANOGPT_BASE_URL` | `https://api.nano-gpt.com/api/subscription/v1` | NanoGPT OpenAI-compatible base URL (requires HTTPS on `nano-gpt.com` / `*.nano-gpt.com` unless `--allow-custom-base-url` is passed). |
| `REDTEAM_MAX_COST_USD` | `10.0` | Hard finite cumulative estimated USD spend circuit-breaker across Stages 3 + 4 (`--max-cost-usd`). |
| `REDTEAM_MAX_STEPS` | `120` | Hard cumulative LLM call step circuit-breaker across Stages 3 + 4 (`--max-steps`). |

## Guardrails Summary

- **ZDR Fail-Closed**: Sends `X-NanoGPT-ZDR: required` + `"provider": {"zdr": true}`; aborts (`ZdrRequiredError`, exit `7`, zero fallback) on `X-NanoGPT-ZDR-Enforced: false` or `zdr_provider_required` on HTTP `>= 400` / JSON `error`. Set `zdr_policy = ZDR only` on the NanoGPT API key; pass `--require-zdr-header` to require `X-NanoGPT-ZDR-Enforced: true`.
- **Strict Local-Only URL Validator (`assert_allowed_target_url`)**: Allows only `http`/`https` without credentials; rejects decimal/hex/octal/shorthand obfuscated IPs pre-DNS; requires every resolved IP (unwrapping `::ffff:a.b.c.d`) to be `127.0.0.1`, `::1`, or inside validated private `--allowed-cidr` (RFC1918/RFC4193, excluding link-local/metadata/unspecified/multicast).
- **Sensitive-File Exclusion & Redaction**: Skips `.env*` (except `.example`/`.sample`/`.template`), `.envrc`, keys/certs/keystores, Terraform state/vars, credential stores, DB dumps, sensitive dirs, external symlinks, and special files; redacts all artifacts and auth tokens via `scripts/redact.py`.
- **Transactional `/dev/shm` Scratch**: Ephemeral scratch under `/dev/shm/gearbox-redteam-<run-id>-<rand>/` (`0700`/`0600`), purged on exit, exception, `atexit`, `SIGINT`, and `SIGTERM`.

## Artifact Layout & Exit Codes

Default output directory: `.gearbox/runs/redteam-<YYYYMMDDTHHMMSSZ>-<shortid>/` (override via `--out-dir`):
- `repo-inventory.json`: redacted Stage 1 inventory (preserved atomically even if Stages 2, 3, or 4 fail).
- `security-surface.json`: host-sanitized Stage 2 invariant matrix (preserved atomically even if Stages 3 or 4 fail).
- `stage3-handoff.json`: deterministic, sanitized, secret-scrubbed Stage 3 -> Stage 4 handoff (`confirmed_findings`, `hard_closed_surfaces`, `escalation_leads`, `stage3_stats`; preserved atomically even if Stage 4 fails).
- `redteam-findings.json`: consolidated, deduplicated, replayed dynamic findings (`verified_findings` with `discovered_by_stage`, `stage3_count`, `stage4_count`, `total_count`, `rejected_findings_count`).
- `redteam-report.md`: human-readable Markdown 4-stage funnel summary + per-finding table & details with Stage 3 / Stage 4 attribution.
- `redteam-result.md`: redacted narrative verification summary from Stage 3 (and Stage 4 when executed, or partial notice if stopped early).
- `redteam-report.json`: atomic JSON run summary (`planner_mode`, `status`, `partial`, `models` including `escalator`/`escalator_temperature`/`escalator_timeout_seconds`, `stage4_enabled`, `stage4_status`, `stage3_steps_budget`, `stage4_steps_budget`, `stage3_steps_used`, `stage4_steps_used`, `escalation_leads_count`, `stages_completed`, `allow_runner_repo_read`, `prompt_file_excluded`, `neutralized_public_refs_count`, `verified_findings_count`, `zdr_required`, `zdr_header_confirmed`, `validated_urls`, `prefix_sha256`, `stage4_prefix_sha256`, cumulative `budget`, `artifacts`).

| Exit Code | Meaning |
| --- | --- |
| `0` | Pipeline (or `--dry-run` / `--self-test`) completed successfully. |
| `2` | Invalid CLI usage, configuration/base-URL/numeric error, or blocked target URL / auth-context URL. |
| `4` | Cumulative cost or step circuit-breaker triggered (`status: "budget_stopped"`, `partial: true`, all prior stage artifacts and findings preserved). |
| `7` | Missing `NANOGPT_API_KEY`, Gemini stage failure (`status: "gemini_stage_error"`), ZDR fail-closed refusal (`status: "zdr_blocked"`), or provider/HTTP failure (`status: "provider_error"`); completed earlier-stage artifacts and partial report are saved atomically. |
