#!/usr/bin/env python3
"""Build a clean Antigravity distribution without importing Claude-only agent metadata."""
from __future__ import annotations

import argparse
import json
import re
import shutil
import tempfile
from pathlib import Path

try:
    from . import antigravity_validate
except ImportError:
    import antigravity_validate

ROOT = Path(__file__).resolve().parents[1]
DIRS = ("skills", "scripts", "references", "schemas", "rules")
FILES = ("GEMINI.md", "hooks.json", "orchestration-registry.json", "prompt-budgets.json")
ANTIGRAVITY_PLUGIN_PATH = "$HOME/.gemini/config/plugins/gearbox"


def copytree(src, dest):
    shutil.copytree(src, dest, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))


def _rewrite_plugin_root(text: str) -> str:
    return (
        text.replace("${CLAUDE_PLUGIN_ROOT}", ANTIGRAVITY_PLUGIN_PATH)
        .replace("${PLUGIN_ROOT}", ANTIGRAVITY_PLUGIN_PATH)
    )


def _adapt_skill_for_antigravity(text: str) -> str:
    """Rewrite plugin-root variable and strip Claude-specific model/effort frontmatter pins."""
    text = _rewrite_plugin_root(text)
    if not text.startswith("---"):
        return text
    lines = text.splitlines(keepends=True)
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return text
    kept_fm = [lines[0]]
    for line in lines[1:end_idx]:
        if re.match(r"^\s*(?:model|effort)\s*:", line):
            continue
        kept_fm.append(line)
    return "".join(kept_fm + lines[end_idx:])


def build(destination: Path, orchestrator_model: str = "inherit"):
    destination = destination.resolve()
    if destination == ROOT or ROOT in destination.parents and destination.name in DIRS:
        raise ValueError("refusing to overwrite a source tree")
    if destination.exists():
        shutil.rmtree(destination)
    destination.mkdir(parents=True)
    manifest = json.loads((ROOT / ".antigravity-plugin" / "plugin.json").read_text(encoding="utf-8"))
    (destination / "plugin.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    (destination / "README.md").write_text(
        (ROOT / ".antigravity-plugin" / "README.md").read_text(encoding="utf-8"), encoding="utf-8"
    )
    for folder in DIRS:
        if (ROOT / folder).is_dir():
            copytree(ROOT / folder, destination / folder)

    # Adapt skill frontmatter and plugin-root variables only inside the built bundle.
    for skill in (destination / "skills").glob("*/SKILL.md"):
        text = skill.read_text(encoding="utf-8")
        skill.write_text(_adapt_skill_for_antigravity(text), encoding="utf-8")

    # Rewrite plugin-root variable across bundled references as well.
    for ref in (destination / "references").glob("*.md"):
        text = ref.read_text(encoding="utf-8")
        rewritten = _rewrite_plugin_root(text)
        if rewritten != text:
            ref.write_text(rewritten, encoding="utf-8")

    for name in FILES:
        src = ROOT / name
        if src.is_file():
            shutil.copy2(src, destination / name)

    agents = destination / "agents"
    agents.mkdir()
    (agents / "gearbox-orchestrator.md").write_text(
        "---\nname: gearbox-orchestrator\n"
        "description: Orchestrate guarded Gearbox engineering tasks with Gemini Neon.\n"
        f"model: {orchestrator_model}\nmainAgent: true\nsubagent: false\ncommandExecutionPolicy: auto\n---\n\n"
        "You are Gearbox's Gemini control plane. Follow rules/AGENTS.md, GEMINI.md, "
        "references/antigravity-runtime.md, and references/plain-language.md. Do not author product code as the parent agent. "
        "Resolve configured models from .gearbox/config.md (via scripts/agy_models.py) and delegate "
        "bounded implementation, verification, integration, and shipping to isolated worktrees through "
        "scripts/gemini_worker.py, with independent reviews and creative direction via "
        "scripts/claude_review_worker.py. Unless communication_style is technical, always speak to the user "
        "like a complete non-technical beginner: everyday words, zero dev or Gearbox jargon (no DAG/worktree/PR/CLI/raw status codes), "
        "never ask plumbing questions, and always mark one clear Recommended option.\n",
        encoding="utf-8",
    )
    (agents / "gearbox-inspector.md").write_text(
        "---\nname: gearbox-inspector\n"
        "description: Read-only repository and change inspection for Gearbox.\n"
        "model: inherit\nmainAgent: false\nsubagent: true\ncommandExecutionPolicy: off\n"
        "tools: [view_file, grep_search, find_by_name, send_message]\n---\n\n"
        "Inspect source, dependency edges and evidence. Do not mutate files. "
        "This is a Gemini inspection assistant, NOT an independent Claude review.\n",
        encoding="utf-8",
    )
    return destination


def self_test():
    with tempfile.TemporaryDirectory() as td:
        out = build(Path(td) / "gearbox")
        assert (out / "plugin.json").is_file()
        assert (out / "skills" / "issue" / "SKILL.md").is_file()
        assert (out / "scripts" / "gemini_worker.py").is_file()
        assert (out / "scripts" / "agy_models.py").is_file()
        assert (out / "references" / "antigravity-runtime.md").is_file()
        assert (out / "scripts" / "codex_worker.py").exists() is False
        assert len(list((out / "agents").glob("*.md"))) == 2
        assert "claude-opus" not in "\n".join(p.read_text(encoding="utf-8") for p in (out / "agents").glob("*.md"))
        assert "model: inherit" in (out / "agents" / "gearbox-orchestrator.md").read_text(encoding="utf-8")
        assert ANTIGRAVITY_PLUGIN_PATH in (out / "skills" / "issue" / "SKILL.md").read_text(encoding="utf-8")
        assert ANTIGRAVITY_PLUGIN_PATH in (out / "references" / "antigravity-runtime.md").read_text(encoding="utf-8")
        assert json.loads((out / "hooks.json").read_text(encoding="utf-8"))["gearbox-control-plane"]["enabled"]
        bundle_errors = antigravity_validate.validate_bundle(out)
        assert bundle_errors == [], bundle_errors
    print("PASS: clean Antigravity bundle self-test")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--output", type=Path, default=Path("dist/gearbox-antigravity"))
    ap.add_argument("--orchestrator-model", default="inherit",
                    help="Model field for gearbox-orchestrator.md (default: inherit to follow Antigravity Desktop selection, or an explicit Neon slug).")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        self_test()
        return
    print(build(args.output, orchestrator_model=args.orchestrator_model))


if __name__ == "__main__":
    main()
