#!/usr/bin/env python3
"""Offline Antigravity manifest, hooks, and bundle contract smoke checks."""
from __future__ import annotations

import argparse
import json
import re
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REQUIRED_NATIVE = (
    "GEMINI.md",
    "rules/AGENTS.md",
    "references/antigravity-runtime.md",
    "scripts/agy_models.py",
    "scripts/gemini_worker.py",
    "scripts/claude_review_worker.py",
    "scripts/gemini_claude_router.py",
    "scripts/antigravity_guard.py",
)
HOOK_EVENT_MODES = {
    "PreInvocation": "activate",
    "PreToolUse": "check",
    "Stop": "deactivate",
}
FORBIDDEN_HOOK_VARS = ("${PLUGIN_ROOT}", "${CLAUDE_PLUGIN_ROOT}", "%PLUGIN_ROOT%")
FORBIDDEN_SHELL_VARS_RE = re.compile(r"\$(?:\{[^}]+\}|[A-Za-z_][A-Za-z0-9_]*)|%[A-Za-z_][A-Za-z0-9_]*%")


def _validate_hook_command(event: str, cmd: str) -> list[str]:
    errors: list[str] = []
    expected_mode = HOOK_EVENT_MODES[event]
    if "./scripts/" in cmd:
        errors.append(f"Relative ./scripts/ hook command breaks outside plugin dir: {event}")
    found_vars = [v for v in FORBIDDEN_HOOK_VARS if v in cmd]
    for match in FORBIDDEN_SHELL_VARS_RE.findall(cmd):
        if match not in found_vars:
            found_vars.append(match)
    if found_vars:
        errors.append(f"Hook {event} contains unexpanded shell variable syntax: {', '.join(found_vars)}")
    if "scripts/antigravity_guard.py" not in cmd:
        errors.append(f"Hook {event} must reference scripts/antigravity_guard.py")
    if not re.search(rf"(?<![A-Za-z0-9_-]){re.escape(expected_mode)}(?![A-Za-z0-9_-])", cmd):
        errors.append(f"Hook {event} must invoke scripts/antigravity_guard.py with mode {expected_mode}")
    return errors


def _validate_manifest_and_hooks(manifest_path: Path, hooks_path: Path) -> list[str]:
    errors = []
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        hooks_raw = hooks_path.read_text(encoding="utf-8")
        hook_groups = json.loads(hooks_raw)
    except (OSError, ValueError) as exc:
        return [str(exc)]
    if manifest.get("name") != "gearbox":
        errors.append("Antigravity plugin name must be gearbox")
    if manifest.get("$schema") != "https://antigravity.google/schemas/v1/plugin.json":
        errors.append("Unexpected Antigravity schema")
    for forbidden in FORBIDDEN_HOOK_VARS:
        if forbidden in hooks_raw:
            errors.append(f"hooks.json must not contain unexpanded shell variable {forbidden}")
    for name, group in hook_groups.items():
        if not isinstance(group, dict):
            errors.append("Invalid hook group: " + name)
            continue
        for event in ("PreInvocation", "Stop"):
            items = group.get(event)
            if not isinstance(items, list) or not items:
                errors.append("Missing flat hook list: " + event)
            else:
                for hook in items:
                    cmd = str(hook.get("command", ""))
                    errors.extend(_validate_hook_command(event, cmd))
        pre_items = group.get("PreToolUse")
        if not isinstance(pre_items, list) or not pre_items:
            errors.append("Missing PreToolUse matcher list")
        else:
            for item in pre_items:
                if "matcher" not in item or not isinstance(item.get("hooks"), list) or not item["hooks"]:
                    errors.append("Missing matcher/hooks in PreToolUse")
                else:
                    for hook in item["hooks"]:
                        cmd = str(hook.get("command", ""))
                        errors.extend(_validate_hook_command("PreToolUse", cmd))
    return errors


def validate(root: Path) -> list[str]:
    errors = _validate_manifest_and_hooks(root / ".antigravity-plugin" / "plugin.json", root / "hooks.json")
    for path in REQUIRED_NATIVE:
        if not (root / path).is_file():
            errors.append("Missing native component: " + path)
    return errors


def _frontmatter_block(text: str) -> str:
    if not text.startswith("---"):
        return ""
    parts = text.split("---", 2)
    return parts[1] if len(parts) >= 3 else ""


def validate_bundle(bundle: Path) -> list[str]:
    errors = _validate_manifest_and_hooks(bundle / "plugin.json", bundle / "hooks.json")
    hooks_file = bundle / "hooks.json"
    if hooks_file.is_file():
        hooks_text = hooks_file.read_text(encoding="utf-8")
        for forbidden in ("${PLUGIN_ROOT}", "${CLAUDE_PLUGIN_ROOT}"):
            if forbidden in hooks_text and not any(forbidden in err for err in errors):
                errors.append(f"Unrewritten {forbidden} in bundled hooks.json")
    for path in REQUIRED_NATIVE:
        if not (bundle / path).is_file():
            errors.append("Bundle missing native component: " + path)
    agents = sorted(p.name for p in (bundle / "agents").glob("*.md")) if (bundle / "agents").is_dir() else []
    if agents != ["gearbox-inspector.md", "gearbox-orchestrator.md"]:
        errors.append(f"Unexpected bundled agents: {agents}")
    for agent_file in (bundle / "agents").glob("*.md"):
        text = agent_file.read_text(encoding="utf-8")
        if "claude-opus" in text.lower() or "codex" in text.lower() or "gpt-6" in text.lower():
            errors.append(f"Bundled agent contains forbidden model/provider string: {agent_file.name}")
    for skill in (bundle / "skills").glob("*/SKILL.md"):
        text = skill.read_text(encoding="utf-8")
        for forbidden in ("${CLAUDE_PLUGIN_ROOT}", "${PLUGIN_ROOT}"):
            if forbidden in text:
                errors.append(f"Unrewritten {forbidden} in bundled skill: {skill.parent.name}")
        fm = _frontmatter_block(text)
        if re.search(r"^\s*model\s*:", fm, re.MULTILINE):
            errors.append(f"Bundled skill frontmatter must not pin model: {skill.parent.name}")
        if "gpt-6" in text.lower():
            errors.append(f"Legacy gpt-6 reference in bundled skill: {skill.parent.name}")
    for ref in (bundle / "references").glob("*.md"):
        text = ref.read_text(encoding="utf-8")
        for forbidden in ("${CLAUDE_PLUGIN_ROOT}", "${PLUGIN_ROOT}"):
            if forbidden in text:
                errors.append(f"Unrewritten {forbidden} in bundled reference: {ref.name}")
    return errors


def _self_test() -> None:
    assert validate(ROOT) == [], validate(ROOT)
    manifest = ROOT / ".antigravity-plugin" / "plugin.json"
    with tempfile.TemporaryDirectory() as td:
        bad_hooks = Path(td) / "hooks.json"
        for bad_var in (*FORBIDDEN_HOOK_VARS, "$PLUGIN_ROOT", "$HOME"):
            bad_hooks.write_text(
                json.dumps({
                    "gearbox-control-plane": {
                        "PreInvocation": [{"type": "command", "command": f'python3 "{bad_var}/scripts/antigravity_guard.py" activate'}],
                        "PreToolUse": [{"matcher": "run_command", "hooks": [{"type": "command", "command": f'python3 "{bad_var}/scripts/antigravity_guard.py" check'}]}],
                        "Stop": [{"type": "command", "command": f'python3 "{bad_var}/scripts/antigravity_guard.py" deactivate'}],
                    }
                }),
                encoding="utf-8",
            )
            errs = _validate_manifest_and_hooks(manifest, bad_hooks)
            assert any(bad_var in e for e in errs), (bad_var, errs)
        bad_hooks.write_text(
            json.dumps({
                "gearbox-control-plane": {
                    "PreInvocation": [{"type": "command", "command": "python3 scripts/antigravity_guard.py deactivate"}],
                    "PreToolUse": [{"matcher": "run_command", "hooks": [{"type": "command", "command": "python3 scripts/antigravity_guard.py check"}]}],
                    "Stop": [{"type": "command", "command": "python3 scripts/antigravity_guard.py deactivate"}],
                }
            }),
            encoding="utf-8",
        )
        mode_errs = _validate_manifest_and_hooks(manifest, bad_hooks)
        assert any("PreInvocation" in e and "activate" in e for e in mode_errs), mode_errs


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--bundle", type=Path, help="Validate a built Antigravity plugin bundle directory.")
    p.add_argument("--self-test", action="store_true")
    args = p.parse_args()
    if args.self_test:
        _self_test()
        print("PASS: Antigravity static manifest validation")
        return
    issues = validate_bundle(args.bundle.resolve()) if args.bundle else validate(ROOT)
    for issue in issues:
        print("ERROR: " + issue)
    if issues:
        raise SystemExit(1)
    print("PASS: Antigravity validation")


if __name__ == "__main__":
    main()
