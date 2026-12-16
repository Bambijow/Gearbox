#!/usr/bin/env python3
"""Read-only Claude Code review/director worker for Gemini-orchestrated Gearbox.

Applies unhobbling principles:
- Explicit `--effort` calibration instead of prompt boosters.
- Generous hard backstops (`--max-turns`, `--timeout`, optional `--max-budget-usd`)
  that are surfaced transparently to Claude alongside pacing posture and a live
  elapsed-time clock (`PostToolUse` hook).
- Lean headless context (`--disable-slash-commands`, `--strict-mcp-config`,
  `--exclude-dynamic-system-prompt-sections`, `--permission-prompts none`)
  while keeping the read-only boundary (`--permission-mode plan`, `--tools Read,Glob,Grep`).
- Unattended problem reporting (`harness_issues` persisted to `harness-reports.jsonl`).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCHEMAS = {
    "review": ROOT / "references/worker-review-result.schema.json",
    "director": ROOT / "references/worker-director-result.schema.json",
}
SCHEMA = SCHEMAS["review"]
REQUIRED_BY_ROLE = {
    "review": {"status", "summary", "findings", "verification_gaps", "residual_risks"},
    "director": {"status", "summary", "direction", "decisions", "constraints", "acceptance_gates", "open_questions"},
}
REQUIRED = REQUIRED_BY_ROLE["review"]

EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
PACING_MODES = ("quick", "balanced", "thorough")
DEFAULT_EFFORT_BY_TIER = {
    "fast": "low",
    "standard": "medium",
    "deep": "high",
}
DEFAULT_PACING_BY_TIER = {
    "fast": "quick",
    "standard": "balanced",
    "deep": "thorough",
}
DEFAULT_MAX_TURNS_BY_ROLE = {
    "review": 25,
    "director": 20,
}
DEFAULT_TIMEOUT_SECONDS = 600
PACING_GUIDANCE = {
    "quick": "Finish quickly: focus on the highest-risk seams and avoid broad file exploration.",
    "balanced": "Use a balanced pass: inspect the diff, changed files, and direct dependencies without crawling unrelated code.",
    "thorough": "Use the available turns and time budget to verify invariants, edge cases, and direct callers before concluding.",
}

try:
    from . import agy_models, usage_ledger
except ImportError:
    _script_dir = str(Path(__file__).resolve().parent)
    if _script_dir not in sys.path:
        sys.path.insert(0, _script_dir)
    import agy_models
    import usage_ledger


EXIT_QUOTA = 8
QUOTA_ERROR_RE = re.compile(
    r"(?i)\b(?:quota(?:\s+exceeded|\s+exhausted|\s+limit)?|resource[_\s-]?exhausted|"
    r"insufficient[_\s-]?quota|rate[_\s-]?limit(?:ed|s)?|too\s+many\s+requests|"
    r"usage\s+limit|credit\s+balance|out\s+of\s+tokens|token\s+limit\s+exceeded|"
    r"billing\s+limit|http\s*429|status\s*[:=]?\s*429)\b"
)


def is_quota_error(*texts: str) -> bool:
    combined = "\n".join(t for t in texts if isinstance(t, str) and t)
    return bool(combined and QUOTA_ERROR_RE.search(combined))


def fail(reason, code: int = 7):
    print("claude-review-worker: " + reason, file=sys.stderr)
    raise SystemExit(code)


def git(repo, *args):
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if result.returncode:
        fail("git failure: " + result.stderr.strip())
    return result.stdout.strip()


def load_claude_schema(schema: Path) -> str:
    try:
        data = json.loads(schema.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        fail(f"Invalid schema {schema}: {exc}")
    if not isinstance(data, dict):
        fail(f"Schema {schema} must be a JSON object")
    data.pop("$schema", None)
    return json.dumps(data, separators=(",", ":"))


def resolve_effort(effort: str | None, tier: str) -> str:
    if effort:
        norm = str(effort).strip().lower()
        if norm not in EFFORT_LEVELS:
            fail(f"Invalid effort level {effort!r}; expected one of {', '.join(EFFORT_LEVELS)}")
        return norm
    return DEFAULT_EFFORT_BY_TIER.get(tier, "medium")


def resolve_pacing(pacing: str | None, tier: str) -> str:
    if pacing:
        norm = str(pacing).strip().lower()
        if norm not in PACING_MODES:
            fail(f"Invalid pacing mode {pacing!r}; expected one of {', '.join(PACING_MODES)}")
        return norm
    return DEFAULT_PACING_BY_TIER.get(tier, "balanced")


def resolve_max_turns(max_turns: int | None, role: str) -> int:
    if max_turns is not None:
        return max(1, int(max_turns))
    return DEFAULT_MAX_TURNS_BY_ROLE.get(role, 25)


def build_harness_context(
    *,
    role: str,
    effort: str,
    max_turns: int,
    timeout_seconds: int | None,
    max_budget_usd: float | None,
    pacing: str,
) -> str:
    limits = [f"max_turns={max_turns}", f"effort={effort}"]
    if timeout_seconds and timeout_seconds > 0:
        limits.append(f"wall_timeout={timeout_seconds}s")
    if max_budget_usd and max_budget_usd > 0:
        limits.append(f"max_budget_usd=${max_budget_usd:g}")
    pacing_note = PACING_GUIDANCE.get(pacing, PACING_GUIDANCE["balanced"])
    return (
        f"Gearbox headless read-only {role} worker. "
        f"Hard backstops: {', '.join(limits)}. "
        f"{pacing_note} "
        "Do not stop early to write handoff notes or defer inspection that fits within your remaining turns and time; "
        "complete the structured output directly while respecting the read-only boundary. "
        "If a required file, diff, context detail, credential, or tool is missing or failing in this unattended run, "
        "report it in the optional `harness_issues` field instead of guessing."
    )


def _format_hook_command(script_path: Path, state_path: Path) -> str:
    argv = [sys.executable, "-I", str(script_path), "--clock-tick", "--clock-state", str(state_path)]
    if os.name == "nt":
        return subprocess.list2cmdline(argv)
    return " ".join(shlex.quote(part) for part in argv)


def build_clock_settings(state_path: Path, script_path: Path | None = None) -> str:
    hook_cmd = _format_hook_command((script_path or Path(__file__)).resolve(), state_path.resolve())
    settings = {
        "hooks": {
            "PostToolUse": [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": hook_cmd,
                            "timeout": 2,
                        }
                    ],
                }
            ]
        }
    }
    return json.dumps(settings, separators=(",", ":"))


def run_clock_tick(state_path: Path, *, now: float | None = None) -> dict:
    """Emit a compact elapsed-time signal for Claude Code's PostToolUse hook."""
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(state, dict):
        return {}
    started_at = float(state.get("started_at", 0.0) or 0.0)
    timeout_seconds = int(state.get("timeout_seconds", 0) or 0)
    max_turns = int(state.get("max_turns", 0) or 0)
    tool_calls = int(state.get("tool_calls", 0) or 0) + 1
    state["tool_calls"] = tool_calls
    try:
        state_path.write_text(json.dumps(state), encoding="utf-8")
    except OSError:
        pass
    current = time.time() if now is None else float(now)
    elapsed = max(0, int(round(current - started_at)))
    parts = [f"elapsed={elapsed}s"]
    wrap_up = False
    if timeout_seconds > 0:
        remaining = max(0, timeout_seconds - elapsed)
        parts = [f"elapsed={elapsed}s/{timeout_seconds}s", f"remaining={remaining}s"]
        if remaining <= 60 or elapsed >= int(timeout_seconds * 0.8):
            wrap_up = True
    parts.append(f"tool_calls={tool_calls}")
    if max_turns > 0:
        parts.append(f"max_turns={max_turns}")
    msg = "[harness-clock] " + " ".join(parts)
    if wrap_up:
        msg += " — nearing timeout; wrap up and emit the structured output."
    return {
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": msg,
        }
    }


def build_command(
    binary,
    prompt,
    model,
    schema,
    max_turns=None,
    *,
    role="review",
    effort="medium",
    timeout_seconds=DEFAULT_TIMEOUT_SECONDS,
    max_budget_usd=None,
    pacing="balanced",
    mcp_configs=(),
    settings_json=None,
):
    if not model:
        fail("Explicit Claude model required")
    effective_max_turns = resolve_max_turns(max_turns, role)
    harness_ctx = build_harness_context(
        role=role,
        effort=effort or "medium",
        max_turns=effective_max_turns,
        timeout_seconds=timeout_seconds,
        max_budget_usd=max_budget_usd,
        pacing=pacing or "balanced",
    )
    cmd = [
        binary,
        "-p", prompt,
        "--model", model,
    ]
    if effort:
        cmd += ["--effort", effort]
    cmd += [
        "--no-session-persistence",
        "--output-format", "json",
        "--permission-mode", "plan",
        "--permission-prompts", "none",
        "--tools", "Read,Glob,Grep",
        "--disable-slash-commands",
        "--exclude-dynamic-system-prompt-sections",
        "--strict-mcp-config",
    ]
    if mcp_configs:
        cmd += ["--mcp-config", *[str(c) for c in mcp_configs]]
    cmd += ["--max-turns", str(effective_max_turns)]
    if max_budget_usd is not None and float(max_budget_usd) > 0:
        formatted_budget = f"{float(max_budget_usd):.4f}".rstrip("0").rstrip(".")
        cmd += ["--max-budget-usd", formatted_budget]
    cmd += ["--append-system-prompt", harness_ctx]
    if settings_json:
        cmd += ["--settings", settings_json]
    cmd += ["--json-schema", load_claude_schema(schema)]
    return cmd


def format_claude_failure(stderr: str, stdout: str) -> str:
    err = (stderr or "").strip()
    if err:
        return err[-800:]
    out = (stdout or "").strip()
    if not out:
        return "(no stderr or stdout output)"
    try:
        env = json.loads(out)
        if isinstance(env, dict):
            parts = []
            for key in ("subtype", "result", "error"):
                val = env.get(key)
                if val:
                    parts.append(f"{key}={val}")
            errs = env.get("errors")
            if isinstance(errs, list) and errs:
                parts.append("errors=" + "; ".join(str(e) for e in errs))
            if parts:
                return " | ".join(parts)[:800]
    except ValueError:
        pass
    return out[-800:]


def _try_parse_envelope(raw: str) -> dict | None:
    try:
        env = json.loads(raw)
        return env if isinstance(env, dict) else None
    except ValueError:
        return None


def parse(raw, role="review"):
    envelope = _try_parse_envelope(raw)
    if envelope is None:
        fail("Claude did not return a JSON envelope")
    if envelope.get("is_error") is True:
        fail("Claude returned an error: " + format_claude_failure("", raw))
    data = envelope.get("structured_output")
    required = REQUIRED_BY_ROLE[role]
    if not isinstance(data, dict) or not required <= data.keys():
        detail = format_claude_failure("", raw)
        fail(f"Missing structured {role} fields ({detail})")
    return envelope, data


def _archive_existing(path: Path) -> Path | None:
    if not path.is_file():
        return None
    stem = path.name[:-len(path.suffix)] if path.suffix else path.name
    n = 1
    while True:
        cand = path.parent / f"{stem}.attempt-{n}{path.suffix}"
        if not cand.exists():
            shutil.copy2(path, cand)
            return cand
        n += 1


def _record_usage(
    run_dir: Path,
    dispatch_id: str,
    role: str,
    model: str,
    task_kind: str | None,
    outcome: str,
    envelope: dict,
    *,
    effort: str | None = None,
) -> None:
    path = run_dir / "usage.json"
    data = usage_ledger.load(path)
    if any(item.get("dispatch_id") == dispatch_id for item in data["items"]):
        usage_ledger.reconcile_state(run_dir)
        return
    usage = envelope.get("usage") if isinstance(envelope.get("usage"), dict) else {}
    item = {
        "dispatch_id": dispatch_id,
        "kind": role,
        "provider": "claude",
        "model": model,
        "task_kind": task_kind,
        "outcome": outcome,
        "recorded_at": int(time.time()),
        "estimated": False,
    }
    if effort:
        item["effort"] = effort
    for src, dst in (
        ("input_tokens", "input_tokens"),
        ("output_tokens", "output_tokens"),
        ("cache_read_input_tokens", "cached_input_tokens"),
        ("cached_input_tokens", "cached_input_tokens"),
    ):
        val = usage.get(src)
        if dst not in item and isinstance(val, int) and val >= 0:
            item[dst] = val
    cost = envelope.get("total_cost_usd")
    if isinstance(cost, (int, float)) and cost >= 0:
        item["reported_cost_usd"] = float(cost)
    data["items"].append(item)
    usage_ledger.save(path, data)
    usage_ledger.reconcile_state(run_dir)


def _record_harness_issues(
    run_dir: Path,
    dispatch_id: str,
    role: str,
    model: str,
    effort: str,
    issues: list,
) -> int:
    valid = [i for i in issues if isinstance(i, dict) and i.get("summary")]
    if not valid:
        return 0
    report_path = run_dir / "harness-reports.jsonl"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    now = int(time.time())
    with report_path.open("a", encoding="utf-8") as fh:
        for issue in valid:
            rec = {
                "recorded_at": now,
                "provider": "claude",
                "dispatch_id": dispatch_id,
                "role": role,
                "model": model,
                "effort": effort,
                "issue": issue,
            }
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return len(valid)


def self_test():
    for role, schema_path in SCHEMAS.items():
        command = build_command("claude", "Review code", "sonnet", schema_path, role=role)
        assert "--permission-mode" in command and "plan" in command
        assert "--permission-prompts" in command and command[command.index("--permission-prompts") + 1] == "none"
        assert "--no-session-persistence" in command and "--tools" in command
        assert "--disable-slash-commands" in command
        assert "--exclude-dynamic-system-prompt-sections" in command
        assert "--strict-mcp-config" in command
        assert "--effort" in command and command[command.index("--effort") + 1] == "medium"
        assert "--append-system-prompt" in command
        sys_prompt = command[command.index("--append-system-prompt") + 1]
        assert "harness_issues" in sys_prompt and f"max_turns={DEFAULT_MAX_TURNS_BY_ROLE[role]}" in sys_prompt
        for booster in ("IMPORTANT", "MUST", "CRITICAL"):
            assert booster not in sys_prompt
        schema_arg = command[command.index("--json-schema") + 1]
        assert "\n" not in schema_arg and "\r" not in schema_arg
        parsed = json.loads(schema_arg)
        assert "$schema" not in parsed
        assert parsed.get("type") == "object"
        assert "required" in parsed and set(parsed["required"]) == REQUIRED_BY_ROLE[role]
        assert "harness_issues" in parsed["properties"]
        assert "harness_issues" not in parsed["required"]
        assert command[command.index("--max-turns") + 1] == str(DEFAULT_MAX_TURNS_BY_ROLE[role])
    cmd_custom = build_command(
        "claude", "Review code", "claude-opus-5-5", SCHEMAS["review"],
        max_turns=30, effort="high", pacing="thorough", max_budget_usd=1.5,
        mcp_configs=["/tmp/inspo.json"], settings_json='{"hooks":{}}',
    )
    assert cmd_custom[cmd_custom.index("--max-turns") + 1] == "30"
    assert cmd_custom[cmd_custom.index("--effort") + 1] == "high"
    assert cmd_custom[cmd_custom.index("--max-budget-usd") + 1] == "1.5"
    assert cmd_custom[cmd_custom.index("--mcp-config") + 1] == "/tmp/inspo.json"
    assert cmd_custom[cmd_custom.index("--settings") + 1] == '{"hooks":{}}'
    assert "error_max_turns" in format_claude_failure("", '{"subtype":"error_max_turns","is_error":true}')
    assert "boom" in format_claude_failure("boom", "")
    payload = {k: [] for k in REQUIRED_BY_ROLE["review"]}
    assert parse(json.dumps({"structured_output": payload}), "review")[1] == payload
    dir_payload = {k: [] for k in REQUIRED_BY_ROLE["director"]}
    assert parse(json.dumps({"structured_output": dir_payload}), "director")[1] == dir_payload
    try:
        parse('{"is_error":true,"subtype":"error_max_turns"}')
    except SystemExit:
        pass
    else:
        raise AssertionError("Accepted Claude error")
    with tempfile.TemporaryDirectory() as td:
        tdir = Path(td)
        res = tdir / "review.json"
        res.write_text('{"status":"success"}\n', encoding="utf-8")
        arc = _archive_existing(res)
        assert arc and arc.name == "review.attempt-1.json"
        rd = tdir / "run"
        usage_ledger.save(rd / "state.json", {"budgets": {"max_review_dispatches": 5}, "usage": {"gemini_dispatches": 0, "worker_dispatches": 0, "review_dispatches": 0}})
        _record_usage(rd, "r1", "review", "sonnet", "backend", "success", {"usage": {"input_tokens": 10, "output_tokens": 5}, "total_cost_usd": 0.05}, effort="medium")
        st = json.loads((rd / "state.json").read_text(encoding="utf-8"))
        assert st["usage"]["review_dispatches"] == 1
        recorded = _record_harness_issues(rd, "r1", "review", "sonnet", "medium", [{"category": "missing_file", "summary": "diff missing"}])
        assert recorded == 1 and (rd / "harness-reports.jsonl").is_file()
        clock_state = tdir / "clock.json"
        clock_state.write_text(json.dumps({"started_at": 1000.0, "timeout_seconds": 300, "max_turns": 25, "tool_calls": 0}), encoding="utf-8")
        tick1 = run_clock_tick(clock_state, now=1042.0)
        ctx1 = tick1["hookSpecificOutput"]["additionalContext"]
        assert "elapsed=42s/300s" in ctx1 and "remaining=258s" in ctx1 and "tool_calls=1" in ctx1
        assert "wrap up" not in ctx1
        tick2 = run_clock_tick(clock_state, now=1260.0)
        assert "wrap up" in tick2["hookSpecificOutput"]["additionalContext"]
        settings_obj = json.loads(build_clock_settings(clock_state))
        assert "PostToolUse" in settings_obj["hooks"]
    print("PASS: read-only Claude reviewer self-test")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--worktree", type=Path)
    p.add_argument("--prompt", type=Path)
    p.add_argument("--result", type=Path)
    p.add_argument("--meta", type=Path)
    p.add_argument("--role", choices=tuple(SCHEMAS), default="review")
    p.add_argument("--model", default=None)
    p.add_argument("--model-tier", choices=["fast", "standard", "deep"],
                   help="Resolve Claude model ID from .gearbox/config.md when --model is omitted.")
    p.add_argument("--effort", choices=list(EFFORT_LEVELS), default=None,
                   help="Claude effort level (default derives from tier: fast=low, standard=medium, deep=high).")
    p.add_argument("--pacing", choices=list(PACING_MODES), default=None,
                   help="Pacing cue surfaced to Claude (default derives from tier).")
    p.add_argument("--cwd", type=Path)
    p.add_argument("--config", type=Path)
    p.add_argument("--run-dir", type=Path)
    p.add_argument("--dispatch-id")
    p.add_argument("--task-kind")
    p.add_argument("--claude-bin", default="claude")
    p.add_argument("--max-turns", type=int, default=None,
                   help="Hard turn backstop (defaults: review=25, director=20).")
    p.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SECONDS,
                   help="Wall-clock timeout backstop in seconds (0 disables; default 600).")
    p.add_argument("--max-budget-usd", type=float, default=None,
                   help="Optional hard USD budget backstop passed to Claude.")
    p.add_argument("--mcp-config", action="append", default=[],
                   help="Explicit MCP config path/JSON to expose (strict mode ignores all other MCPs).")
    p.add_argument("--no-time-clock", action="store_true",
                   help="Disable the lightweight PostToolUse elapsed-time clock hook.")
    p.add_argument("--allow-over-budget", action="store_true")
    p.add_argument("--clock-tick", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--clock-state", type=Path, help=argparse.SUPPRESS)
    p.add_argument("--self-test", action="store_true")
    args = p.parse_args()
    if args.clock_tick:
        if args.clock_state:
            print(json.dumps(run_clock_tick(args.clock_state)))
        else:
            print("{}")
        return
    if args.self_test:
        self_test()
        return
    if not (args.worktree and args.prompt and args.result):
        p.error("--worktree, --prompt and --result are required")
    repo = args.worktree.resolve()
    if not repo.is_dir() or not args.prompt.is_file():
        fail("Worktree or prompt missing")
    if not shutil.which(args.claude_bin):
        fail("Claude Code executable missing")

    cfg = agy_models.resolve_config(args.cwd or repo, args.config)
    default_tier = "deep" if args.role == "director" else "standard"
    effective_tier = args.model_tier or default_tier
    model = args.model or cfg["claude_models"][effective_tier]
    effort = resolve_effort(args.effort, effective_tier)
    pacing = resolve_pacing(args.pacing, effective_tier)
    max_turns = resolve_max_turns(args.max_turns, args.role)
    timeout_seconds = args.timeout if (args.timeout and args.timeout > 0) else None
    schema = SCHEMAS[args.role]

    if args.run_dir and not args.allow_over_budget and (args.run_dir / "state.json").is_file():
        bcheck = usage_ledger.check_dispatch_budget(args.run_dir, provider="claude", kind=args.role)
        if not bcheck["allowed"]:
            fail("BUDGET_EXCEEDED: " + "; ".join(bcheck["reasons"]))

    base = git(repo, "rev-parse", "HEAD")
    if git(repo, "status", "--porcelain"):
        fail("Review worktree must start clean")
    prompt = args.prompt.read_text(encoding="utf-8")
    started = time.time()
    did = args.dispatch_id or f"claude-{args.role}-{int(started)}"

    clock_state_path: Path | None = None
    settings_json: str | None = None
    if not args.no_time_clock and timeout_seconds:
        fd, raw_path = tempfile.mkstemp(prefix="gearbox-claude-clock-", suffix=".json")
        os.close(fd)
        clock_state_path = Path(raw_path)
        clock_state_path.write_text(
            json.dumps({
                "started_at": started,
                "timeout_seconds": timeout_seconds,
                "max_turns": max_turns,
                "tool_calls": 0,
            }),
            encoding="utf-8",
        )
        settings_json = build_clock_settings(clock_state_path)

    cmd = build_command(
        args.claude_bin,
        prompt,
        model,
        schema,
        max_turns=max_turns,
        role=args.role,
        effort=effort,
        timeout_seconds=timeout_seconds,
        max_budget_usd=args.max_budget_usd,
        pacing=pacing,
        mcp_configs=args.mcp_config,
        settings_json=settings_json,
    )

    try:
        try:
            proc = subprocess.run(
                cmd,
                cwd=repo,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
            )
        except subprocess.TimeoutExpired:
            fail(f"TIMEOUT after {timeout_seconds}s")
    finally:
        if clock_state_path is not None:
            clock_state_path.unlink(missing_ok=True)

    raw_envelope = _try_parse_envelope(proc.stdout)
    if proc.returncode:
        if args.run_dir and raw_envelope is not None:
            _record_usage(args.run_dir, did, args.role, model, args.task_kind, "failure", raw_envelope, effort=effort)
        detail = format_claude_failure(proc.stderr, proc.stdout)
        if is_quota_error(proc.stderr, proc.stdout, detail):
            fail("QUOTA_EXHAUSTED: Claude quota or rate limit reached: " + detail, code=EXIT_QUOTA)
        fail("Claude failed: " + detail)
    try:
        envelope, data = parse(proc.stdout, args.role)
    except SystemExit:
        if args.run_dir and raw_envelope is not None:
            _record_usage(args.run_dir, did, args.role, model, args.task_kind, "failure", raw_envelope, effort=effort)
        if is_quota_error(proc.stderr, proc.stdout):
            fail("QUOTA_EXHAUSTED: Claude quota or rate limit reached", code=EXIT_QUOTA)
        raise
    if git(repo, "rev-parse", "HEAD") != base or git(repo, "status", "--porcelain"):
        fail("Read-only Claude review changed worktree")
    args.result.parent.mkdir(parents=True, exist_ok=True)
    _archive_existing(args.result)
    args.result.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    harness_issues = data.get("harness_issues") if isinstance(data.get("harness_issues"), list) else []
    harness_issue_count = 0
    if args.run_dir and harness_issues:
        harness_issue_count = _record_harness_issues(args.run_dir, did, args.role, model, effort, harness_issues)
    else:
        harness_issue_count = len([i for i in harness_issues if isinstance(i, dict) and i.get("summary")])

    meta = args.meta or args.result.with_suffix(".meta.json")
    meta.parent.mkdir(parents=True, exist_ok=True)
    _archive_existing(meta)
    meta.write_text(json.dumps({
        "provider": "claude",
        "role": args.role,
        "model": model,
        "resolved_model": model,
        "effort": effort,
        "pacing": pacing,
        "max_turns": max_turns,
        "timeout_seconds": timeout_seconds,
        "max_budget_usd": args.max_budget_usd,
        "time_clock": settings_json is not None,
        "isolation": "fresh-print-plan-readonly",
        "base_sha": base,
        "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
        "duration_seconds": round(time.time() - started, 3),
        "num_turns": envelope.get("num_turns"),
        "stop_reason": envelope.get("stop_reason"),
        "subtype": envelope.get("subtype"),
        "harness_issue_count": harness_issue_count,
        "total_cost_usd": envelope.get("total_cost_usd"),
        "usage": envelope.get("usage", {}),
    }, indent=2) + "\n", encoding="utf-8")
    if args.run_dir:
        outcome = "success" if data.get("status") in {"success", "approved"} else "failure"
        _record_usage(args.run_dir, did, args.role, model, args.task_kind, outcome, envelope, effort=effort)
    print(json.dumps(data, indent=2))


if __name__ == "__main__":
    main()
