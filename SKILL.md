---
name: adversarial-plan-review
description: "Run a GAN-style adversarial review loop on a plan markdown file. Claude is the planner; an independent reviewer (OpenAI Responses API with gpt-5.6-sol by default, the headless Claude Code CLI as the repo-verifying auto-fallback — including when OpenAI quota runs out mid-loop — or Codex CLI as legacy fallback) returns severity-tagged findings. v2 features diff-aware reviewing, severity-gated exit, JSON sidecar persistence, plan-bloat detection, and resume support. TRIGGER only when the user explicitly asks (\"adversarial plan review\", \"/adversarial-plan-review\", \"GAN review my plan\", \"codex-review my plan\", \"stress-test this plan with another model\", \"use the codex pane to review the plan\"), when the user has said yes to an offer of it, or when /autoship runs it in orchestrated mode. Having just drafted a plan is NOT a trigger: offer it in one line and wait for a yes. DO NOT TRIGGER for code review, git diff review, PR review, or implementation review — for those use /codex:adversarial-review, /codex:review, or code-review:code-review. This skill operates only on plan markdown files under plans/, never on source code."
---

# Adversarial Plan Review Loop

Two roles, two different models, one loop.

- **Reviewer** — selected per Setup steps 1a–2: inside herdr a standing pane can serve ("Pane reviewer (herdr)" below); otherwise auto-detected. Default is **OpenAI Responses API** (`gpt-5.6-sol`) when `OPENAI_API_KEY` is set; otherwise the **Claude Code CLI** (`claude -p`, `opus`); otherwise **Codex CLI** (`gpt-5.6-sol` via ChatGPT auth). Adversarial discriminator: tries to break confidence in the plan. The OpenAI path returns schema-validated, severity-tagged findings (`high|medium|low`); the Claude path returns the same JSON validated locally (retry-once on malformed output) and additionally verifies the plan against the repo; the Codex path returns prose findings with severity inferred via keyword heuristic.
- **Planner** — You (Claude). Go through each finding, accept or reject with concrete reasoning, edit the plan for accepted findings. The split between writer and reviewer is the whole point: it prevents the planner from rationalizing its own blind spots.

**v2 status:** Phases 1–4 are live (transport abstraction, structured outputs with severity tags, diff-aware reviewing, severity-gated exit, plan-bloat detection, resume support). See `plans/v2-plan.md` in this skill's own repo for the full design.

## Why this shape

A solo reviewer-planner (same model) tends to agree with itself. Running the reviewer on a different model gives genuinely independent adversarial tension. The planner still makes the final call — a loud reviewer doesn't get to drag scope creep or over-engineering into the plan.

## Scope and safety

This skill is for **planning only**. It must not touch source code, modify git state, or drift outside the plan file and its fixes log.

### Pre-flight check (first step, before Setup)

Before anything else, run:

```bash
git status --porcelain
```

If the output shows any modified, added, or deleted files **outside** `plans/` (for example, changes in `src/`, `tests/`, config files, etc.), **stop and refuse to run**. Tell the user:

> "Working tree has uncommitted changes outside `plans/`. Commit or stash them before running the adversarial plan review so code changes can't be accidentally swept into the loop."

Exemptions: this skill's own `.scratch/` directory (leftover snapshots and pane request directories from an interrupted run are expected on resume — not a dirty tree) and the `.env`/`.gitignore` writes made by its own first-run branch (see Allowed writes below).

If `git` is not available or this is not a git repo, skip the check and warn the user that the pre-flight guard is disabled.

### Allowed writes (hard boundary)

During the entire loop, the only files you may create or edit are:

- `plans/<version>-<slug>.md` — the plan itself
- `plans/fixs/<version>-<slug>-fixes.md` — the round log
- `plans/fixs/<version>-<slug>-round-N.json` — the round sidecars, each written through a `.json.tmp` file beside it
- `plans/fixs/` directory (create if missing)
- `.scratch/<version>-<slug>-plan-snapshot-r*.md` — round baseline snapshots (cleaned up at exit)
- `.scratch/apr-pane/<req>/round-N/` — pane-reviewer request files (`prompt.md`, `TASK.md`, `request.json`, and the planner's `decisions.json` for `pane_round.py persist`; the pane itself writes `result.md` there), plus `.scratch/.gitignore`, which keeps `.scratch/` out of the target repo's index without touching its tracked `.gitignore`

**First-run UX exceptions** (Setup step 2 only, not during the loop): when a user supplies an OpenAI API key via `AskUserQuestion`, `first_run.save_openai_key_to_env()` may also write to:

- `.env` — creates or updates the `OPENAI_API_KEY=...` line; gitignored
- `.gitignore` — appends `.env` if not already listed; best-effort

These writes only happen during the first-run prompt branch in Setup step 2 and are scoped to those two paths. Once the loop proper begins (Loop step 1+ below), the boundary above is restored — no `.env` or `.gitignore` writes during the loop itself.

**Every other file is read-only for the duration of this skill.** If a Codex finding calls for code changes, tests, config edits, etc., **do not implement them**. Record the recommendation in the fixes md under "Plan edits applied" as a deferred action (e.g., *"Deferred to implementation: add unit test for X — not performed in this loop"*). The plan review loop produces a better plan; implementation happens in a separate session.

### Git prohibition

Never run any command that modifies git state during this skill:

- No `git commit` — not at the end, not "just to checkpoint the plan"
- No `git add`, `git restore`, `git checkout`, `git stash`, `git reset`, `git push`, `git merge`, `git rebase`, `git branch`
- Only read-only git commands are allowed (`git status`, `git log`, `git diff` — for the pre-flight check or diagnosis)

Commits are the user's decision after the loop exits. The fixes md is already the audit trail; git history is a separate concern.

### If you catch yourself about to break scope

Stop. Re-read this section. Report what you were about to do, and ask the user what to do instead. Do not silently proceed.

## Termination

Exit reasons and their gates are defined by step 7's `evaluate_exit` table
below: `approved`, `resolved`, `resolved_with_deferrals`, `planner_locked`,
`ceiling_hit` (`ADVERSARIAL_MAX_ROUNDS`, defaulting to `loop_state.DEFAULT_MAX_ROUNDS`),
`cost_capped`.

## Reviewer transports

| Transport | Auth | Structured output | Repo access | Model default |
|---|---|---|---|---|
| `openai` | `OPENAI_API_KEY` | Strict JSON schema, server-enforced | No — text only | `gpt-5.6-sol` |
| `claude` | Claude Code login (no key) | JSON-in-prompt + validate/retry | **Yes — settings-isolated** | `opus` (alias; resolved id recorded) |
| `codex` | `codex login` (ChatGPT auth) | Prose + keyword severity heuristic | No — text only | `gpt-5.6-sol` |

**Detection order** (`reviewer.detect_transport`): explicit `ADVERSARIAL_TRANSPORT` → `OPENAI_API_KEY` set → `claude` on PATH → `codex` on PATH → `TransportUnavailableError` (first-run UX). Valid explicit values are exactly `openai`, `codex`, `claude`; `anthropic` is **not** an alias and raises.

### Containment contract for the `claude` transport

The claude reviewer is a real agent with tools, running inside the user's repo. Its boundaries are enforced by **flags, not prose** — `reviewer._invoke_claude` always passes `--setting-sources ""`, `--strict-mcp-config`, `--tools`, `--allowedTools`, a `--disallowedTools` write/git/rm floor, `--max-turns`, and `--max-budget-usd`.

**Do not weaken this to a prompt instruction.** It was probed on `claude 2.1.227`: with a user-level `permissions.defaultMode: bypassPermissions` in `~/.claude/settings.json`, a `-p` child granted **only** `Read`/`Grep`/`Glob` still executed `Write` and created a file. `--allowedTools` alone does not contain — the inherited settings out-rank it. Adding `--setting-sources ""` turned the same attempt into a `permission_denials` entry with no file on disk. Settings isolation also drops the reviewed repo's ambient `CLAUDE.md`/skills/hooks (~37k cache tokens on a one-word probe), which is what keeps the reviewer independent of the priors it is supposed to challenge.

The scope rules in "Scope and safety" above still apply to the reviewer subprocess — the flags are how they are made true, not a replacement for them.

A borrowed herdr pane is read-only **by contract**, not by enforcement: a workspace-write Codex pane can modify the repo, and the anomaly check only detects some accidental writes. When enforced containment matters, use the headless `claude` transport.

### Calibration for the `claude` transport

`build_reviewer_prompt_v2` appends three claude-only blocks (`transport="claude"`); the openai/codex prompts stay byte-identical.

- `<repo_verification>` — round 1: open every file the plan cites, check named fixtures/helpers/config keys exist, lint-probe embedded code, verify library versions; repo claims need personally-verified `file:line` or probe-output evidence; clean up scratch files, never modify tracked files, never run git write commands. Rounds ≥ 2: verify prior-round resolutions in the diff, then hunt only for new implementation-breaking defects — no full re-sweep.
- `<finding_discipline>` — ≤ 8 findings ranked by impact, ≤ 3 `low`, everything below the bar collapsed into a `suppressed: N below-bar observations` line. Repo access is the capability worth keeping; volume is the failure mode being imported against (12 round-1 findings vs GPT's historical 3–6).
- `<output_format>` — the JSON contract, **derived from `REVIEW_SCHEMA` at import time** so it cannot drift from the validator: exactly one JSON object, no fences, no prose except the trailing `suppressed:` line; the top-level keys and each `findings[]` item's fields with their types, enums, and `additionalProperties: false` ("NO other keys") semantics; plus the cross-field invariants. The openai path gets this enforced server-side by strict structured outputs — the CLI has no enforcement at all, so an unstated contract meant every round rode on `parse_claude_response` guessing.

### Quota fallback (openai → claude)

`invoke_reviewer` raises `QuotaExhaustedError` (a `TransportError`) when the OpenAI account is out of quota/credit, and does **not** fall back on its own — the prompt in hand was built for the openai calibration. The orchestration owns the switch; see Loop step 2.

## Setup

> **v2:** Transport auto-detects between OpenAI Responses API (`gpt-5.6-sol`, default if `OPENAI_API_KEY` is set), the Claude Code CLI (`claude -p`, repo-verifying fallback), and Codex CLI (legacy fallback). Findings are tagged with severity (`high|medium|low`) on the OpenAI and Claude paths. Loop termination is severity-gated via step 7's `evaluate_exit`.

1. **Pre-flight check.** Run `git status --porcelain` and refuse to start if any modified/added/deleted files exist outside `plans/`. Exemptions: this skill's own `.scratch/` directory (leftover snapshots and pane request directories from an interrupted run are expected on resume — not a dirty tree) and the `.env`/`.gitignore` writes made by its own first-run branch.

1a. **Reviewer selection** — before the transport check, so a working pane never triggers an API-key question. One rule, shared with `/autoship`'s preflight:

   ```bash
   uv run --no-project --with openai python "<skill-dir>/scripts/pane_round.py" select [--pane "<named by the user>"] [--spoke]
   ```

   1. A pane the user names for this invocation (`--pane`: a tab label, an agent name or a pane id — all resolved inside your own workspace; a target in another workspace is refused).
   2. Else, inside herdr (`HERDR_ENV=1`) and acting as hub: the standing reviewer named by `ADVERSARIAL_PANE_REVIEWER` in this skill's `.env` (machine-local; unset on other machines) — a tab label, resolved inside your workspace to the single pane in that tab hosting a recognized agent.
   3. Else today's headless detection (step 2). An explicit `ADVERSARIAL_TRANSPORT` always wins over rule 2.

   Pass `--spoke` when you are a herdr spoke: a spoke never uses a pane (POLICY §1). Result `"reviewer": "pane"` → keep `pane_id`, `kind`, `session`, **skip step 2**, and run rounds per "Pane reviewer (herdr)". `"headless"` → step 2 (a configured pane that is missing — no such tab, or no agent in it — lands here with a log line). Exit 3 (a named pane failed validation, the configured one exists but is busy, ambiguous or the wrong kind, or herdr itself cannot be read or returns no valid tab/agent list) → report and ask; no silent switch. Never pick "the first idle Codex pane", never spawn one, never close or reconfigure a borrowed pane.

2. **Transport check + first-run UX (v2 step 2 of §5.0a in plans/v2-plan.md).** Run:

   ```bash
   uv run --no-project --with openai python "<skill-dir>/scripts/first_run.py" --check
   ```

   Every `python` snippet in this skill runs this way: bare `python` may
   lack the `openai` package, which the reviewer imports lazily — so
   `--check` alone cannot detect its absence, and `--no-project` keeps `uv`
   from trying to sync the target repo's own environment first.

   If exit code 0, the script prints which transport will be used (`openai`, `claude` or `codex`) plus a `transports available:` line listing every one it found; **record the winning name — the prompt builder and the quota fallback in Loop steps 1–2 both need it.** Proceed to step 3.

   If exit code 2, no transport is configured. Use `AskUserQuestion` to ask the user how to proceed:

   - **Option A — "I have an OpenAI API key (recommended)":** ask the user to paste the key (text input via `AskUserQuestion` "Other" free-form), then call:

     ```python
     # in a small inline Python snippet you run via Bash; mirrors the
     # sys.path setup the loop step 2 snippet uses so `first_run` can find
     # its sibling `reviewer` module.
     import sys
     sys.path.insert(0, "<skill-dir>/scripts")
     from first_run import save_openai_key_to_env
     save_openai_key_to_env(USER_PROVIDED_KEY)
     ```

     Then re-run `first_run.py --check`. It should now report `transport ready: openai`.

   - **Option B — "Use my Claude Code login (no API key)":** confirm `claude` is on PATH (`command -v claude`) and re-run the check; it should report `transport ready: claude`. Nothing to configure — the CLI uses the user's existing Claude Code auth. Mention that this reviewer *reads the repo* (settings-isolated, no writes to tracked files) so it can verify the plan's claims.

   - **Option C — "I have Codex CLI installed":** run `/codex:setup` and re-run the check.

   - **Option D — "I need help setting one up":** print `setup_guide_text()` from `first_run.py` and exit; the user configures and re-invokes the skill.

3. **Plan file.** If the user or /autoship named a plan file, use it as is. Otherwise ask for it, and never guess. Supported: a file directly under `plans/` whose stem contains a hyphen and none of the glob metacharacters `* ? [ ]` (the sidecar readers glob on the stem). Derive `version`/`slug` with this fixed rule: if the stem starts with `YYYY-MM-DD-`, version = that date and slug = the rest; otherwise version = the text before the first hyphen and slug = the rest. **Never rename, move or `git mv` the plan to fit a pattern. A nested path, a stem with no hyphen, or a stem with `* ? [ ]` → stop and ask.** `loop_state.split_plan_file('<plan file>')` applies the rule and raises on a name it cannot split.

   **Orchestrated mode exception:** when this skill is invoked by the `/autoship` orchestrator (formerly `/ship`) with an explicit plan file (or slug + version) and rounds ceiling (`ADVERSARIAL_MAX_ROUNDS`), skip this interactive ask and use the supplied values verbatim. Resume detection (step 6) also auto-selects **Resume** when prior sidecars exist instead of asking. The step-7a plan-bloat ask is likewise skipped: on a bloat trigger, auto-select **Switch to consistency-only mode** and record the choice in the round's JSON sidecar and the End report (not the fixes md body — `regenerate_fixes_md` rewrites it each round). Exit-time soft-blocks (step 7) are likewise auto-resolved per their own orchestrated-mode notes. Everything else — scope boundary, git prohibition, step-4a uncertainty consultations — is unchanged.

4. Resolve paths in the user's current working directory:
   - Plan md: `plans/<version>-<slug>.md` — **must already exist**. If missing, fail fast and tell the user to draft it first. This skill does not create plans from scratch.
   - Fixes md: `plans/fixs/<version>-<slug>-fixes.md` — create with the header below if missing. Append if resuming.

5. Create `plans/fixs/` if it does not exist.

6. **Resume detection (v2 step 4 of §5.0a — Phase 4).** Walk prior round JSON sidecars at `plans/fixs/<version>-<slug>-round-*.json`:

   ```bash
   uv run --no-project --with openai python -c "
   import sys
   sys.path.insert(0, '<skill-dir>/scripts')
   from loop_state import detect_resume
   status = detect_resume(slug='<slug>', version='<version>')
   print(status)
   "
   ```

   - If it raises (`ResumeIntegrityError` / `SidecarSchemaError`), report the integrity failure and stop. Hand-written history files in `plans/fixs/` without `schema_version` are not resumable sidecars: never reset spend to zero or rewrite them.
   - If `has_prior_run=True`, use `AskUserQuestion` to ask the user: **(a)** Resume from round N+1, **(b)** Start over (destructive — see §5.0 destructive ops table; lists files to delete before confirmation), or **(c)** Cancel — **unless in orchestrated mode** (invoked by `/autoship`), in which case do not ask: auto-select **Resume**.
   - If `has_prior_run=False`, take the initial baseline snapshot:

     ```bash
     uv run --no-project --with openai python -c "
     import sys
     sys.path.insert(0, '<skill-dir>/scripts')
     from pathlib import Path
     from loop_state import take_initial_snapshot
     take_initial_snapshot(Path('plans/<version>-<slug>.md'), slug='<slug>', version='<version>')
     "
     ```

7. **Take initial snapshot before round 1** (already done above if no prior run). The skill writes `.scratch/<version>-<slug>-plan-snapshot-r1.md` as the baseline that round-2's diff will compare against.

### Fixes md header (only written on first creation)

The header is rendered by `scripts/render_markdown.py` from the round-1 sidecar after the round completes. The rendered text matches:

```markdown
# Fixes log: <slug> <version>

- Plan: `plans/<version>-<slug>.md`
- Started: <ISO 8601 timestamp>
- Reviewer: <"OpenAI Responses API (gpt-5.6-sol)" | "Codex CLI (gpt-5.6-sol)">
- Planner: Claude
- Termination rules: severity-gated exit | NO FINDINGS | ceiling hit | planner-locked | cost-capped (v2; see plans/v2-plan.md §5.4)
```

## Loop

### Round N

**1-2. Build and invoke, in one call.** (Pane reviewer selected in Setup step 1a? Steps 1–2 and 6 are replaced — see "Pane reviewer (herdr)" below.)

`scripts/run_review_round.py` owns the round: it computes the diff, builds the
prompt, invokes the reviewer, applies the retry policy, and on OpenAI quota
exhaustion rebuilds for the Claude calibration and re-invokes. It used to live
here as embedded Python, which is how a fallback argv carrying a *comment*
where `--diff-file` should be stayed broken from round 2 onward through every
green suite — nothing can import a Markdown code block.

```bash
uv run --no-project --with openai python -c "
import sys, json
from pathlib import Path
sys.path.insert(0, '<skill-dir>/scripts')
import cost_tracker
from reviewer import detect_transport
from run_review_round import run_review_round

# The ONE running total. Assigned here, consumed by the JSON below, by
# RoundState in step 6, and by evaluate_exit in step 7 — and carried into the
# next round as CUMULATIVE_COST. Nothing else computes it; a second expression
# for the same number is how the sidecar and the cost gate end up disagreeing.
outcome = run_review_round(
    repo_root=Path.cwd(),          # must equal cwd; the runner enforces it
    slug='<slug>',
    version='<version>',
    round_n=N,
    selection=detect_transport(),
    consistency_only=CONSISTENCY_ONLY,
    cumulative_cost_usd=CUMULATIVE_COST,
)

new_cumulative_cost = round(CUMULATIVE_COST + outcome.total_cost_usd, 4)
# Completeness is cumulative for the same reason the cost is.
accounting_complete = (
    cost_tracker.restore_accounting_complete_from_sidecars(
        Path('plans/fixs'), '<slug>', '<version>')
    and outcome.cost_complete
)

print(json.dumps({
  'status': outcome.result.status,
  'findings': [f.to_dict() for f in outcome.result.findings],
  'open_questions': [oq.to_dict() for oq in outcome.result.open_questions],
  'transport': outcome.transport,
  'model': outcome.result.model,
  'tokens_input': outcome.tokens_input,
  'tokens_output': outcome.tokens_output,
  'cost_usd': outcome.total_cost_usd,
  # The round's running total, not the round's own cost. Nothing else computes
  # this: pass the result back as CUMULATIVE_COST next round and persist it in
  # step 6, or round 2 records round 1's figure.
  'cumulative_cost_usd': new_cumulative_cost,
  'cost_accounting_complete': accounting_complete,
  'attempts': [a.__dict__ for a in outcome.attempts],
  'raw_response_text': outcome.result.raw_response_text,
}))
"
```

Keep this call to named arguments only. A signature change then shows up as a
visible mismatch rather than a silently wrong argv — which is the failure mode
this extraction exists to remove.

**Record `outcome.total_cost_usd`, not `outcome.result.usage.cost_usd`.** A
failed attempt can still have cost money: a `max_turns` / `max_budget` envelope
reports what it spent before the guard tripped, and a malformed success
consumed tokens before it failed to parse. Both are retried, and counting only
the winning call can under-report a round by close to half — which is the
number the cost cap gates on. `outcome.attempts` carries the per-try breakdown
for the sidecar.

The transport recorded must be `outcome.transport`: after a quota fallback that
is `claude` and the resolved Claude model, not the openai selection the round
started with.

Retry policy is keyed on `TransportError.kind`, plus `ReviewSchemaError`:

| Failure | Policy |
|---|---|
| `max_turns`, `max_budget`, `api` | One retry. Truncation by our own guard is not a failure; two in a row is an operator problem — raise the cap. |
| `ReviewSchemaError` | One retry. That response was already paid for. |
| `wall_timeout` | Never. The retry inherits the same timeout. |
| `permanent` | Never. Auth failure, bad request, unknown model. |
| `quota` | Never — it is the transport switch, and only for an auto-detected openai selection with the Claude CLI available. An explicit `ADVERSARIAL_TRANSPORT=openai` surfaces the error instead. |

Ceiling: at most two attempts per transport and one fallback switch, so four
calls worst case, enforced by a counter rather than recursion.

**Debugging.** Pass `keep_prompt=True` and read `outcome.prompt_debug_path`.
The path is unique per run — a fixed `/tmp/round-N-prompt.txt` was cross-run
shared state, so two concurrent reviews at the same round number could
overwrite each other\'s prompt between build and invoke.

To inspect the builder directly, it keeps its CLI:

```bash
uv run --no-project --with openai python "<skill-dir>/scripts/build_reviewer_prompt_v2.py" --help
```

**3. Interpret the result.**

- If `result.status == "NO_FINDINGS"` → schema guarantees `findings` and `open_questions` are both empty. Append a clean round section to fixes md and **exit with approved**.
- If `result.status == "FINDINGS_PRESENT"` → at least one finding OR open question. Both feed step 4.

(Schema invariant: NO_FINDINGS implies no open questions, and FINDINGS_PRESENT carries at least one finding or open question. See plans/v2-plan.md §5.2. The Codex prose path coerces ambiguous outputs to match the same invariant before returning.)

**4. Planner decision pass.** For each numbered finding, decide **Accept**, **Reject**, or **Uncertain**.

- **Accept:** state the specific change you will make to the plan md (which section, what changes).
- **Reject:** give a concrete, specific reason. Acceptable reasons include:
  - "Already addressed in section X of the plan" (cite it)
  - "Out of scope for this version — belongs to v0.0.(N+1)"
  - "Based on a wrong assumption about the codebase" (explain which)
  - "Acceptable risk given the failure mode and probability" (explain)

  **Unacceptable rejections:** "I disagree", "not important", "Claude's judgment differs". A rejection is a load-bearing decision — it must survive scrutiny. Push back on findings that are real, don't rubber-stamp rejections out of convenience.
- **Uncertain:** reserved for findings where you genuinely cannot decide from the plan text + codebase knowledge — e.g., the finding hinges on a product decision only the user can make, or on information you don't have. In addition, read each finding semantically: if Codex itself is hedging (real uncertainty, not routine qualifiers), treat it as Uncertain even if Codex did not emit an `OPEN QUESTIONS:` block.

  **Uncertain is not a hedge.** If you can reason a finding out, do. Using Uncertain to avoid a hard call is a red flag — see "Red flags — misuse of Uncertain" below.

**4a. User consultation (only if the round produced any Uncertain decisions or the reviewer returned an `OPEN QUESTIONS:` block).**

Pause after classifying every finding. Make **one** batched `AskUserQuestion` call containing:

- one structured sub-question per uncertain finding (options: **Accept** / **Reject**, plus "Other" for free-text guidance), with the reviewer's finding pasted verbatim in the question body, and
- one structured sub-question per reviewer open question (options sized to the question; "Other" always available).

Do not edit the plan md or make any further decisions until the user responds. When they do, treat the answer as binding: fold it into the decision set exactly as if the planner had produced it (Accept / Reject / specific guidance). User-supplied Rejects count identically to planner Rejects for termination purposes.

**5. Edit the plan md.** For every accepted finding (including user-resolved Accepts), make the stated change now. All edits for the round happen *after* user consultation is resolved — no mid-round edits. Targeted edits only; do not restructure the whole plan unless a finding specifically requires it.

**6. Persist the round (v2 — sidecar-first; markdown rendered from sidecar).**

The JSON sidecar is the source of truth (§5.7). Build a `RoundState`, call `build_sidecar()`, write atomically, then re-render the fixes-md from all sidecars in order:

```bash
uv run --no-project --with openai python -c "
import sys, time
sys.path.insert(0, '<skill-dir>/scripts')
from datetime import datetime, timezone
from pathlib import Path
from parse_review import ReviewUsage
from loop_state import (
    RoundState, PlannerDecision, PlanEdit,
    build_sidecar, write_sidecar_atomic, regenerate_fixes_md,
    cleanup_snapshots,
)

# Construct the RoundState from the reviewer result (captured in step 2)
# and the planner decisions + plan edits (captured in steps 4-5).
state = RoundState(
    round_n=N, slug='<slug>', version='<version>',
    transport=result_transport, model=result_model,
    started_at=ROUND_START_ISO, completed_at=datetime.now(tz=timezone.utc).isoformat(),
    reviewer_response=parsed_review_result,   # the WINNING ReviewResult (the verdict)
    # Round totals from RoundRunOutcome, not the winning call's usage: a
    # retried round paid for the failed attempts too, and stats.cost_usd is
    # what cumulative cost, the resume total and the cost cap all read.
    round_usage=ReviewUsage(outcome.tokens_input, outcome.tokens_output,
                            outcome.total_cost_usd),
    reviewer_attempts=[a.__dict__ for a in outcome.attempts],
    # CUMULATIVE, not per-round: one unpriceable attempt makes the running
    # total a lower bound for the whole run, so a later fully-priced round must
    # not report complete and exit cleanly on a figure that is still short.
    #   prior = cost_tracker.restore_accounting_complete_from_sidecars(
    #               Path('plans/fixs'), '<slug>', '<version>')
    #   accounting_complete = prior and outcome.cost_complete
    cost_accounting_complete=accounting_complete,
    decisions=[PlannerDecision(...) for ...], # one per finding/open-question
    plan_edits=[PlanEdit(...) for ...],       # one per applied edit
    plan_content_at_end=Path('plans/<version>-<slug>.md').read_text(encoding='utf-8'),
    baseline_plan_content=BASELINE_TEXT_IF_ROUND_1_ELSE_NONE,
    # ONE authoritative running total, computed once above as
    #   new_cumulative_cost = CUMULATIVE_COST + outcome.total_cost_usd
    # and passed to BOTH this constructor and evaluate_exit in step 7. Two
    # names for this diverge silently: the sidecar records one figure and the
    # cost gate decides on another.
    cumulative_cost_usd=new_cumulative_cost,
    duration_seconds=time.time() - round_start_epoch,
    plan_size_delta=current_plan_size - previous_plan_size,
)

sidecar = build_sidecar(state, raw_response_text=result_raw_response_text)
write_sidecar_atomic(sidecar, slug='<slug>', version='<version>')
regenerate_fixes_md(slug='<slug>', version='<version>')  # markdown is derived
"
```

The rendered fixes-md follows this structure (rendered by `render_markdown.py`; do NOT hand-edit — the next round's regenerate_fixes_md call will overwrite). The outer fence below is 4 backticks so the inner 3-backtick fence around the raw response renders correctly:

````markdown
## Round N — <ISO 8601 timestamp>

### Reviewer findings (<transport>)
1. **[HIGH]** [<category>] <what_can_go_wrong>
   *Concrete fix:* <concrete_fix>
2. **[MEDIUM]** [<category>] <what_can_go_wrong>
   *Concrete fix:* <concrete_fix>
...

OPEN QUESTIONS:
- (oq_rN_1) <question text>
- (oq_rN_2) <question text>

(omit OPEN QUESTIONS section if open_questions is empty)

### Planner decisions (Claude)
1. **Accept** — <what will change in the plan md>
2. **Reject** — <specific reason>
3. **Accept (via user)** — <what will change; user's decision>
4. **Reject (via user)** — <user's stated reason>
...

### Open questions and uncertainty
(include this section ONLY if the round had any Uncertain findings or a non-empty open_questions list; omit entirely otherwise)

- Reviewer open questions (verbatim):
  - (oq_rN_1) ...
- Planner-uncertain findings:
  - Finding N — <why uncertain>

### User resolution (verbatim)
(include this section ONLY if a user consultation actually happened in this round)

> <paste the user's answer verbatim, attribution: "User via AskUserQuestion">

- Finding N → <Accept | Reject | specific guidance>
- Open question oq_rN_1 → <user's answer, condensed>

### Plan edits applied
- <bullet: section updated>
- <bullet: verification step added>

(or: "None — all findings rejected")

### Round stats
- Reviewer: <transport> (<model>)
- Tokens: <tokens_input> input / <tokens_output> output
- Cost: $<cost_usd> (cumulative: $<cumulative_cost_usd>)
- Severity histogram: high=<H>, medium=<M>, low=<L>
- Plan size: <chars> chars

### Reviewer raw response
```text
<verbatim raw_response_text from the ReviewResult — JSON for OpenAI, JSON (possibly fenced / prose-wrapped, incl. any `suppressed: N below-bar observations` line) for Claude, prose for Codex>
```
````

**Severity prefix rules:**
- OpenAI transport: severity comes directly from the schema-validated response (`high|medium|low`)
- Claude transport: severity comes from the reviewer's own JSON, locally validated against the same schema — an out-of-enum severity is a `ReviewSchemaError` and gets one retry, never a silent coercion
- Codex transport: severity is inferred via keyword heuristic in `parse_review.py` (silent/data-loss/security → high; gap/ambiguous/missing-test → medium; otherwise low). Documented as best-effort.

**Open-question IDs (`oq_rN_<index>`)** are assigned post-parse by `assign_open_question_ids()` in `parse_review.py`. They are stable within a round and unique across rounds. Reference these IDs in the `User resolution` section when a question gets answered.

Every user-supplied decision must also appear in the `Planner decisions` list tagged `(via user)` so termination logic can scan a single list.

**7. Termination check (v2 — severity-gated; §5.4).**

Call `loop_state.evaluate_exit()` with the populated `RoundState`:

```bash
uv run --no-project --with openai python -c "
import sys, os, json
sys.path.insert(0, '<skill-dir>/scripts')
import cost_tracker
from loop_state import evaluate_exit, exit_decision_summary, DEFAULT_MAX_ROUNDS

max_rounds = int(os.environ.get('ADVERSARIAL_MAX_ROUNDS', str(DEFAULT_MAX_ROUNDS)))
# The default lives in ONE place. state.transport is the round's ACTUAL
# transport — after a quota fallback that is claude.
cost_cap = cost_tracker.cap_threshold_usd(max_rounds, state.transport)
print(f'effective cost cap (USD): {cost_cap:.2f}', file=sys.stderr)

decision = evaluate_exit(
    state,
    max_rounds=max_rounds,
    cumulative_cost_usd=new_cumulative_cost,  # the SAME value step 6 persisted
    cost_cap_usd=cost_cap,
)
# ONE JSON line — reason, open_highs, open_questions, unvalidated_accepts,
# accounting_incomplete, needs_soft_block — so /autoship can decide mechanically.
print(json.dumps(exit_decision_summary(decision)))
"
```

**Effective cost cap.** An explicit `ADVERSARIAL_MAX_COST_USD` wins; otherwise `max(5, 1.5 × max_rounds)` when the round's actual transport is `claude`, else $5. It is a post-round continuation checkpoint, not a billing ceiling: it is compared with spend already incurred. `ADVERSARIAL_CLAUDE_MAX_BUDGET_USD` (`--max-budget-usd`, $5 per `claude` invocation) is a separate knob this does not raise.

Possible outcomes (in priority order — `evaluate_exit` evaluates them in this order and returns the first match):

| `decision.reason` | When | Action |
|---|---|---|
| `approved` | Reviewer returned NO_FINDINGS | **Exit**: clean review, schema guarantees no open questions either |
| `planner_locked` | Every finding this round was rejected (must be checked before `resolved` since rejections count as "decided") | **Soft-block** if open items remain; else exit |
| `resolved` | Zero unresolved highs + zero open questions + every medium decided **AND no findings were accepted this round** (accepts produce edits that need a follow-up review round to validate; this exit fires only when decisions exist but none were accepts — a narrow case in practice) | **Exit**: clean by design |
| `cost_capped` | Cumulative cost ≥ the effective cost cap (above) | **Soft-block** if `decision.needs_soft_block`; else exit |
| `ceiling_hit` | `round_n >= ADVERSARIAL_MAX_ROUNDS` (defaults to `loop_state.DEFAULT_MAX_ROUNDS`) | **Soft-block** if open items remain; else exit |
| `no_exit` | None of the above | N++, go back to step 1 |

Note: the `resolved_with_deferrals` reason is NOT returned directly by `evaluate_exit`; it is produced by calling `escalate_to_resolved_with_deferrals(decision, deferrals)` after the user completes the soft-block deferral flow described below.

**Three things can force a soft-block, and all three must be handled.** `decision.open_highs` / `open_mediums` / `open_questions` are items the planner never decided. `decision.unvalidated_accepts` is a list of `(item_id, severity)` pairs the planner *accepted* this round — decided, so absent from the `open_*` lists, but the plan edits they produced have not been read by any reviewer. A `cost_capped` or `ceiling_hit` exit on those ends the loop on an unvalidated plan, which is what the `resolved` gate's accept guard exists to prevent, so treat them as first-class items everywhere below. Their severities already use the deferral vocabulary (`high`/`medium`/`low`/`open_question`), so each pair converts to a `Deferral` directly.

Third, `decision.accounting_incomplete` is True when an attempt could not be priced, making this round's cost a known **lower bound** — the cap may already have been passed without firing. This one has no natural item to enumerate: an incomplete-accounting `NO_FINDINGS` round has no open items and no unvalidated accepts, so without a synthetic entry the soft-block would fire with nothing to show, produce an empty deferral list, and `escalate_to_resolved_with_deferrals` would hand back the original decision unchanged — blocked, but with no audit record and no way out. So whenever it is set, add `loop_state.accounting_deferral()` to the deferral list in **every** branch below. It carries severity `high` deliberately, which makes orchestrated mode stop: an unknown spend should fail closed.

If `decision.needs_soft_block` is True, run the §5.4.1 soft-block flow — **unless in orchestrated mode** (invoked by `/autoship`), in which case do not ask: any open HIGH finding, **any open question (`decision.open_questions` — never auto-deferred), any `unvalidated_accepts` entry with severity `high`, or `decision.accounting_incomplete`** → exit with the underlying reason (`ceiling_hit` / `cost_capped` / `planner_locked`) and report the lists to the orchestrator (it stops its pipeline) — an accepted high whose edit nobody reviewed is no safer to ship than an undecided one; otherwise auto-populate `Deferral(item_id, severity, reason="auto-deferred by /autoship at exit", target_version="backlog")` for every open medium/low item **and `Deferral(item_id, severity, reason="validation skipped by /autoship at exit — edit never reviewed", target_version="backlog")` for every remaining `unvalidated_accepts` entry** (the distinct reason is what lets an audit tell a deferred finding from an unreviewed edit), stash them on `state.deferrals_at_exit`, re-run step 6 persistence, and promote via `promoted = escalate_to_resolved_with_deferrals(decision, deferrals)`, then print `json.dumps(exit_decision_summary(promoted))` as the final decision line (a pane round: the re-persist's `exit` already is that promoted line). Interactive invocations proceed with the flow below:

1. **Step 1 (action selection):** `AskUserQuestion` with three options — "Defer all (collect reasons + targets in next step)", "Continue looping despite the exit condition", "Exit anyway, accept all risk".
2. **Step 2 (per-item collection, only on Defer):** for each open finding/open-question **and each `unvalidated_accepts` entry**, `AskUserQuestion` with free-text "Other" for the deferral reason. Ask about the two kinds separately and say which is which — an open item asks "should this finding be addressed later?", an unvalidated accept asks "you already edited the plan for this; is shipping that edit unreviewed acceptable?" For mediums, also collect a target version (e.g. "v2.1", "Phase X", "backlog", or free-text). Build a list of `Deferral` objects and stash them on `state.deferrals_at_exit` BEFORE re-running step 6 — the sidecar must persist the deferrals or the exit can't be audited.
3. **Step 2 (accept_all_risk branch):** auto-populate `Deferral(item_id, severity, reason="accepted at exit", target_version="accepted-at-exit")` for every open item, and `Deferral(item_id, severity, reason="validation skipped at exit — edit never reviewed", target_version="accepted-at-exit")` for every `unvalidated_accepts` entry. The sentinel string "accepted-at-exit" satisfies the schema's medium-target non-null requirement (round-14 finding 1 of the dogfood); the distinct reason keeps an unreviewed edit distinguishable from a deferred finding in the audit trail.

After collecting deferrals (either via Defer step-2 or accept_all_risk), promote the exit reason via `promoted = escalate_to_resolved_with_deferrals(decision, deferrals, user_deferred_open_questions=True)` (that keyword only here, where the user personally deferred any open question; a pane re-persist says the same with `"user_deferred_open_questions": true` in its decisions file) — the end report should show `resolved_with_deferrals` rather than the underlying `ceiling_hit` / `planner_locked` / `cost_capped`, since the audit trail now reflects an explicit deferral with reasons + targets. After promoting, print `json.dumps(exit_decision_summary(promoted))` as the final decision line. A pane round promotes inside `pane_round.py persist`: the re-persist with `"deferrals_at_exit"` prints the promoted decision under `exit`. **Promotion is refused** — the original soft-blocked decision comes back unchanged — unless the deferrals name every id in `loop_state.items_needing_deferral(decision)` (open items, unvalidated accepts, `cost_accounting`), and while an open question remains that the user did not defer personally.

If the user picks **Continue**, do NOT exit — N++ and go back to step 1.

**7a. Plan-bloat detection (§5.5; only if exit decision is "no exit yet" and round_n >= ADVERSARIAL_BLOAT_WINDOW).**

```bash
uv run --no-project --with openai python -c "
import sys, os
sys.path.insert(0, '<skill-dir>/scripts')
from loop_state import evaluate_bloat, load_sidecars

sidecars = load_sidecars(slug='<slug>', version='<version>')
verdict = evaluate_bloat(
    sidecars=sidecars,
    current_plan_size_chars=current_plan_size,
    threshold=float(os.environ.get('ADVERSARIAL_BLOAT_THRESHOLD', '0.20')),
    window=int(os.environ.get('ADVERSARIAL_BLOAT_WINDOW', '3')),
)
print(verdict.triggered, verdict.growth_fraction)
"
```

If `verdict.triggered`, AskUserQuestion with three options — "Continue normally", "Switch to consistency-only mode" (next round's prompt narrows to scrub-only via `--consistency-only` on the v2 builder), "Exit now with bloat note" — **unless in orchestrated mode** (invoked by `/autoship`), in which case do not ask: auto-select "Switch to consistency-only mode", record the choice in the round's sidecar and End report, and continue. The mode choice persists for remaining rounds.

After a non-exiting round (no exit + no bloat trigger): N++, go back to step 1.

### Pane reviewer (herdr)

When Setup step 1a selected a pane, `scripts/pane_round.py` replaces steps 1–2 and 6 (run it like every other snippet, from the plan's repo root; each subcommand prints one JSON line). Steps 3–5 and step 7's soft-block handling are unchanged. Hub only.

1. **Validate the target, every round:** `pane_round.py select [--pane "<named>"] --expect-kind <kind>`. It resolves the identity from the live agent list (a moved pane has a new id — never reuse a remembered one) and checks the pane exists, is the expected kind, is not this session, and is settled (two samples of `state_change_seq`). Not usable (exit 3, or the pane is gone) → send nothing and handle it as "does not deliver" below.
2. **Build:** `pane_round.py prompt N --plan plans/<file>.md --kind <codex|claude> [--req <req>] [--model <pane's model>] [--consistency-only]` writes `prompt.md` + `TASK.md` to `.scratch/apr-pane/<req>/round-N/` — inside the repo, because a workspace-write Codex pane cannot write `~/.local/state/herdr-orch/`. Round 1 mints `<req>` (unique per run); pass it back on later rounds.
3. **Deliver** the printed one-line `envelope`, which points at `TASK.md`:
   - Codex pane (POLICY §4): `<brief.sh> <pane_id> --req <req> --message "<envelope>" --wait`, in the background. `<brief.sh>` is the absolute `crew/brief.sh` path given in the installed `herdr-workspace-policy` skill, or `$HERDR_SETUP_ROOT/crew/brief.sh` when that is set. Neither present → confirm the agent is at its ready prompt (`herdr agent get <pane_id>`; no startup gate showing), then `herdr agent prompt <pane_id> "<envelope>" --wait`.
   - Claude pane (POLICY §2): SendMessage the envelope to the pane's live session — the `session` value step 1 just printed.
4. **Read:** wait for `result.md` (deadline 30 minutes; the file is the completion signal, not a lifecycle state), then `pane_round.py read N --req <req>`. A valid result starts with `req: <req>` / `status: completed`, names the round and the sha256 of the plan it reviewed, and carries the review as the same JSON payload the claude transport returns (validated against the existing schema; raw text kept). The output feeds step 3, findings numbered `f_rN_i`. `failed` / `blocked` is not a completed round and never `NO_FINDINGS`.
5. **Anomaly check** (detection, not containment), run by `read`: `git status --porcelain` and the plan sha256, before and after, ignoring `.scratch/` and `plans/fixs/`. `"kind": "anomaly"` → stop and report; never revert it yourself.
6. **Persist:** after steps 3–5, write `{"decisions": [{"item_id", "decision", "rationale", "stated_edit"}], "plan_edits": [{"section", "summary"}]}` to `.scratch/apr-pane/<req>/round-N/decisions.json` — that exact path, never the repo root or `plans/` (plus `"deferrals_at_exit"` on a soft-block re-persist) — and run `pane_round.py persist N .scratch/apr-pane/<req>/round-N/decisions.json --req <req>`. It replaces step 6 — same `RoundState`, decision-id validation, atomic write and rendering — and prints step 7's JSON under `exit`; on a soft-block re-persist with deferrals, that is the promoted `resolved_with_deferrals` decision when promotion is allowed (step 7; add `"user_deferred_open_questions": true` to the file only when the user personally deferred the open questions — otherwise an open question refuses promotion). Recorded: transport `codex` or `claude`, model `<model> (pane)`, cost 0.0 with the note "subscription pane; no API charge measured". Prior cumulative spend and accounting completeness are restored, never reset; the round ceiling bounds pane rounds.

**When the pane does not deliver:**

- `blocked`, a permission prompt in the pane, or `brief.sh` exit 2 → report to the user and stop. Never fall back around a permission block (POLICY §3).
- No valid result and the agent is settled (including `brief.sh` exit 3, no activity observed; it never retypes) → one diagnostic read (`herdr agent read <pane_id>`). Never re-send the brief. Then: orchestrated mode → run that round on the headless `claude` transport (steps 1–2 with `selection=TransportSelection('claude', 'pane did not deliver')`, then the normal step 6) and record the switch as same-vendor; interactive → ask once (wait longer, or headless). The abandoned request directory is never reused: `prompt` refuses an existing one, so a later pane attempt takes a fresh `<req>`.
- Agent still working at the deadline → keep waiting or ask; never start a second reviewer while the first may still write.

## End report

After exit, also clean up the snapshot directory:

```bash
uv run --no-project --with openai python -c "
import sys
sys.path.insert(0, '<skill-dir>/scripts')
from loop_state import cleanup_snapshots
n = cleanup_snapshots(slug='<slug>', version='<version>')
print(f'cleaned {n} snapshot files from .scratch/')
"
```

Then tell the user:

- Final status (v2): **approved** | **resolved** | **resolved-with-deferrals** | **planner-locked** | **ceiling-hit** | **cost-capped**
- Rounds run
- Reviewer used: the transport or the pane (`<model> (pane)`), and any switch between them — flag a same-vendor reviewer
- Counts: total findings raised, accepted, rejected, deferred (break out user-resolved counts if non-zero)
- Severity histogram across the full run (rendered from sidecar.stats)
- Total cost (USD) — `cumulative_cost_usd` from the final round's sidecar
- Path to the final plan md
- Path to the fixes md (full transcript) — note this is the rendered view; the JSON sidecars at `plans/fixs/<version>-<slug>-round-*.json` are the audit-trail source of truth

If the loop exits at **ceiling hit** and there are still-open items, list them as two separate groups so the user can see what needs a human call outside the loop:

- Still-open findings (never resolved to Accept/Reject)
- Still-open questions (Codex open questions or planner-Uncertain findings that didn't get user resolution)

Keep the summary to ~6 lines plus the two open-item groups when present. The fixes md is the source of truth; do not reproduce it inline.

## Common pitfalls

- **Don't re-read the plan md between your own edit and the reviewer's next call.** Your edit is the plan's new state; trust it. Only re-read if the reviewer specifically challenges that a change was made.
- **Don't summarize or paraphrase the reviewer's findings** when writing them to the fixes md. Paste them verbatim. Paraphrasing loses signal and makes audit harder.
- **Don't bounce every accept/reject to the user.** The whole point is that you own the planner role. Ask the user only when (a) you are genuinely uncertain on a specific finding and cannot resolve it from the plan + codebase, or (b) the reviewer returned an `OPEN QUESTIONS:` block or is clearly hedging inside a finding. Confident decisions stay autonomous. If you notice yourself using Uncertain as a hedge to avoid a call you could make, that is the signal to *not* ask — make the call.
- **If the reviewer still fails after step 1-2's retry policy and quota fallback**, stop and report the error. Never fabricate findings or review the plan yourself in place of the reviewer. Malformed structured output goes through validation and retry, never "parse whatever looks like findings". Only `status == NO_FINDINGS` triggers approval.

### Red flags — misuse of Uncertain

- "I'm not 100% sure, better ask" → if you are 80% confident, decide. Uncertain is for ~50/50 and genuine information gaps.
- "The user should weigh in since it is their codebase" → not a reason. Only ask when the decision hinges on information you cannot derive from the plan + code.
- "Batching more questions feels thorough" → interruption cost is real. Ask only for the items you truly cannot resolve.
- "The reviewer hedged a little, better flag it" → routine qualifiers ("may want to", "consider") are not uncertainty. Reserve the pause for findings where the reviewer is actually unsure about the underlying risk.
