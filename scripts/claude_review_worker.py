#!/usr/bin/env python3
"""Read-only Claude Code review/research worker for Gemini-orchestrated Gearbox."""
from __future__ import annotations
import argparse
import hashlib
import json
import shutil
import subprocess
import sys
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

try:
    from . import agy_models, usage_ledger
except ImportError:
    import agy_models
    import usage_ledger


def fail(reason):
    print("claude-review-worker: " + reason, file=sys.stderr)
    raise SystemExit(7)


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


def build_command(binary, prompt, model, schema):
    if not model:
        fail("Explicit Claude model required")
    return [binary, "-p", prompt, "--model", model,
            "--no-session-persistence", "--output-format", "json",
            "--permission-mode", "plan", "--tools", "Read,Glob,Grep",
            "--max-turns", "8", "--json-schema", load_claude_schema(schema)]


def parse(raw, role="review"):
    try:
        envelope = json.loads(raw)
    except ValueError:
        fail("Claude did not return a JSON envelope")
    if not isinstance(envelope, dict) or envelope.get("is_error") is True:
        fail("Claude returned an error")
    data = envelope.get("structured_output")
    required = REQUIRED_BY_ROLE[role]
    if not isinstance(data, dict) or not required <= data.keys():
        fail(f"Missing structured {role} fields")
    return envelope, data


def _record_usage(run_dir: Path, dispatch_id: str, role: str, model: str, task_kind: str | None,
                  outcome: str, envelope: dict) -> None:
    path = run_dir / "usage.json"
    data = usage_ledger.load(path)
    if any(item.get("dispatch_id") == dispatch_id for item in data["items"]):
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


def self_test():
    for role, schema_path in SCHEMAS.items():
        command = build_command("claude", "Review code", "sonnet", schema_path)
        assert "--permission-mode" in command and "plan" in command
        assert "--no-session-persistence" in command and "--tools" in command
        schema_arg = command[command.index("--json-schema") + 1]
        assert "\n" not in schema_arg and "\r" not in schema_arg
        parsed = json.loads(schema_arg)
        assert "$schema" not in parsed
        assert parsed.get("type") == "object"
        assert "required" in parsed and set(parsed["required"]) == REQUIRED_BY_ROLE[role]
    payload = {k: [] for k in REQUIRED_BY_ROLE["review"]}
    assert parse(json.dumps({"structured_output": payload}), "review")[1] == payload
    dir_payload = {k: [] for k in REQUIRED_BY_ROLE["director"]}
    assert parse(json.dumps({"structured_output": dir_payload}), "director")[1] == dir_payload
    try:
        parse('{"is_error":true}')
    except SystemExit:
        pass
    else:
        raise AssertionError("Accepted Claude error")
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
    p.add_argument("--cwd", type=Path)
    p.add_argument("--config", type=Path)
    p.add_argument("--run-dir", type=Path)
    p.add_argument("--dispatch-id")
    p.add_argument("--task-kind")
    p.add_argument("--claude-bin", default="claude")
    p.add_argument("--self-test", action="store_true")
    args = p.parse_args()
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
    model = args.model or cfg["claude_models"][args.model_tier or default_tier]
    schema = SCHEMAS[args.role]

    base = git(repo, "rev-parse", "HEAD")
    if git(repo, "status", "--porcelain"):
        fail("Review worktree must start clean")
    prompt = args.prompt.read_text(encoding="utf-8")
    started = time.time()
    proc = subprocess.run(build_command(args.claude_bin, prompt, model, schema),
                          cwd=repo, capture_output=True, text=True)
    if proc.returncode:
        fail("Claude failed: " + proc.stderr[-800:])
    envelope, data = parse(proc.stdout, args.role)
    if git(repo, "rev-parse", "HEAD") != base or git(repo, "status", "--porcelain"):
        fail("Read-only Claude review changed worktree")
    args.result.parent.mkdir(parents=True, exist_ok=True)
    args.result.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    meta = args.meta or args.result.with_suffix(".meta.json")
    meta.parent.mkdir(parents=True, exist_ok=True)
    meta.write_text(json.dumps({
        "provider": "claude", "role": args.role, "model": model, "isolation": "fresh-print-plan-readonly",
        "base_sha": base, "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
        "duration_seconds": round(time.time() - started, 3),
        "total_cost_usd": envelope.get("total_cost_usd"),
        "usage": envelope.get("usage", {}),
    }, indent=2) + "\n", encoding="utf-8")
    if args.run_dir:
        did = args.dispatch_id or f"claude-{args.role}-{int(started)}"
        outcome = "success" if data.get("status") in {"success", "approved"} else "failure"
        _record_usage(args.run_dir, did, args.role, model, args.task_kind, outcome, envelope)
    print(json.dumps(data, indent=2))


if __name__ == "__main__":
    main()
