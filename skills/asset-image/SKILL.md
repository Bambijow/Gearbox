---
name: asset-image
description: "Create game-ready 2D image assets from a visual brief. Always routes actual generation through Gemini 4 Neon; never silently falls back to Claude. Use for icons, props, backgrounds, UI art, textures, concept-to-production images, and other non-pixel game imagery."
argument-hint: "[brief/spec/scope] [--apply]"
---

# Create game-ready image assets through Gemini Neon

Read `references/game-asset-contract.md` and `references/image-asset-workflow.md`. Read `references/art-direction.md` when an art-direction contract or style bible exists; inherit it explicitly and record intentional deviations.

This route is hard-pinned:

```text
engine: gemini
model: gemini-4-neon-medium
```

Resolve it with `scripts/game_asset_router.py --task-kind asset-image --json`. Do not substitute Claude, Hydrogen, Carbon, or a different Gemini model because of normal model-policy economics. If Gemini or Gemini 4 Neon is unavailable, return `GAME_ASSET_ROUTE_BLOCKED`.

Before generation, make the artifact contract explicit: purpose, dimensions/aspect ratio, transparency, style constraints, engine target, source/export paths, and any tiling/atlas requirement. Reuse repository art direction when present.

With `--apply`, actual image creation belongs to the Gemini specialist worker. Give it only the bounded brief, relevant visual references/pointers, allowed paths, and verification/export requirements. Keep Gemini memory disabled through the normal Gearbox wrapper.

Verify the resulting files exist, use the requested dimensions/format, preserve transparency/alpha expectations, and are importable by the target engine/toolchain when a credible check exists. Do not claim visual quality from file existence alone; include the smallest useful visual evidence when the host supports it.

Do not overwrite unrelated source art. Keep editable/source form alongside exported runtime form when the workflow supports it.
