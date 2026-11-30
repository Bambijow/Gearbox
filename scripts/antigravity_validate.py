#!/usr/bin/env python3
"""Offline Antigravity manifest, hooks, and bundle contract smoke checks."""
from __future__ import annotations

import argparse
import json
import re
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


def _validate_manifest_and_hooks(manifest_path: Path, hooks_path: Path) -> list[str]:
    errors = []
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        hook_groups = json.loads(hooks_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [str(exc)]
    if manifest.get("name") != "gearbox":
        errors.append("Antigravity plugin name must be gearbox")
    if manifest.get("$schema") != "https://antigravity.google/schemas/v1/plugin.json":
        errors.append("Unexpected Antigravity schema")
    for name, group in hook_groups.items():
        if not isinstance(group, dict):
            errors.append("Invalid hook group: " + name)
            continue
        for event in ("PreInvocation", "Stop"):
            items = group.get(event)
            if not isinstance(items, list):
                errors.append("Missing flat hook list: " + event)
            else:
                for hook in items:
                    cmd = str(hook.get("command", ""))
                    if "./scripts/" in cmd:
                        errors.append(f"Relative ./scripts/ hook command breaks outside plugin dir: {event}")
                    if "${PLUGIN_ROOT}/scripts/antigravity_guard.py" not in cmd:
                        errors.append(f"Hook {event} must reference ${{PLUGIN_ROOT}}/scripts/antigravity_guard.py")
        if not isinstance(group.get("PreToolUse"), list):
            errors.append("Missing PreToolUse matcher list")
        for item in group.get("PreToolUse", []):
            if "matcher" not in item or not isinstance(item.get("hooks"), list):
                errors.append("Missing matcher/hooks in PreToolUse")
            else:
                for hook in item["hooks"]:
                    cmd = str(hook.get("command", ""))
                    if "./scripts/" in cmd or "${PLUGIN_ROOT}/scripts/antigravity_guard.py" not in cmd:
                        errors.append("PreToolUse hook must reference ${PLUGIN_ROOT}/scripts/antigravity_guard.py")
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
        if "${CLAUDE_PLUGIN_ROOT}" in text:
            errors.append(f"Unrewritten ${{CLAUDE_PLUGIN_ROOT}} in bundled skill: {skill.parent.name}")
        fm = _frontmatter_block(text)
        if re.search(r"^\s*model\s*:", fm, re.MULTILINE):
            errors.append(f"Bundled skill frontmatter must not pin model: {skill.parent.name}")
        if "gpt-6" in text.lower():
            errors.append(f"Legacy gpt-6 reference in bundled skill: {skill.parent.name}")
    for ref in (bundle / "references").glob("*.md"):
        text = ref.read_text(encoding="utf-8")
        if "${CLAUDE_PLUGIN_ROOT}" in text:
            errors.append(f"Unrewritten ${{CLAUDE_PLUGIN_ROOT}} in bundled reference: {ref.name}")
    return errors


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--bundle", type=Path, help="Validate a built Antigravity plugin bundle directory.")
    p.add_argument("--self-test", action="store_true")
    args = p.parse_args()
    if args.self_test:
        assert validate(ROOT) == [], validate(ROOT)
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
