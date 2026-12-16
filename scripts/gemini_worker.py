#!/usr/bin/env python3
"""Execute one Antigravity headless worker in a dedicated, clean Git worktree."""
from __future__ import annotations
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCHEMAS = {
    "implementation": ROOT / "references/worker-implementation-result.schema.json",
    "simplify": ROOT / "references/worker-implementation-result.schema.json",
    "integrate": ROOT / "references/worker-implementation-result.schema.json",
    "ship": ROOT / "references/worker-implementation-result.schema.json",
    "verify": ROOT / "references/worker-implementation-result.schema.json",
    "review": ROOT / "references/worker-review-result.schema.json",
}
IMPL_REQUIRED = {"status", "summary", "integration_base_sha", "head_sha",
                 "changed_files", "verification", "risks", "notes"}
REVIEW_REQUIRED = {"status", "summary", "findings", "verification_gaps", "residual_risks"}
REQUIRED = {
    "implementation": IMPL_REQUIRED,
    "simplify": IMPL_REQUIRED,
    "integrate": IMPL_REQUIRED,
    "ship": IMPL_REQUIRED,
    "verify": IMPL_REQUIRED,
    "review": REVIEW_REQUIRED,
}
READONLY_KINDS = {"review", "verify"}
OWNED_REQUIRED_KINDS = {"implementation", "simplify"}
EFFORT_SUFFIXES = ("-low", "-medium", "-high", "-xhigh", "-max")
KIND_ALLOW_COMMANDS = {
    "review": [
        "command(git status*)", "command(git diff*)", "command(git log*)",
        "command(git show*)", "command(git rev-parse*)", "command(git ls-files*)",
        "command(git branch --show-current)", "command(git branch -a)", "command(git branch --list)",
        "command(rg *)", "command(ls *)", "command(cat *)",
        "command(head *)", "command(tail *)", "command(wc *)",
    ],
    "verify": [
        "command(git status*)", "command(git diff*)", "command(git rev-parse*)",
        "command(pnpm *)", "command(npm *)", "command(npx *)", "command(node *)",
        "command(python3 *)", "command(pytest *)", "command(cargo *)", "command(go *)",
        "command(docker compose *)", "command(docker ps*)", "command(make *)",
        "command(uv *)", "command(vitest *)",
    ],
    "integrate": [
        "command(git status*)", "command(git rev-parse*)", "command(git diff*)",
        "command(git log*)",
        "command(git branch --show-current)", "command(git branch -a)", "command(git branch --list)",
        "command(git merge --ff-only*)", "command(git cherry-pick*)",
    ],
    "ship": [
        "command(git status*)", "command(git rev-parse*)",
        "command(git branch --show-current)", "command(git branch -a)", "command(git branch --list)",
        "command(git remote*)", "command(git push*)", "command(gh pr create*)",
        "command(gh pr edit*)", "command(gh pr comment*)", "command(gh pr view*)",
        "command(gh pr list*)",
    ],
    "implementation": [
        "command(git status*)", "command(git diff*)", "command(git log*)",
        "command(git rev-parse*)", "command(pnpm *)", "command(npm *)",
        "command(npx *)", "command(node *)", "command(python3 *)", "command(pytest *)",
        "command(cargo *)", "command(go *)", "command(docker compose *)",
    ],
    "simplify": [
        "command(git status*)", "command(git diff*)", "command(git log*)",
        "command(git rev-parse*)", "command(pnpm *)", "command(npm *)",
        "command(npx *)", "command(node *)", "command(python3 *)", "command(pytest *)",
        "command(cargo *)", "command(go *)",
    ],
}

try:
    from . import agy_models, capabilities, usage_ledger
except ImportError:
    import agy_models
    import capabilities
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


def fail(message, code: int = 7):
    print("gemini-worker: " + message, file=sys.stderr)
    raise SystemExit(code)


def resolve_model_effort(model, effort):
    if not effort:
        return model, None
    for suffix in EFFORT_SUFFIXES:
        if model.endswith(suffix):
            return model[:-len(suffix)] + "-" + effort, None
    return model, effort


def git(repo, *args, strip=True):
    proc = subprocess.run(["git", "-C", str(repo), *args], text=True, encoding="utf-8", errors="replace", capture_output=True)
    if proc.returncode:
        fail("git failed: " + proc.stderr.strip())
    return proc.stdout.strip() if strip else proc.stdout.rstrip("\r\n")


def session_settings(kind: str | None) -> str | None:
    rules = KIND_ALLOW_COMMANDS.get(kind or "")
    if not rules:
        return None
    return json.dumps({"permissions": {"allow": rules}}, separators=(",", ":"))


def command(bin_name, prompt, model, schema, mode, effort=None, sandbox=True, kind=None):
    if not model or not model.strip():
        fail("Explicit model ID required (verify with agy models)")
    resolved_model, resolved_effort = resolve_model_effort(model, effort)
    cmd = [bin_name, "-p", prompt, "--model", resolved_model]
    if mode and mode != "default":
        cmd += ["--mode", mode]
    settings_json = session_settings(kind)
    if settings_json:
        cmd += ["--settings", settings_json]
    cmd += ["--output-format", "json", "--json-schema", str(schema)]
    if mode in {"auto", "accept-edits", "default"} and sandbox:
        cmd.append("--sandbox")
    if resolved_effort:
        cmd += ["--effort", resolved_effort]
    return cmd


def _allowed_statuses(kind: str | None) -> set[str]:
    return {"success", "failed"} if kind == "review" else {"success", "blocked", "failed"}


def _extract_response_payload(text: str, required: set[str], kind: str | None = None) -> dict | None:
    if not isinstance(text, str) or not text.strip():
        return None
    allowed_statuses = _allowed_statuses(kind)
    candidates: list[str] = []
    fenced = [match.group(1) for match in re.finditer(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)]
    candidates.extend(reversed(fenced))
    stripped = text.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        candidates.append(stripped)
    for line in reversed(stripped.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            candidates.append(line)
    for raw_candidate in candidates:
        try:
            obj = json.loads(raw_candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and required <= obj.keys() and obj.get("status") in allowed_statuses:
            return obj
    return None


def parse_response(raw, kind, stderr=""):
    try:
        envelope = json.loads(raw)
    except json.JSONDecodeError:
        detail = f" (stderr: {stderr.strip()[-400:]})" if stderr.strip() else ""
        fail("Antigravity did not return JSON" + detail)
    if not isinstance(envelope, dict) or envelope.get("status") != "SUCCESS":
        fail("Antigravity returned unsuccessful result")
    denied = envelope.get("denied_actions")
    if isinstance(denied, list) and denied:
        labels = []
        for item in denied:
            if isinstance(item, dict):
                act = item.get("action") or "unknown"
                disp = item.get("display_name")
                labels.append(f"{act} ({disp})" if disp else str(act))
            else:
                labels.append(str(item))
        hint = f" | stderr: {stderr.strip()[-300:]}" if stderr.strip() else ""
        fail("Antigravity headless mode auto-denied tool(s): " + ", ".join(labels) + hint)
    payload = envelope.get("structured_output")
    required = REQUIRED[kind]
    allowed_statuses = _allowed_statuses(kind)
    if not isinstance(payload, dict) or not required <= payload.keys() or payload.get("status") not in allowed_statuses:
        fallback = _extract_response_payload(envelope.get("response", ""), required, kind=kind)
        if fallback is not None:
            return envelope, fallback
        missing = sorted(required - (set(payload.keys()) if isinstance(payload, dict) else set()))
        snippet = (envelope.get("response") or "").strip()[:200]
        extra = f" | missing={','.join(missing)}"
        if isinstance(payload, dict) and not missing and payload.get("status") not in allowed_statuses:
            extra += f" | invalid_status={payload.get('status')!r}"
        if snippet:
            extra += f" | response={snippet!r}"
        if stderr.strip():
            extra += f" | stderr={stderr.strip()[-300:]}"
        fail("Missing structured result fields" + extra)
    return envelope, payload


def parse_porcelain(text):
    paths = []
    for line in text.splitlines():
        if len(line) < 4:
            continue
        entry = line[3:].split(" -> ")[-1].strip().strip('"')
        if entry:
            paths.append(entry)
    return paths


def changed_paths(repo, base):
    names = set(git(repo, "diff", "--name-only", base, "HEAD").splitlines())
    porcelain = git(repo, "status", "--porcelain", "--untracked-files=all", strip=False)
    names.update(parse_porcelain(porcelain))
    return sorted(p for p in names if p)


def outside_ownership(paths, owned):
    roots = []
    for root in owned:
        clean = root.replace("\\", "/").rstrip("/")
        if clean.endswith("/**"):
            clean = clean[:-3]
        elif clean.endswith("/*"):
            clean = clean[:-2]
        roots.append(clean.rstrip("/"))
    return [p for p in paths if not any(
        p == root or p.startswith(root + "/") for root in roots)]


def is_linked_worktree(repo: Path) -> bool:
    return (repo / ".git").is_file()


def _next_attempt_path(path: Path, suffix: str | None = None) -> Path:
    ext = suffix if suffix is not None else path.suffix
    stem = path.name[:-len(path.suffix)] if path.suffix else path.name
    n = 1
    while True:
        cand = path.parent / f"{stem}.attempt-{n}{ext}"
        if not cand.exists():
            return cand
        n += 1


def _archive_existing(path: Path) -> Path | None:
    if not path.is_file():
        return None
    dst = _next_attempt_path(path)
    shutil.copy2(path, dst)
    return dst


def _write_failure_log(result_path: Path, info: dict) -> Path:
    result_path.parent.mkdir(parents=True, exist_ok=True)
    dst = _next_attempt_path(result_path, suffix=".error.json")
    payload = {**info, "recorded_at": int(time.time())}
    if info.get("sandbox") and info.get("linked_worktree") and info.get("kind") in {"integrate", "ship"}:
        payload["hint"] = (
            "Linked git worktree (.git file points to parent repo) can conflict with --sandbox "
            "on git writes/race builds; re-verify clean tree and retry with --no-sandbox."
        )
    dst.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return dst


def _record_usage(run_dir: Path, dispatch_id: str, kind: str, model: str, effort: str | None,
                  task_kind: str | None, outcome: str, usage: dict) -> None:
    path = run_dir / "usage.json"
    data = usage_ledger.load(path)
    if any(item.get("dispatch_id") == dispatch_id for item in data["items"]):
        usage_ledger.reconcile_state(run_dir)
        return
    item = {
        "dispatch_id": dispatch_id,
        "kind": kind,
        "provider": "gemini",
        "model": model,
        "effort": effort,
        "task_kind": task_kind,
        "outcome": outcome,
        "recorded_at": int(time.time()),
        "estimated": False,
    }
    if isinstance(usage, dict):
        for src, dst in (
            ("input_tokens", "input_tokens"),
            ("prompt_tokens", "input_tokens"),
            ("output_tokens", "output_tokens"),
            ("completion_tokens", "output_tokens"),
            ("cached_input_tokens", "cached_input_tokens"),
            ("total_cost_usd", "reported_cost_usd"),
            ("reported_cost_usd", "reported_cost_usd"),
        ):
            val = usage.get(src)
            if dst not in item and isinstance(val, (int, float)) and val >= 0:
                item[dst] = int(val) if dst.endswith("_tokens") else float(val)
    data["items"].append(item)
    usage_ledger.save(path, data)
    usage_ledger.reconcile_state(run_dir)


def self_test():
    c = command("agy", "test", "gemini-4-neon-medium", Path("/tmp/schema.json"), "auto")
    assert c[:3] == ["agy", "-p", "test"] and "--json-schema" in c and "--sandbox" in c
    assert "--effort" in command("agy", "test", "gemini", Path("/tmp/s.json"), "plan", "high")
    assert resolve_model_effort("gemini-4-neon-medium", "high") == ("gemini-4-neon-high", None)
    assert resolve_model_effort("gemini", "high") == ("gemini", "high")
    assert "--sandbox" not in command("agy", "test", "gemini-4-neon-medium", Path("/tmp/schema.json"), "auto", sandbox=False)
    ship_cmd = command("agy", "ship", "gemini-4-neon-medium", Path("/tmp/schema.json"), "auto", kind="ship")
    assert "--settings" in ship_cmd and "--dangerously-skip-permissions" not in ship_cmd
    ship_settings = json.loads(ship_cmd[ship_cmd.index("--settings") + 1])
    assert "command(gh pr create*)" in ship_settings["permissions"]["allow"]
    assert "command(gh api*)" not in ship_settings["permissions"]["allow"]
    assert not any("merge" in rule for rule in ship_settings["permissions"]["allow"])
    assert "command(git merge --ff-only*)" in KIND_ALLOW_COMMANDS["integrate"]
    assert "command(git merge*)" not in KIND_ALLOW_COMMANDS["integrate"]
    assert "command(find *)" not in KIND_ALLOW_COMMANDS["review"]
    for branch_kind in ("review", "integrate", "ship"):
        assert "command(git branch*)" not in KIND_ALLOW_COMMANDS[branch_kind], branch_kind
        assert "command(git branch --show-current)" in KIND_ALLOW_COMMANDS[branch_kind], branch_kind
        assert "command(git branch -a)" in KIND_ALLOW_COMMANDS[branch_kind], branch_kind
        assert "command(git branch --list)" in KIND_ALLOW_COMMANDS[branch_kind], branch_kind
    assert parse_porcelain(" M [core]/ui/src/App.svelte\n?? [core]/ui/new.ts") == ["[core]/ui/src/App.svelte", "[core]/ui/new.ts"]
    assert outside_ownership(["[core]/ui/src/App.svelte"], ["[core]/ui/**"]) == []
    payload = {k: [] for k in REQUIRED["review"]}
    payload["status"] = "success"
    payload["summary"] = "ok"
    assert parse_response(json.dumps({"status":"SUCCESS","structured_output":payload}), "review")[1] == payload
    assert parse_response(json.dumps({"status":"SUCCESS","response":json.dumps(payload)}), "review")[1] == payload
    first_block = {**payload, "summary": "quoted example"}
    second_block = {**payload, "summary": "final answer"}
    multi_fenced = f"Example:\n```json\n{json.dumps(first_block)}\n```\nFinal:\n```json\n{json.dumps(second_block)}\n```"
    assert parse_response(json.dumps({"status":"SUCCESS","response":multi_fenced}), "review")[1] == second_block
    bad_status_payload = {**payload, "status": "bogus"}
    try:
        parse_response(json.dumps({"status":"SUCCESS","response":f"```json\n{json.dumps(bad_status_payload)}\n```"}), "review")
    except SystemExit:
        pass
    else:
        raise AssertionError("Accepted invalid status enum in fallback")
    try:
        parse_response(json.dumps({"status":"SUCCESS","response":"","denied_actions":[{"action":"command","display_name":"Bash"}]}), "review")
    except SystemExit:
        pass
    else:
        raise AssertionError("Accepted denied_actions envelope")
    try:
        parse_response(json.dumps({"status":"ERROR"}), "review")
    except SystemExit:
        pass
    else:
        raise AssertionError("Accepted failed execution")
    assert outside_ownership(["src/a.py", "docs/readme.md"], ["src"]) == ["docs/readme.md"]
    assert "verify" in READONLY_KINDS and "simplify" in OWNED_REQUIRED_KINDS
    with tempfile.TemporaryDirectory() as td:
        tdir = Path(td)
        wt = tdir / "wt"
        wt.mkdir()
        (wt / ".git").write_text("gitdir: /tmp/parent/.git/worktrees/wt\n", encoding="utf-8")
        assert is_linked_worktree(wt)
        res = tdir / "result.json"
        res.write_text('{"status":"failed"}\n', encoding="utf-8")
        archived = _archive_existing(res)
        assert archived and archived.name == "result.attempt-1.json"
        err_log = _write_failure_log(res, {
            "reason": "sandbox blocked", "returncode": 1, "kind": "integrate",
            "model": "gemini-4-hydrogen-low", "sandbox": True, "linked_worktree": True,
        })
        err_data = json.loads(err_log.read_text(encoding="utf-8"))
        assert err_log.name == "result.attempt-1.error.json" and "--no-sandbox" in err_data.get("hint", "")
        rd = tdir / "run"
        usage_ledger.save(rd / "state.json", {"budgets": {"max_gemini_dispatches": 5}, "usage": {"gemini_dispatches": 0, "worker_dispatches": 0, "review_dispatches": 0}})
        _record_usage(rd, "d1", "implementation", "gemini-4-neon-medium", None, "backend", "success", {"input_tokens": 10, "output_tokens": 5})
        st = json.loads((rd / "state.json").read_text(encoding="utf-8"))
        assert st["usage"]["gemini_dispatches"] == 1 and st["usage"]["worker_dispatches"] == 1
    print("PASS: gemini-worker self-test")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--worktree", type=Path)
    ap.add_argument("--prompt", type=Path)
    ap.add_argument("--result", type=Path)
    ap.add_argument("--meta", type=Path)
    ap.add_argument("--kind", choices=tuple(REQUIRED), default="implementation")
    ap.add_argument("--model")
    ap.add_argument("--model-tier", choices=["economy", "standard", "deep", "frontier"],
                    help="Resolve concrete Gemini model ID from .gearbox/config.md when --model is omitted.")
    ap.add_argument("--cwd", type=Path, help="Repository root containing .gearbox/config.md.")
    ap.add_argument("--config", type=Path)
    ap.add_argument("--effort", choices=["low","medium","high","xhigh","max"])
    ap.add_argument("--agy-bin", default=None)
    ap.add_argument("--owned-path", action="append", default=[])
    ap.add_argument("--required-capability", action="append", default=[])
    ap.add_argument("--capability-proof", type=Path, help="Live capability proof JSON verified before launching MCP-dependent workers.")
    ap.add_argument("--commit-message", help="Create a scoped local git commit in the isolated worktree after ownership verification.")
    ap.add_argument("--run-dir", type=Path, help="Optional Gearbox run directory for recording usage.json.")
    ap.add_argument("--dispatch-id", help="Optional dispatch identifier for usage.json.")
    ap.add_argument("--task-kind", help="Optional task kind metadata for usage.json.")
    ap.add_argument("--no-sandbox", action="store_true", help="Disable agy --sandbox when Windows terminal sandbox blocks shell/Docker tests; isolated worktree and owned-path checks still apply.")
    ap.add_argument("--allow-over-budget", action="store_true", help="Allow dispatch even if state.json dispatch budgets are exhausted.")
    ap.add_argument("--mode", choices=["auto", "accept-edits", "plan", "default"], default=None)
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        self_test()
        return
    if not all([args.worktree, args.prompt, args.result]):
        ap.error("worktree, prompt and result are required")
    repo = args.worktree.resolve()
    if not repo.is_dir() or not args.prompt.is_file():
        fail("Missing worktree/prompt")

    cfg = agy_models.resolve_config(args.cwd or repo, args.config)
    model = args.model or (cfg["gemini_models"][args.model_tier] if args.model_tier else None)
    if not model:
        ap.error("either --model or --model-tier is required")
    agy_bin = args.agy_bin or cfg["gemini_bin"] or "agy"
    if not shutil.which(agy_bin):
        fail("Antigravity CLI missing or not authenticated")
    if args.kind in OWNED_REQUIRED_KINDS and not args.owned_path:
        fail("Explicit owned paths required")
    if args.required_capability:
        inv_entries = capabilities.run_gemini_mcp_inventory(repo)
        live = capabilities.verify_live_proof(args.capability_proof, args.required_capability, inv_entries)
        if not live["ok"]:
            fail(live["reason"] or "CAPABILITY_BLOCKED: required capabilities not live-verified")

    if args.run_dir and not args.allow_over_budget and (args.run_dir / "state.json").is_file():
        bcheck = usage_ledger.check_dispatch_budget(args.run_dir, provider="gemini", kind=args.kind)
        if not bcheck["allowed"]:
            fail("BUDGET_EXCEEDED: " + "; ".join(bcheck["reasons"]))

    base = git(repo, "rev-parse", "HEAD")
    if git(repo, "status", "--porcelain"):
        fail("Worker worktree must be clean before execution")
    schema = SCHEMAS[args.kind]
    prompt = args.prompt.read_text(encoding="utf-8")
    is_readonly = args.kind in READONLY_KINDS
    mode = args.mode or ("default" if is_readonly else "auto")
    sandbox = (not args.no_sandbox) and (not is_readonly)
    linked_wt = is_linked_worktree(repo)
    resolved_model, _ = resolve_model_effort(model, args.effort)
    cmd = command(agy_bin, prompt, model, schema, mode, args.effort, sandbox=sandbox, kind=args.kind)
    worker_env = {**os.environ, "GEARBOX_WORKER_KIND": args.kind}
    started = time.time()
    proc = subprocess.run(cmd, cwd=repo, env=worker_env, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace")
    elapsed = round(time.time() - started, 3)
    if proc.returncode:
        quota_hit = is_quota_error(proc.stderr, proc.stdout)
        err_path = _write_failure_log(args.result, {
            "reason": "QUOTA_EXHAUSTED" if quota_hit else f"Antigravity exited {proc.returncode}",
            "quota_exhausted": quota_hit,
            "returncode": proc.returncode,
            "kind": args.kind,
            "model": resolved_model,
            "sandbox": sandbox,
            "linked_worktree": linked_wt,
            "duration_seconds": elapsed,
            "stderr_tail": proc.stderr[-2000:],
            "stdout_tail": proc.stdout[-1000:],
        })
        if quota_hit:
            fail(f"QUOTA_EXHAUSTED: Gemini/Antigravity quota or rate limit reached [log: {err_path}]: " + (proc.stderr or proc.stdout)[-600:], code=EXIT_QUOTA)
        hint = " (linked worktree + --sandbox; consider --no-sandbox)" if (sandbox and linked_wt and args.kind in {"integrate", "ship"}) else ""
        fail(f"Antigravity exited {proc.returncode}{hint} [log: {err_path}]: " + proc.stderr[-800:])
    try:
        envelope, payload = parse_response(proc.stdout, args.kind, stderr=proc.stderr)
    except SystemExit:
        quota_hit = is_quota_error(proc.stderr, proc.stdout)
        err_path = _write_failure_log(args.result, {
            "reason": "QUOTA_EXHAUSTED" if quota_hit else "parse_response failed",
            "quota_exhausted": quota_hit,
            "returncode": proc.returncode,
            "kind": args.kind,
            "model": resolved_model,
            "sandbox": sandbox,
            "linked_worktree": linked_wt,
            "duration_seconds": elapsed,
            "stderr_tail": proc.stderr[-2000:],
            "stdout_tail": proc.stdout[-2000:],
        })
        if quota_hit:
            fail(f"QUOTA_EXHAUSTED: Gemini/Antigravity quota or rate limit reached [log: {err_path}]", code=EXIT_QUOTA)
        raise
    paths = changed_paths(repo, base)
    if is_readonly and paths:
        _write_failure_log(args.result, {
            "reason": f"{args.kind} attempted to mutate the worktree",
            "changed_paths": paths,
            "kind": args.kind,
            "model": resolved_model,
            "sandbox": sandbox,
            "linked_worktree": linked_wt,
            "duration_seconds": elapsed,
        })
        fail(f"{args.kind} attempted to mutate the worktree")
    violating = outside_ownership(paths, args.owned_path) if args.owned_path else []
    if violating:
        _write_failure_log(args.result, {
            "reason": "Ownership violations",
            "ownership_violations": violating,
            "kind": args.kind,
            "model": resolved_model,
            "sandbox": sandbox,
            "linked_worktree": linked_wt,
            "duration_seconds": elapsed,
        })
        fail("Ownership violations: " + ", ".join(violating))

    if args.commit_message and not is_readonly and payload.get("status") != "failed":
        porcelain = git(repo, "status", "--porcelain", "--untracked-files=all", strip=False)
        dirty = parse_porcelain(porcelain)
        if dirty:
            git(repo, "add", "--", *dirty)
            git(repo, "commit", "-m", args.commit_message)
        payload["integration_base_sha"] = base
        payload["head_sha"] = git(repo, "rev-parse", "HEAD")
        payload["changed_files"] = paths

    args.result.parent.mkdir(parents=True, exist_ok=True)
    _archive_existing(args.result)
    args.result.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    metadata = args.meta or args.result.with_suffix(".meta.json")
    metadata.parent.mkdir(parents=True, exist_ok=True)
    _archive_existing(metadata)
    metadata.write_text(json.dumps({
        "provider": "gemini", "kind": args.kind, "model": model, "resolved_model": resolved_model,
        "effort": args.effort, "mode": mode, "sandbox": sandbox, "linked_worktree": linked_wt, "base_sha": base,
        "head_sha": git(repo, "rev-parse", "HEAD"),
        "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
        "result_sha256": hashlib.sha256(args.result.read_bytes()).hexdigest(),
        "usage": envelope.get("usage", {}), "duration_seconds": elapsed,
        "changed_paths": paths, "ownership_violations": violating,
        "required_capabilities": args.required_capability,
        "review_isolation": "readonly-guard-plus-clean-tree-gate" if is_readonly else "not-applicable",
    }, indent=2) + "\n", encoding="utf-8")
    if payload.get("status") == "failed":
        _write_failure_log(args.result, {
            "reason": "worker returned status=failed",
            "summary": payload.get("summary", ""),
            "risks": payload.get("risks", []),
            "kind": args.kind,
            "model": resolved_model,
            "sandbox": sandbox,
            "linked_worktree": linked_wt,
            "duration_seconds": elapsed,
            "stderr_tail": proc.stderr[-2000:],
        })
    if args.run_dir:
        did = args.dispatch_id or f"gemini-{args.kind}-{int(started)}"
        outcome = "success" if payload.get("status") in {"success", "approved"} else "failure"
        _record_usage(args.run_dir, did, args.kind, resolved_model, args.effort, args.task_kind, outcome, envelope.get("usage", {}))
    print(json.dumps(payload, indent=2))


if __name__ == "__main__":
    main()
