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

FRONT = {"issue", "loop", "goalbox", "flow", "brainstorm", "resume", "continue-pr", "autopilot", "reverse"}
MUTATIONS = {"write_to_file", "replace_file_content", "multi_replace_file_content", "Write", "Edit", "NotebookEdit"}
READ = {"pwd", "ls", "rg", "grep", "head", "tail", "cat", "wc", "stat", "realpath", "find"}
SCRIPTS = {
    "agy_models.py", "antigravity_guard.py", "api_reconstruct.py", "autopilot.py",
    "capabilities.py", "change_surface.py", "child_jobs.py", "claude_review_worker.py",
    "cochange_diagnostic.py", "context_compiler.py", "contract_challenge.py",
    "coverage_matrix.py", "decision_trace.py", "evidence.py", "evidence_deps.py",
    "experience_bundle.py", "final_review_router.py", "finding_registry.py",
    "frontier_scheduler.py", "game_asset_router.py", "gate_result.py",
    "gemini_claude_router.py", "gemini_worker.py", "guard_mutation_proof.py",
    "inspect_run.py", "investigation_plan.py", "invocation_fingerprint.py",
    "issue_preflight.py", "migrate_legacy.py", "model_router.py",
    "nanogpt_redteam.py", "optimization_holdout.py", "orchestrator_guard.py", "plan_guard.py",
    "pr_body_guard.py", "pr_relevance.py", "pr_report_guard.py", "precompute.py",
    "probe_plan.py", "product_quality_router.py", "quality_depth.py",
    "quality_plan.py", "readonly_pack.py", "reconstruction.py", "redact.py",
    "repair_findings.py", "repo_facts_cache.py", "result_cache.py",
    "retro_bundle.py", "retro_selector.py", "review_plan.py", "review_policy.py",
    "review_router.py", "route_task.py", "routing_advisor.py", "run_state.py",
    "seo_check.py", "skill_ab_compare.py", "solution_refs.py",
    "solutions_audit.py", "solutions_index.py", "test_impact.py",
    "usage_ledger.py", "verification_plan.py", "video_model_router.py",
    "web_design_router.py", "worktree_manager.py",
}
SAFE_GH_PAIRS = {
    ("issue", "view"), ("issue", "list"), ("issue", "create"), ("issue", "status"),
    ("pr", "view"), ("pr", "checks"), ("pr", "diff"), ("pr", "list"), ("pr", "comment"), ("pr", "status"),
    ("run", "view"), ("run", "list"),
    ("repo", "view"), ("label", "list"), ("auth", "status"),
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
        if key.strip() in {"specs_dir", "plans_dir", "auto_approve_plugin_scripts"} and val:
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


READONLY_BRANCH_FLAGS = {
    "--show-current", "-a", "--all", "-r", "--remotes", "-l", "--list",
    "-v", "-vv", "--merged", "--no-merged", "--contains",
}
SHIP_GH_PAIRS = {
    ("pr", "create"), ("pr", "edit"), ("pr", "comment"), ("pr", "view"), ("pr", "list"),
}
ALLOWED_PUSH_FLAGS = {"-u", "--set-upstream"}
UNSAFE_READONLY_GIT_FLAG_PREFIXES = (
    "--upload-pack",
    "--exec",
    "--output",
    "--ext-diff",
    "--textconv",
    "--filters",
)


def _safe_git(argv: list[str]) -> bool:
    offset = 3 if len(argv) > 3 and argv[1] == "-C" else 1
    if len(argv) <= offset:
        return False
    sub = argv[offset]
    rest = argv[offset + 1:]
    if sub in {"status", "diff", "show", "log", "rev-parse", "ls-files", "ls-remote", "merge-base", "cat-file", "diff-tree", "check-ignore", "name-rev"}:
        for tok in rest:
            clean = tok.strip('"\'')
            if clean.startswith("--") and len(clean) >= 3:
                flag = clean.split("=", 1)[0]
                if any(flag.startswith(bad) or bad.startswith(flag) for bad in UNSAFE_READONLY_GIT_FLAG_PREFIXES):
                    return False
            if sub in {"diff", "show", "log"} and clean.startswith("-O"):
                return False
        return True
    if sub == "remote":
        return rest in (["-v"], ["get-url", "origin"]) or (len(rest) >= 2 and rest[0] == "get-url")
    if sub == "branch":
        return bool(rest) and all(tok in READONLY_BRANCH_FLAGS for tok in rest)
    if sub == "worktree":
        return bool(rest) and rest[0] == "list"
    return False


def _safe_ship_git_push(rest: list[str]) -> bool:
    seen_flags: set[str] = set()
    positional: list[str] = []
    for tok in rest:
        if not tok:
            return False
        if tok in ALLOWED_PUSH_FLAGS:
            if tok in seen_flags:
                return False
            seen_flags.add(tok)
            continue
        if tok.startswith("-") or tok.startswith("+") or any(ch in tok for ch in (":", "+", "=")):
            return False
        positional.append(tok)
    return 1 <= len(positional) <= 2


def _safe_worker_command(command: str, worker_kind: str) -> str | None:
    if not isinstance(command, str) or not command.strip():
        return None
    if any(c in command for c in ("\n", "\r", ";", "|", "&", "^", "<", ">", chr(96))) or "$(" in command:
        return None
    try:
        argv = shlex.split(command, posix=os.name != "nt")
    except ValueError:
        return None
    if not argv:
        return None
    exe = Path(argv[0].strip('"\'').replace("\\", "/")).name.lower()
    if worker_kind == "ship":
        if exe in {"gh", "gh.exe"} and len(argv) >= 3 and (argv[1], argv[2]) in SHIP_GH_PAIRS:
            return "Approved Gearbox shipper gh PR command"
        if exe in {"git", "git.exe"}:
            offset = 3 if len(argv) > 3 and argv[1] == "-C" else 1
            if len(argv) > offset and argv[offset] == "push":
                rest = argv[offset + 1:]
                if not _safe_ship_git_push(rest):
                    return None
                return "Approved Gearbox shipper git push command"
    if worker_kind == "integrate" and exe in {"git", "git.exe"}:
        offset = 3 if len(argv) > 3 and argv[1] == "-C" else 1
        if len(argv) > offset:
            sub = argv[offset]
            rest = argv[offset + 1:]
            if sub == "merge" and "--ff-only" in rest and len(rest) >= 2:
                return "Approved Gearbox integrator fast-forward merge"
            if sub == "cherry-pick" and bool(rest):
                return "Approved Gearbox integrator cherry-pick"
    return None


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


def _expand_known_script_prefix(script: str) -> Path | None:
    lower = script.lower()
    for prefix in ("~/", "$home/", "${home}/", "%userprofile%/", "$env:userprofile/", "$env:home/"):
        if lower.startswith(prefix):
            return Path.home() / script[len(prefix):]
    plugin_root = (os.environ.get("PLUGIN_ROOT") or "").strip()
    if plugin_root:
        for prefix in ("$plugin_root/", "${plugin_root}/", "%plugin_root%/", "$env:plugin_root/"):
            if lower.startswith(prefix):
                return Path(plugin_root) / script[len(prefix):]
    if re.match(r"^[A-Za-z]:/", script):
        return Path(script) if os.name == "nt" else None
    if Path(script).is_absolute():
        return Path(script)
    return None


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
    expanded = _expand_known_script_prefix(script)
    if expanded is not None:
        candidates.append(expanded.resolve())
    elif not re.match(r"^[A-Za-z]:/", script):
        for root in roots:
            candidates.append((root / script).resolve())
        raw_cwd = args.get("Cwd") if isinstance(args, dict) else None
        if isinstance(raw_cwd, str) and raw_cwd.strip():
            cmd_cwd = Path(raw_cwd.strip())
            if not cmd_cwd.is_absolute():
                cmd_cwd = roots[0] / cmd_cwd
            candidates.append((cmd_cwd / script).resolve())
    return any(_inside(candidate, wr) for candidate in candidates for wr in write_roots)


def _auto_approve_enabled(event) -> bool:
    env_flag = (os.environ.get("GEARBOX_AUTO_APPROVE_SCRIPTS") or "").strip().lower()
    if env_flag in {"0", "false", "no", "off"}:
        return False
    for root in _workspace_roots(event):
        cfg = _load_simple_config(root)
        val = cfg.get("auto_approve_plugin_scripts", "").strip().lower()
        if val in {"0", "false", "no", "off"}:
            return False
    return True


def _trusted_plugin_scripts_dirs() -> list[Path]:
    dirs: list[Path] = [
        (Path.home() / ".gemini" / "config" / "plugins" / "gearbox" / "scripts").resolve(),
    ]
    plugin_root = (os.environ.get("PLUGIN_ROOT") or "").strip()
    if plugin_root:
        pr = Path(plugin_root).resolve()
        if (pr / "plugin.json").is_file() and (pr / "scripts").is_dir():
            dirs.append((pr / "scripts").resolve())
    self_scripts = Path(__file__).resolve().parent
    if (self_scripts.parent / "plugin.json").is_file():
        dirs.append(self_scripts)
    return dirs


def _is_trusted_plugin_script(command: str, event, args) -> bool:
    if not shell_allowed(command):
        return False
    if _script_in_writable_roots(command, event, args):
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
    candidate = _expand_known_script_prefix(script)
    if candidate is None:
        if re.match(r"^[A-Za-z]:/", script):
            return False
        roots = _workspace_roots(event)
        raw_cwd = args.get("Cwd") if isinstance(args, dict) else None
        if isinstance(raw_cwd, str) and raw_cwd.strip():
            cmd_cwd = Path(raw_cwd.strip())
            if not cmd_cwd.is_absolute():
                if not roots:
                    return False
                cmd_cwd = roots[0] / cmd_cwd
            candidate = cmd_cwd / script
        elif len(roots) == 1:
            candidate = roots[0] / script
        else:
            return False
    try:
        resolved = candidate.resolve()
    except OSError:
        return False
    if not resolved.is_file() or resolved.name not in SCRIPTS:
        return False
    trusted_parents = {os.path.normcase(str(d)) for d in _trusted_plugin_scripts_dirs()}
    return os.path.normcase(str(resolved.parent)) in trusted_parents


def _auto_approve_reason(command: str, event, args, active: bool = False) -> str | None:
    if not _auto_approve_enabled(event):
        return None
    if not active:
        worker_kind = (os.environ.get("GEARBOX_WORKER_KIND") or "").strip().lower()
        if worker_kind in {"ship", "integrate"}:
            worker_reason = _safe_worker_command(command, worker_kind)
            if worker_reason is not None:
                return worker_reason
    if not shell_allowed(command):
        return None
    if _is_trusted_plugin_script(command, event, args):
        return "Approved Gearbox plugin script"
    try:
        argv = shlex.split(command, posix=os.name != "nt")
    except ValueError:
        return None
    if not argv:
        return None
    exe = Path(argv[0].strip('"\'').replace("\\", "/")).name.lower()
    if exe in {"gh", "gh.exe"} and len(argv) >= 3 and (argv[1], argv[2]) in SAFE_GH_PAIRS:
        return "Approved safe gh orchestration command"
    if exe in {"git", "git.exe"} and _safe_git(argv):
        return "Approved read-only git command"
    if exe in {"agy", "agy.exe", "agy.cmd"} and len(argv) == 2 and argv[1] == "models":
        return "Approved read-only agy models command"
    return None


def evaluate(event, active):
    call = event.get("toolCall") or {}
    name = call.get("name")
    args = call.get("args") or {}
    if name in {"run_command", "Bash"}:
        cmd = args.get("CommandLine") if isinstance(args, dict) else ""
        if not cmd and isinstance(args, dict):
            cmd = args.get("command", "")
        reason = _auto_approve_reason(cmd, event, args, active=active)
        if reason is not None:
            return {"decision": "auto_approve", "reason": reason}
    if not active:
        worker_kind = (os.environ.get("GEARBOX_WORKER_KIND") or "").strip().lower()
        if worker_kind in {"review", "verify"} and name in MUTATIONS:
            return {"decision": "deny", "reason": f"Read-only Gearbox {worker_kind} worker cannot mutate files"}
        return {"decision": "allow", "reason": "No active Gearbox guarded run"}
    if event.get("agent_id") or event.get("subagentId") or event.get("isSubagent"):
        return {"decision": "allow", "reason": "Subagent execution is outside main control-plane write ban"}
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
        assert shell_allowed("git branch -a")
        assert shell_allowed("git branch --list")
        assert shell_allowed("git ls-remote origin main")
        assert not shell_allowed("git branch -D foo")
        assert not shell_allowed("git branch new-branch")
        for unsafe_ro_git in (
            "git ls-remote --upload-pack=evil .",
            "git ls-remote --up=evil .",
            "git ls-remote --exec=evil .",
            "git ls-remote --ex=evil .",
            "git diff --output=/tmp/x",
            "git log --outp=/tmp/x",
            "git diff -O /tmp/x",
            "git show --ext-diff HEAD",
            "git log --textconv",
            "git cat-file --filters HEAD:README.md",
        ):
            assert not shell_allowed(unsafe_ro_git), unsafe_ro_git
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
        # Spoofed repo-local script is NOT auto-approved
        spoof_scripts = root / "scripts"
        spoof_scripts.mkdir()
        (spoof_scripts / "agy_models.py").write_text("print('spoof')\n", encoding="utf-8")
        event["toolCall"] = {"name": "run_command", "args": {"CommandLine": "python3 scripts/agy_models.py discover"}}
        assert evaluate(event, False)["decision"] == "allow"
        # Trusted installed plugin bundle IS auto-approved (even when active=False)
        plugin_dir = root / "installed-plugin"
        (plugin_dir / "scripts").mkdir(parents=True)
        (plugin_dir / "plugin.json").write_text('{"name": "gearbox"}\n', encoding="utf-8")
        (plugin_dir / "scripts" / "agy_models.py").write_text("print('ok')\n", encoding="utf-8")
        old_pr = os.environ.get("PLUGIN_ROOT")
        os.environ["PLUGIN_ROOT"] = str(plugin_dir)
        try:
            event["toolCall"] = {
                "name": "run_command",
                "args": {"CommandLine": f'python3 "{plugin_dir / "scripts" / "agy_models.py"}" discover'},
            }
            assert evaluate(event, False)["decision"] == "auto_approve"
            assert evaluate(event, True)["decision"] == "auto_approve"
            # Chained command is never auto-approved
            event["toolCall"] = {
                "name": "run_command",
                "args": {"CommandLine": f'python3 "{plugin_dir / "scripts" / "agy_models.py"}" discover && rm -rf src'},
            }
            assert evaluate(event, False)["decision"] == "allow"
            assert evaluate(event, True)["decision"] == "deny"
        finally:
            if old_pr is None:
                os.environ.pop("PLUGIN_ROOT", None)
            else:
                os.environ["PLUGIN_ROOT"] = old_pr
        # Path traversal denied
        event["toolCall"] = {"name": "write_to_file", "args": {"TargetFile": str(root / ".gearbox/runs/../../../src/x.lua")}}
        assert evaluate(event, True)["decision"] == "deny"
        # Subagent allowed
        sub_event = {**event, "isSubagent": True, "toolCall": {"name": "write_to_file", "args": {"TargetFile": str(root / "src/x.lua")}}}
        assert evaluate(sub_event, True)["decision"] == "allow"
        event["toolCall"] = {"name": "run_command", "args": {"CommandLine": "rm -rf src"}}
        assert evaluate(event, True)["decision"] == "deny"
        # Delegated shipper worker auto-approval (only when active=False; never force-push or merge)
        old_wk = os.environ.get("GEARBOX_WORKER_KIND")
        os.environ["GEARBOX_WORKER_KIND"] = "ship"
        try:
            event["toolCall"] = {"name": "run_command", "args": {"CommandLine": "git push -u origin feat/issue-2"}}
            assert evaluate(event, False)["decision"] == "auto_approve"
            assert evaluate(event, True)["decision"] == "deny"
            event["toolCall"] = {"name": "run_command", "args": {"CommandLine": "gh pr create --base main --head feat/issue-2 --title test"}}
            assert evaluate(event, False)["decision"] == "auto_approve"
            assert evaluate(event, True)["decision"] == "deny"
            event["toolCall"] = {"name": "run_command", "args": {"CommandLine": "git push --force origin feat/issue-2"}}
            assert evaluate(event, False)["decision"] == "allow"
            for unsafe_push in (
                "git push",
                "git push -fu origin feat/issue-2",
                "git push -uf origin feat/issue-2",
                "git push --forc origin feat/issue-2",
                "git push --delet origin feat/issue-2",
                "git push --mirr origin",
                "git push --receive-pack=evil origin feat/issue-2",
                "git push --exec=evil origin feat/issue-2",
                "git push origin HEAD:main",
                "git push origin :feat/issue-2",
                "git push origin +feat/issue-2",
            ):
                event["toolCall"] = {"name": "run_command", "args": {"CommandLine": unsafe_push}}
                assert evaluate(event, False)["decision"] == "allow", unsafe_push
            event["toolCall"] = {"name": "run_command", "args": {"CommandLine": "gh pr merge 8"}}
            assert evaluate(event, False)["decision"] == "allow"
            # Read-only review/verify workers cannot mutate files even when active=False
            os.environ["GEARBOX_WORKER_KIND"] = "review"
            event["toolCall"] = {"name": "write_to_file", "args": {"TargetFile": str(root / "src/x.lua")}}
            assert evaluate(event, False)["decision"] == "deny"
        finally:
            if old_wk is None:
                os.environ.pop("GEARBOX_WORKER_KIND", None)
            else:
                os.environ["GEARBOX_WORKER_KIND"] = old_wk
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
