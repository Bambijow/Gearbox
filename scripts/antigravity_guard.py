#!/usr/bin/env python3
"""Antigravity PreToolUse adapter; Claude hook protocol is different."""
from __future__ import annotations
import argparse
import hashlib
import json
import os
import re
import shlex
import sys
import tempfile
from pathlib import Path

FRONT = {"issue", "loop", "flow", "brainstorm", "resume", "continue-pr", "autopilot", "reverse"}
MUTATIONS = {"write_to_file", "replace_file_content", "multi_replace_file_content", "Write", "Edit", "NotebookEdit"}
READ = {"pwd", "ls", "rg", "grep", "head", "tail", "cat", "wc", "stat", "realpath", "find"}
SCRIPTS = {
    "agy_models.py", "antigravity_guard.py", "api_reconstruct.py", "autopilot.py",
    "capabilities.py", "change_surface.py", "child_jobs.py", "claude_review_worker.py",
    "cochange_diagnostic.py", "context_compiler.py", "contract_challenge.py",
    "coverage_matrix.py", "decision_trace.py", "evidence.py", "evidence_deps.py",
    "experience_bundle.py", "final_review_router.py", "finding_registry.py",
    "frontier_scheduler.py", "game_asset_router.py", "gate_result.py",
    "gemini_claude_router.py", "gemini_worker.py", "inspect_run.py",
    "investigation_plan.py", "invocation_fingerprint.py", "issue_preflight.py",
    "migrate_legacy.py", "model_router.py", "orchestrator_guard.py", "plan_guard.py",
    "pr_body_guard.py", "pr_report_guard.py", "precompute.py", "probe_plan.py",
    "product_quality_router.py", "quality_depth.py", "quality_plan.py",
    "readonly_pack.py", "reconstruction.py", "redact.py", "repair_findings.py",
    "repo_facts_cache.py", "result_cache.py", "retro_bundle.py", "review_plan.py",
    "review_router.py", "route_task.py", "routing_advisor.py", "run_state.py",
    "seo_check.py", "solution_refs.py", "solutions_audit.py", "solutions_index.py",
    "test_impact.py", "usage_ledger.py", "verification_plan.py",
    "video_model_router.py", "web_design_router.py", "worktree_manager.py",
}
SAFE_GH_PAIRS = {
    ("issue", "view"), ("issue", "list"), ("issue", "create"),
    ("pr", "view"), ("pr", "checks"), ("pr", "diff"), ("pr", "list"),
    ("run", "view"), ("run", "list"), ("auth", "status"),
}


def _workspace_roots(event):
    roots = event.get("workspacePaths") or []
    out = []
    if isinstance(roots, list):
        for item in roots:
            if isinstance(item, str) and item.strip():
                out.append(Path(item).resolve())
    cwd = event.get("cwd")
    if not out and isinstance(cwd, str) and cwd.strip():
        out.append(Path(cwd).resolve())
    return out


def marker(event):
    roots = _workspace_roots(event)
    sid = event.get("conversationId") or event.get("session_id")
    if not roots or not isinstance(sid, str) or not sid:
        return None
    digest = hashlib.sha256((str(roots[0]) + "\n" + sid).encode()).hexdigest()
    return Path(tempfile.gettempdir()) / "gearbox-antigravity" / (digest + ".json")


def front_door(event):
    prompt = event.get("lastUserInput", "") or event.get("command_name", "")
    if not isinstance(prompt, str):
        return None
    match = re.match(r"^\s*/?(?:gearbox[:./-])?([a-z][a-z-]+)\b", prompt)
    if not match:
        return None
    # Require explicit leading slash for free-form lastUserInput to avoid false positives.
    if event.get("lastUserInput") and not re.match(r"^\s*/", prompt):
        return None
    return match.group(1)


def _load_simple_config(root: Path) -> dict[str, str]:
    cfg = root / ".gearbox" / "config.md"
    if not cfg.is_file():
        return {}
    out: dict[str, str] = {}
    text = cfg.read_text(encoding="utf-8", errors="replace")
    if not text.startswith("---"):
        return out
    parts = text.split("---", 2)
    if len(parts) < 3:
        return out
    for line in parts[1].splitlines():
        if not line or line[0].isspace() or ":" not in line:
            continue
        key, val = line.split(":", 1)
        val = val.strip().strip('"').strip("'")
        if key.strip() in {"specs_dir", "plans_dir"} and val:
            out[key.strip()] = val
    return out


def _allowed_write_roots(roots: list[Path]) -> list[Path]:
    allowed: list[Path] = []
    for root in roots:
        cfg = _load_simple_config(root)
        allowed.append((root / ".gearbox" / "runs").resolve())
        allowed.append((root / cfg.get("specs_dir", "docs/engineering/specs")).resolve())
        allowed.append((root / cfg.get("plans_dir", "docs/engineering/plans")).resolve())
    return allowed


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def edit_allowed(event, args) -> tuple[bool, str]:
    if not isinstance(args, dict):
        return False, "Missing file target for main-thread write"
    raw = (
        args.get("TargetFile")
        or args.get("AbsolutePath")
        or args.get("file_path")
        or args.get("path")
    )
    if not isinstance(raw, str) or not raw.strip():
        return False, "Missing file target for main-thread write"
    roots = _workspace_roots(event)
    if not roots:
        return False, "No workspace root available to validate write target"
    target = Path(raw)
    if not target.is_absolute():
        target = roots[0] / target
    resolved = target.resolve()
    for allowed_root in _allowed_write_roots(roots):
        if _inside(resolved, allowed_root):
            return True, "Orchestration artifact/spec/plan write allowed"
    return False, f"Delegate product edits to a worker: {resolved}"


def _safe_git(argv: list[str]) -> bool:
    offset = 3 if len(argv) > 3 and argv[1] == "-C" else 1
    if len(argv) <= offset:
        return False
    sub = argv[offset]
    rest = argv[offset + 1:]
    if sub in {"status", "diff", "show", "log", "rev-parse", "ls-files", "merge-base", "cat-file", "diff-tree", "check-ignore", "name-rev"}:
        return True
    if sub == "remote":
        return rest in (["-v"], ["get-url", "origin"]) or (len(rest) >= 2 and rest[0] == "get-url")
    if sub == "branch":
        return rest == ["--show-current"]
    if sub == "worktree":
        return bool(rest) and rest[0] == "list"
    return False


def _python_script_arg(argv: list[str]) -> str | None:
    exe = Path(argv[0].strip('"\'').replace("\\", "/")).name.lower()
    if exe not in {"python", "python3", "python.exe", "python3.exe", "py", "py.exe"} or len(argv) <= 1:
        return None
    idx = 1
    if exe in {"py", "py.exe"} and re.fullmatch(r"-3(?:\.\d+(?:-(?:32|64))?)?", argv[1].strip('"\'')):
        if len(argv) <= 2:
            return None
        idx = 2
    raw = argv[idx].strip('"\'')
    if '"' in raw or "'" in raw:
        return None
    return re.sub(r"/+", "/", raw.replace("\\", "/"))


def shell_allowed(command):
    if not isinstance(command, str) or not command.strip():
        return False
    if any(c in command for c in ("\n", "\r", ";", "|", "&", "^", "<", ">", chr(96))) or "$(" in command:
        return False
    try:
        argv = shlex.split(command, posix=os.name != "nt")
    except ValueError:
        return False
    if not argv:
        return False
    exe = Path(argv[0].strip('"\'').replace("\\", "/")).name.lower()
    if exe in READ:
        if exe == "find" and any(
            tok.replace('"', "").replace("'", "") in {"-delete", "-exec", "-execdir", "-ok", "-okdir"}
            for tok in argv[1:]
        ):
            return False
        return True
    if exe in {"git", "git.exe"}:
        return _safe_git(argv)
    if exe in {"gh", "gh.exe"}:
        return len(argv) >= 3 and (argv[1], argv[2]) in SAFE_GH_PAIRS
    if exe in {"agy", "agy.exe", "agy.cmd"}:
        return len(argv) == 2 and argv[1] == "models"
    script = _python_script_arg(argv)
    if script is not None:
        parts = script.split("/")
        if ".." in parts or ".gearbox" in parts:
            return False
        return (
            ("/scripts/" in script or script.startswith("scripts/"))
            and Path(script).parent.name == "scripts"
            and Path(script).name in SCRIPTS
        )
    return False


def _script_in_writable_roots(command: str, event, args) -> bool:
    roots = _workspace_roots(event)
    if not roots:
        return False
    try:
        argv = shlex.split(command, posix=os.name != "nt")
    except ValueError:
        return False
    if not argv:
        return False
    script = _python_script_arg(argv)
    if script is None:
        return False
    write_roots = _allowed_write_roots(roots)
    candidates: list[Path] = []
    if script.startswith("~/"):
        candidates.append((Path.home() / script[2:]).resolve())
    elif script.startswith("$HOME/"):
        candidates.append((Path.home() / script[len("$HOME/"):]).resolve())
    elif script.upper().startswith("%USERPROFILE%/"):
        candidates.append((Path.home() / script[len("%USERPROFILE%/"):]).resolve())
    elif re.match(r"^[A-Za-z]:/", script):
        if os.name == "nt":
            candidates.append(Path(script).resolve())
    elif Path(script).is_absolute():
        candidates.append(Path(script).resolve())
    else:
        for root in roots:
            candidates.append((root / script).resolve())
        raw_cwd = args.get("Cwd") if isinstance(args, dict) else None
        if isinstance(raw_cwd, str) and raw_cwd.strip():
            cmd_cwd = Path(raw_cwd.strip())
            if not cmd_cwd.is_absolute():
                cmd_cwd = roots[0] / cmd_cwd
            candidates.append((cmd_cwd / script).resolve())
    return any(_inside(candidate, wr) for candidate in candidates for wr in write_roots)


def evaluate(event, active):
    if not active:
        return {"decision": "allow", "reason": "No active Gearbox guarded run"}
    if event.get("agent_id") or event.get("subagentId") or event.get("isSubagent"):
        return {"decision": "allow", "reason": "Subagent execution is outside main control-plane write ban"}
    call = event.get("toolCall") or {}
    name = call.get("name")
    args = call.get("args") or {}
    if name in MUTATIONS:
        ok, reason = edit_allowed(event, args)
        return {"decision": "allow" if ok else "deny", "reason": reason}
    if name in {"run_command", "Bash"}:
        cmd = args.get("CommandLine") if isinstance(args, dict) else ""
        if not cmd and isinstance(args, dict):
            cmd = args.get("command", "")
        if not shell_allowed(cmd):
            return {"decision": "deny", "reason": "Orchestrator shell command is not approved"}
        if _script_in_writable_roots(cmd, event, args):
            return {
                "decision": "deny",
                "reason": "Orchestrator cannot execute scripts from writable spec/plan/run directories",
            }
    return {"decision": "allow", "reason": "Allowed by Gearbox"}


def run(mode, event):
    path = marker(event)
    if mode == "activate":
        cmd = front_door(event)
        if path and cmd in FRONT:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"command": cmd}), encoding="utf-8")
        return {}
    if mode == "deactivate":
        if path:
            path.unlink(missing_ok=True)
        return {}
    if mode == "check":
        return evaluate(event, bool(path and path.exists()))
    raise ValueError("invalid mode")


def self_test():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        event = {"conversationId": "s", "workspacePaths": [str(root)], "lastUserInput": "/gearbox:issue 7"}
        assert front_door(event) == "issue"
        assert front_door({"lastUserInput": "issue 7"}) is None
        assert shell_allowed("git status")
        assert shell_allowed("git worktree list")
        assert shell_allowed("gh issue view 7 --json title,body")
        assert shell_allowed("agy models")
        assert shell_allowed("python3 /plugin/scripts/gemini_worker.py --self-test")
        assert shell_allowed("python3 /plugin/scripts/model_router.py --self-test")
        assert shell_allowed("python3 /plugin/scripts/autopilot.py queue owner/repo")
        assert shell_allowed("python /plugin/scripts/autopilot.py run owner/repo --resume-issue 2 --answer pk-cooldown=between-steps")
        assert shell_allowed('python "C:\\Users\\bambi\\.gemini\\config\\plugins\\gearbox\\scripts\\agy_models.py" discover')
        assert shell_allowed('python3 "$HOME/.gemini/config/plugins/gearbox/scripts/agy_models.py" discover')
        assert shell_allowed("py -3 scripts/agy_models.py discover")
        assert shell_allowed('py.exe -3.15-64 "C:\\Users\\bambi\\.gemini\\config\\plugins\\gearbox\\scripts\\agy_models.py" discover')
        assert shell_allowed("python3 scripts/agy_models.py discover")
        assert shell_allowed("python3 .agents/plugins/gearbox/scripts/agy_models.py discover")
        for command in (
            "git add .",
            "rm -rf .",
            "python3 foo.py",
            "py -3",
            "py -3 foo.py",
            "py -3 -c 'import os'",
            "python3 scripts/../../evil/agy_models.py",
            "python3 scripts/../../evil/scripts/agy_models.py",
            'python3 scripts/".."/".."/evil/scripts/agy_models.py',
            "python3 .gearbox/runs/r1/scripts/agy_models.py",
            "git status & rm -rf src",
            "git status && touch a",
            "agy -p hi",
            "find . -delete",
            'find . "-delete"',
            "find . -^delete",
        ):
            assert not shell_allowed(command), command
        # Product write denied
        event["toolCall"] = {"name": "write_to_file", "args": {"TargetFile": str(root / "src/x.lua")}}
        assert evaluate(event, True)["decision"] == "deny"
        assert evaluate(event, False)["decision"] == "allow"
        # Orchestration writes allowed (.gearbox/runs, specs, plans)
        event["toolCall"] = {"name": "write_to_file", "args": {"TargetFile": str(root / ".gearbox/runs/issue-7/dag.yaml")}}
        assert evaluate(event, True)["decision"] == "allow"
        event["toolCall"] = {"name": "write_to_file", "args": {"TargetFile": str(root / "docs/engineering/specs/s.md")}}
        assert evaluate(event, True)["decision"] == "allow"
        # Write-then-exec inside writable spec/plan/run roots denied
        event["toolCall"] = {"name": "run_command", "args": {"CommandLine": "python3 docs/engineering/specs/scripts/agy_models.py discover"}}
        res_spec_exec = evaluate(event, True)
        assert res_spec_exec["decision"] == "deny", res_spec_exec
        assert "writable spec/plan/run" in res_spec_exec["reason"], res_spec_exec
        # Path traversal denied
        event["toolCall"] = {"name": "write_to_file", "args": {"TargetFile": str(root / ".gearbox/runs/../../../src/x.lua")}}
        assert evaluate(event, True)["decision"] == "deny"
        # Subagent allowed
        sub_event = {**event, "isSubagent": True, "toolCall": {"name": "write_to_file", "args": {"TargetFile": str(root / "src/x.lua")}}}
        assert evaluate(sub_event, True)["decision"] == "allow"
        event["toolCall"] = {"name": "run_command", "args": {"CommandLine": "rm -rf src"}}
        assert evaluate(event, True)["decision"] == "deny"
    print("PASS: antigravity guard self-test")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("mode", choices=["activate", "check", "deactivate", "self-test"])
    mode = p.parse_args().mode
    if mode == "self-test":
        self_test()
        return
    try:
        event = json.load(sys.stdin)
        output = run(mode, event if isinstance(event, dict) else {})
    except (ValueError, OSError, json.JSONDecodeError):
        output = {"decision": "deny", "reason": "Malformed hook input"} if mode == "check" else {}
    print(json.dumps(output))

if __name__ == "__main__":
    main()
