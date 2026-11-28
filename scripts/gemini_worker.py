#!/usr/bin/env python3
"""Execute one Antigravity headless worker in a dedicated, clean Git worktree."""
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
    "implementation": ROOT / "references/worker-implementation-result.schema.json",
    "review": ROOT / "references/worker-review-result.schema.json",
}
REQUIRED = {
    "implementation": {"status", "summary", "integration_base_sha", "head_sha",
                       "changed_files", "verification", "risks", "notes"},
    "review": {"status", "summary", "findings", "verification_gaps", "residual_risks"},
}
EFFORT_SUFFIXES = ("-low", "-medium", "-high", "-xhigh", "-max")


def fail(message):
    print("gemini-worker: " + message, file=sys.stderr)
    raise SystemExit(7)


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


def command(bin_name, prompt, model, schema, mode, effort=None, sandbox=True):
    if not model or not model.strip():
        fail("Explicit model ID required (verify with agy models)")
    resolved_model, resolved_effort = resolve_model_effort(model, effort)
    cmd = [bin_name, "-p", prompt, "--model", resolved_model]
    if mode and mode != "default":
        cmd += ["--mode", mode]
    cmd += ["--output-format", "json", "--json-schema", str(schema)]
    if mode in {"auto", "accept-edits", "default"} and sandbox:
        cmd.append("--sandbox")
    if resolved_effort:
        cmd += ["--effort", resolved_effort]
    return cmd


def parse_response(raw, kind):
    try:
        envelope = json.loads(raw)
    except json.JSONDecodeError:
        fail("Antigravity did not return JSON")
    if not isinstance(envelope, dict) or envelope.get("status") != "SUCCESS":
        fail("Antigravity returned unsuccessful result")
    payload = envelope.get("structured_output")
    if not isinstance(payload, dict) or not REQUIRED[kind] <= payload.keys():
        fail("Missing structured result fields")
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


def self_test():
    c = command("agy", "test", "gemini-4-neon-medium", Path("/tmp/schema.json"), "auto")
    assert c[:3] == ["agy", "-p", "test"] and "--json-schema" in c and "--sandbox" in c
    assert "--effort" in command("agy", "test", "gemini", Path("/tmp/s.json"), "plan", "high")
    assert resolve_model_effort("gemini-4-neon-medium", "high") == ("gemini-4-neon-high", None)
    assert resolve_model_effort("gemini", "high") == ("gemini", "high")
    assert "--sandbox" not in command("agy", "test", "gemini-4-neon-medium", Path("/tmp/schema.json"), "auto", sandbox=False)
    assert parse_porcelain(" M [core]/ui/src/App.svelte\n?? [core]/ui/new.ts") == ["[core]/ui/src/App.svelte", "[core]/ui/new.ts"]
    assert outside_ownership(["[core]/ui/src/App.svelte"], ["[core]/ui/**"]) == []
    payload = {k: [] for k in REQUIRED["review"]}
    assert parse_response(json.dumps({"status":"SUCCESS","structured_output":payload}), "review")[1] == payload
    try:
        parse_response(json.dumps({"status":"ERROR"}), "review")
    except SystemExit:
        pass
    else:
        raise AssertionError("Accepted failed execution")
    assert outside_ownership(["src/a.py", "docs/readme.md"], ["src"]) == ["docs/readme.md"]
    print("PASS: gemini-worker self-test")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--worktree", type=Path)
    ap.add_argument("--prompt", type=Path)
    ap.add_argument("--result", type=Path)
    ap.add_argument("--meta", type=Path)
    ap.add_argument("--kind", choices=tuple(REQUIRED), default="implementation")
    ap.add_argument("--model")
    ap.add_argument("--effort", choices=["low","medium","high","xhigh","max"])
    ap.add_argument("--agy-bin", default="agy")
    ap.add_argument("--owned-path", action="append", default=[])
    ap.add_argument("--required-capability", action="append", default=[])
    ap.add_argument("--no-sandbox", action="store_true", help="Disable agy --sandbox when Windows terminal sandbox blocks shell/Docker tests; isolated worktree and owned-path checks still apply.")
    ap.add_argument("--mode", choices=["auto", "accept-edits", "plan", "default"], default=None)
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        self_test()
        return
    if not all([args.worktree, args.prompt, args.result, args.model]):
        ap.error("worktree, prompt, result and model are required")
    repo = args.worktree.resolve()
    if not repo.is_dir() or not args.prompt.is_file():
        fail("Missing worktree/prompt")
    if not shutil.which(args.agy_bin):
        fail("Antigravity CLI missing or not authenticated")
    if args.kind == "implementation" and not args.owned_path:
        fail("Explicit owned paths required")
    if args.required_capability:
        fail("MCP capability preflight not yet implemented for Antigravity workers")
    base = git(repo, "rev-parse", "HEAD")
    if git(repo, "status", "--porcelain"):
        fail("Worker worktree must be clean before execution")
    schema = SCHEMAS[args.kind]
    prompt = args.prompt.read_text(encoding="utf-8")
    mode = args.mode or ("plan" if args.kind == "review" else "auto")
    sandbox = (not args.no_sandbox) and (args.kind != "review")
    resolved_model, _ = resolve_model_effort(args.model, args.effort)
    cmd = command(args.agy_bin, prompt, args.model, schema, mode, args.effort, sandbox=sandbox)
    started = time.time()
    proc = subprocess.run(cmd, cwd=repo, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode:
        fail("Antigravity exited " + str(proc.returncode) + ": " + proc.stderr[-800:])
    envelope, payload = parse_response(proc.stdout, args.kind)
    paths = changed_paths(repo, base)
    if args.kind == "review" and paths:
        fail("Review attempted to mutate the worktree")
    violating = outside_ownership(paths, args.owned_path) if args.kind == "implementation" else []
    if violating:
        fail("Ownership violations: " + ", ".join(violating))
    args.result.parent.mkdir(parents=True, exist_ok=True)
    args.result.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    metadata = args.meta or args.result.with_suffix(".meta.json")
    metadata.parent.mkdir(parents=True, exist_ok=True)
    metadata.write_text(json.dumps({
        "provider":"gemini", "model":args.model, "resolved_model":resolved_model, "effort":args.effort, "mode":mode, "sandbox":sandbox, "base_sha":base,
        "prompt_sha256":hashlib.sha256(prompt.encode()).hexdigest(),
        "result_sha256":hashlib.sha256(args.result.read_bytes()).hexdigest(),
        "usage":envelope.get("usage", {}), "duration_seconds":round(time.time()-started, 3),
        "changed_paths":paths, "review_isolation":"plan-mode-plus-clean-tree-gate" if args.kind == "review" else "not-applicable",
    }, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(payload, indent=2))


if __name__ == "__main__":
    main()
