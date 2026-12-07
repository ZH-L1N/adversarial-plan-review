# Timeline

<!-- Grammar: - YYYY-MM-DD HH:MM | <version|—> | <shipped|decided|hardware|deprecated|note> | <one-line summary> [| temp: <intent note>] -->

- 2026-08-11 14:09 | — | shipped | claude transport: headless Claude CLI as third reviewer transport (repo-verifying, settings-isolated containment, schema-derived output contract, quota auto-fallback with prompt rebuild, calibrated discipline blocks)
- 2026-08-11 14:16 | — | note | Task 6 live smoke passed on the deployed copy: opus round 53s/$0.14, all planted flaws found with repo evidence, discipline caps honored, containment held (tree unchanged); smoke caught + fixed the multi-entry modelUsage resolver bug
- 2026-11-12 17:32 | v2.2 | shipped | insights hardening: named plan file accepted and never renamed, explicit-only trigger, step 1-2 snippet NameError fix, per-transport cost-cap helper, full exit-decision JSON line, herdr pane reviewer (pane_round.py select/prompt/read/persist, standing reviewer by tab label); live pane round + live headless claude round passed
- 2026-11-15 23:24 | v2.2 | shipped | post-review fixes: open_questions in exit summary, guarded promotion, malformed herdr lookups rejected, glob chars in plan names rejected, named reviewer scoped to own workspace
- 2026-12-08 12:01 | — | shipped | orchestrator renamed: /ship is now /autoship in instructions, comments and tests; no behaviour change
