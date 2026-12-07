#!/usr/bin/env python3
"""Herdr pane reviewer: a thin adapter over the existing round machinery.

A standing herdr pane (Codex or Claude) can serve as the reviewer instead of a
headless transport. This module adds no review logic of its own. It reuses the
prompt builder, `RoundState`, decision-id validation, the atomic sidecar write,
the fixes-md renderer and the claude-transport response parser, and supplies
only what a pane needs on top:

- `select`  — reviewer selection (one rule, shared with /autoship's preflight) and
  the per-round validation of the live pane.
- `prompt`  — build the round prompt and write `prompt.md` + `TASK.md` into a
  request directory inside the repo.
- `read`    — validate `result.md` and run the anomaly check.
- `persist` — replace SKILL.md step 6 for a pane round, and print the step 7
  exit decision.

Delivery, waiting and the "pane did not deliver" handling are the planner's
job and live in SKILL.md ("Pane reviewer (herdr)"): they need SendMessage and
judgment, neither of which belongs in a script.

Importing this module has no side effects. `.env` is loaded by `main()` only,
so the functions below can be tested with an injected environment.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import cost_tracker
from build_reviewer_prompt_v2 import build_prompt
from loop_state import (
    DEFAULT_MAX_ROUNDS,
    Deferral,
    PlanEdit,
    PlannerDecision,
    RoundState,
    build_sidecar,
    compute_round_diff,
    escalate_to_resolved_with_deferrals,
    evaluate_exit,
    exit_decision_summary,
    load_sidecars,
    regenerate_fixes_md,
    split_plan_file,
    validate_sidecar,
    write_sidecar_atomic,
)
from parse_review import (
    ReviewResult,
    ReviewSchemaError,
    ReviewUsage,
    parse_claude_response,
)

# Agent kinds a brief can be delivered to (SKILL.md documents one delivery
# path per kind). The sidecar's `transport` enum already carries both names.
PANE_KINDS = ("codex", "claude")
SETTLED_STATUSES = ("idle", "done")
# Seconds between the two samples. Must exceed herdr's agent_status lag: a
# status read right after a prompt still says idle.
SETTLE_SECONDS = 2.0

REQUEST_ROOT = Path(".scratch") / "apr-pane"
COST_NOTE = "subscription pane; no API charge measured"
_REQ_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
_RESULT_STATUSES = ("completed", "failed", "blocked")
_HEADER_FIELD = re.compile(r"^(round|plan_sha256):\s*(\S+)\s*$")


# --- Reviewer selection ------------------------------------------------------


class PaneMissing(Exception):
    """Nothing resolves to the identity. A CONFIGURED pane falls back to headless."""


class PaneInvalid(Exception):
    """The pane exists but cannot be used. Reported; never a silent switch."""


def resolve_pane(
    identity: str,
    *,
    workspace_id: str,
    tabs: list[dict[str, Any]],
    agents: list[dict[str, Any]],
    tab_label_only: bool = False,
) -> dict[str, Any]:
    """Resolve a reviewer identity against live herdr JSON; return its agent entry.

    `tabs` is `.result.tabs` of `herdr tab list`, `agents` is `.result.agents`
    of `herdr agent list`. A tab label is resolved inside `workspace_id` and
    names the single pane in that tab hosting a recognized agent. A pane named
    for one invocation may also be a pane id or an agent name
    (`tab_label_only=False`); the configured standing reviewer is a tab label
    only. Nothing is remembered between calls: a moved pane has a new id, so
    the identity is resolved again every round.
    """
    live = [a for a in agents if a.get("agent")]
    foreign: list[dict[str, Any]] = []
    if not tab_label_only:
        # Scoped to the caller's workspace like the tab label: a hub briefs
        # agents in its own workspace only (POLICY §1).
        for key in ("pane_id", "name"):
            hits = [a for a in live if a.get(key) == identity]
            local = [a for a in hits if _workspace_of(a) == workspace_id]
            if len(local) == 1:
                return local[0]
            foreign += [a for a in hits if a not in local and a not in foreign]
    tab_ids = {
        t.get("tab_id")
        for t in tabs
        if t.get("workspace_id") == workspace_id and t.get("label") == identity
    }
    hits = [a for a in live if a.get("tab_id") in tab_ids]
    if not hits and foreign:
        where = ", ".join(f"{a.get('pane_id')} in workspace {_workspace_of(a)}" for a in foreign)
        raise PaneInvalid(
            f"{identity!r} resolves to {where}, outside this workspace "
            f"({workspace_id or '(unknown)'}); a pane reviewer must be in the "
            "caller's workspace — name a local pane, or ask the user"
        )
    if not hits:
        raise PaneMissing(
            f"no agent in a tab labelled {identity!r} in workspace "
            f"{workspace_id or '(unknown)'}"
            + ("" if tab_label_only else ", and no agent pane or agent name matches")
        )
    if len(hits) > 1:
        raise PaneInvalid(
            f"{len(hits)} agents in tabs labelled {identity!r} in workspace "
            f"{workspace_id}; the reviewer must be the single agent pane there"
        )
    return hits[0]


def check_pane(
    first: dict[str, Any],
    second: dict[str, Any],
    *,
    self_pane_id: str,
    expect_kind: str | None = None,
) -> None:
    """Raise `PaneInvalid` unless the pane is usable as this round's reviewer.

    `first` and `second` are the same identity resolved from two samples taken
    `SETTLE_SECONDS` apart. Usable means: a supported kind (and the expected
    one, on later rounds), not this session, the same occupant in both
    samples, and settled — equal `state_change_seq` and an idle/done status.
    """
    pane = first.get("pane_id")
    kind = first.get("agent")
    if kind not in PANE_KINDS:
        raise PaneInvalid(
            f"pane {pane} hosts a {kind!r} agent; a pane reviewer must be one of "
            f"{', '.join(PANE_KINDS)}"
        )
    if expect_kind and kind != expect_kind:
        raise PaneInvalid(f"pane {pane} hosts {kind!r}, expected {expect_kind!r}")
    if self_pane_id and pane == self_pane_id:
        raise PaneInvalid(f"pane {pane} is this session; a reviewer must be another agent")
    if second.get("pane_id") != pane or _session(second) != _session(first):
        raise PaneInvalid(f"pane {pane} changed occupants between samples")
    status = second.get("agent_status")
    if (
        first.get("state_change_seq") != second.get("state_change_seq")
        or first.get("agent_status") != status
    ):
        raise PaneInvalid(f"pane {pane} is still changing state; let it settle")
    if status not in SETTLED_STATUSES:
        raise PaneInvalid(f"pane {pane} is {status!r}, not settled (idle/done)")


def _workspace_of(agent: dict[str, Any]) -> str:
    """The agent's workspace; pane ids are workspace-qualified (`w1:p2`)."""
    return agent.get("workspace_id") or str(agent.get("pane_id") or "").partition(":")[0]


def _session(agent: dict[str, Any]) -> Any:
    return (agent.get("agent_session") or {}).get("value")


def select_reviewer(
    *,
    named: str | None,
    env: dict[str, str],
    is_hub: bool,
    fetch: Callable[[], tuple[list[dict[str, Any]], list[dict[str, Any]]]],
    expect_kind: str | None = None,
    settle_seconds: float = SETTLE_SECONDS,
) -> dict[str, Any]:
    """Pick the reviewer. One rule, used by this skill's Setup and /autoship's preflight.

    1. A pane the user names for this invocation (`named`).
    2. Else, inside herdr and acting as hub: the standing reviewer named by
       `ADVERSARIAL_PANE_REVIEWER` (a tab label).
    3. Else headless detection. An explicit `ADVERSARIAL_TRANSPORT` always
       wins over rule 2.

    Returns `{"reviewer": "pane", ...}` or `{"reviewer": "headless", "reason":
    ...}`. Raises `PaneMissing` / `PaneInvalid` when a named pane cannot be
    used, and `PaneInvalid` when the configured pane exists but cannot be used
    or herdr cannot be read — neither is ever a silent switch. Only a configured pane that is MISSING
    falls back to headless, and the returned reason says so.

    `fetch` returns `(tabs, agents)` from live herdr and is called twice, so
    the pure resolution above stays testable without herdr. The caller never
    picks "the first idle Codex pane", spawns one, or reconfigures a borrowed
    pane; nothing here does either.
    """
    in_herdr = env.get("HERDR_ENV") == "1"
    workspace_id = env.get("HERDR_WORKSPACE_ID", "")

    def pane(identity: str, source: str, *, tab_label_only: bool) -> dict[str, Any]:
        def sample() -> dict[str, Any]:
            tabs, agents = fetch()
            return resolve_pane(
                identity,
                workspace_id=workspace_id,
                tabs=tabs,
                agents=agents,
                tab_label_only=tab_label_only,
            )

        first = sample()
        if settle_seconds > 0:
            time.sleep(settle_seconds)
        try:
            second = sample()
        except PaneMissing as exc:
            raise PaneInvalid(f"pane vanished between samples: {exc}") from exc
        check_pane(
            first,
            second,
            self_pane_id=env.get("HERDR_PANE_ID", ""),
            expect_kind=expect_kind,
        )
        return {
            "reviewer": "pane",
            "source": source,
            "identity": identity,
            "pane_id": second["pane_id"],
            "kind": second["agent"],
            "name": second.get("name"),
            "session": _session(second),
        }

    if named:
        if not in_herdr:
            raise PaneInvalid("a pane was named but this session is not inside herdr (HERDR_ENV != 1)")
        if not is_hub:
            raise PaneInvalid("a spoke never uses a pane reviewer (POLICY §1); tell the hub or the user")
        return pane(named, "named", tab_label_only=False)

    configured = (env.get("ADVERSARIAL_PANE_REVIEWER") or "").strip()
    if (env.get("ADVERSARIAL_TRANSPORT") or "").strip():
        return _headless("ADVERSARIAL_TRANSPORT is set explicitly")
    if not configured:
        return _headless("no pane named and ADVERSARIAL_PANE_REVIEWER is unset")
    if not in_herdr:
        return _headless("not inside herdr (HERDR_ENV != 1)")
    if not is_hub:
        return _headless("a spoke never uses a pane reviewer (POLICY §1)")
    try:
        return pane(configured, "configured", tab_label_only=True)
    except PaneMissing as exc:
        return _headless(
            f"configured pane reviewer {configured!r} is missing: {exc}",
            configured_missing=True,
        )


def _headless(reason: str, *, configured_missing: bool = False) -> dict[str, Any]:
    return {
        "reviewer": "headless",
        "reason": reason,
        # True only for the one fallback that deserves a log line.
        "configured_missing": configured_missing,
    }


def fetch_live(workspace_id: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Read `(tabs, agents)` from the live herdr session. Read-only.

    A herdr failure means the reviewer cannot be resolved, not that it is
    missing, so it raises `PaneInvalid` (reported) and never `PaneMissing`
    (which would quietly move a configured pane's run to a headless
    transport). Same split as `crew_standing_reviewer` in herdr-setup.
    """
    if not workspace_id:
        raise PaneInvalid("HERDR_WORKSPACE_ID is empty; cannot resolve the reviewer pane")

    def query(key: str, *args: str) -> list[dict[str, Any]]:
        try:
            proc = subprocess.run(
                ["herdr", *args], capture_output=True, text=True, timeout=30
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise PaneInvalid(f"herdr {' '.join(args)} failed: {exc}") from exc
        if proc.returncode != 0:
            raise PaneInvalid(
                f"herdr {' '.join(args)} exited {proc.returncode}: {proc.stderr.strip()}"
            )
        try:
            items = json.loads(proc.stdout)["result"][key]
        except (json.JSONDecodeError, KeyError, TypeError) as exc:
            raise PaneInvalid(
                f"unexpected herdr {' '.join(args)} output: no .result.{key}"
            ) from exc
        # A missing/null list is an unreadable response, not "no reviewer":
        # only a validated list may lead to PaneMissing and a headless run.
        if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
            raise PaneInvalid(
                f"unexpected herdr {' '.join(args)} output: .result.{key} is not a list of objects"
            )
        return items

    tabs = query("tabs", "tab", "list", "--workspace", workspace_id)
    agents = query("agents", "agent", "list")
    return tabs, agents


# --- Request directory -------------------------------------------------------


def new_req() -> str:
    """A request id unique per run: timestamp plus a short random suffix."""
    return f"apr-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"


def round_dir(req: str, round_n: int) -> Path:
    if not _REQ_PATTERN.match(req):
        raise ValueError(f"invalid request id {req!r}")
    return REQUEST_ROOT / req / f"round-{round_n}"


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _ignore_scratch() -> None:
    """Keep `.scratch/` out of the target repo's index without touching its
    tracked `.gitignore`: a `.gitignore` inside the directory ignores the
    directory's whole content, itself included."""
    REQUEST_ROOT.mkdir(parents=True, exist_ok=True)
    marker = Path(".scratch") / ".gitignore"
    if not marker.exists():
        marker.write_text("*\n", encoding="utf-8")


def _git_status_lines() -> list[str] | None:
    """`git status --porcelain` minus this skill's own write locations.

    The plan file is deliberately NOT filtered: it is compared by hash. None
    when git is unavailable or this is not a repository.
    """
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain"], capture_output=True, text=True, timeout=60
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    kept = []
    for line in proc.stdout.splitlines():
        path = line[3:].strip().strip('"')
        if path.startswith((".scratch/", "plans/fixs/")):
            continue
        kept.append(line)
    return sorted(kept)


def _prior_sidecars(slug: str, version: str, round_n: int) -> list[dict[str, Any]]:
    """Validated sidecars for rounds 1..N-1, or raise — never a silent zero.

    `cost_tracker.restore_cumulative_from_sidecars` answers 0.0 for a file it
    cannot read. For a round recorded at $0 that would quietly reset the run's
    spend, so the running total here comes from sidecars that validated.
    """
    # `load_sidecars` returns a contiguous run from round 1, ordered by file
    # name — slice by position, since a file that is not a real sidecar has no
    # `round` field to filter on.
    prior = load_sidecars(slug=slug, version=version)[: round_n - 1]
    if len(prior) != round_n - 1:
        raise ValueError(
            f"round {round_n} needs sidecars for rounds 1..{round_n - 1}; "
            f"found {len(prior)} in plans/fixs/"
        )
    for sidecar in prior:
        validate_sidecar(sidecar)
    return prior


def build_request(
    round_n: int,
    plan_file: str | Path,
    *,
    kind: str,
    req: str | None = None,
    model: str | None = None,
    consistency_only: bool = False,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Write `prompt.md`, `TASK.md` and `request.json` for one pane round.

    The directory lives inside the repo (`.scratch/apr-pane/<req>/round-N/`)
    because a workspace-write Codex pane cannot write outside its workspace.
    Must run with cwd == the plan's repo root, like every other step.
    """
    env = dict(os.environ if env is None else env)
    if kind not in PANE_KINDS:
        raise ValueError(f"kind must be one of {PANE_KINDS}, got {kind!r}")
    version, slug = split_plan_file(plan_file)
    plan_path = Path("plans") / f"{version}-{slug}.md"
    if not plan_path.is_file():
        raise FileNotFoundError(f"plan file not found: {plan_path}")
    req = req or new_req()
    target = round_dir(req, round_n)
    if target.exists():
        raise ValueError(
            f"{target} already exists; a retried round needs a fresh request id"
        )

    prior = _prior_sidecars(slug, version, round_n)
    plan_text = plan_path.read_text(encoding="utf-8")
    diff, recovered = "", False
    if round_n > 1:
        diff, recovered = compute_round_diff(
            plan_path, round_n=round_n, slug=slug, version=version
        )
    # The claude calibration for either pane kind: both are agents sitting in
    # the repo with tools, and its <output_format> block is the JSON contract
    # `parse_result` validates.
    prompt = build_prompt(
        plan_text=plan_text,
        round_n=round_n,
        sidecars=prior,
        plan_diff=diff,
        plan_diff_is_recovered_from_git=recovered,
        consistency_only_mode=consistency_only,
        cumulative_cost_usd=float(prior[-1]["stats"]["cumulative_cost_usd"]) if prior else 0.0,
        transport="claude",
    )

    _ignore_scratch()
    target.mkdir(parents=True)
    plan_sha = _sha256(plan_text)
    result_path = (target / "result.md").resolve()
    task_path = (target / "TASK.md").resolve()
    (target / "prompt.md").write_text(prompt, encoding="utf-8")
    task_path.write_text(
        _task_text(
            req=req,
            round_n=round_n,
            plan_path=plan_path.resolve(),
            plan_sha=plan_sha,
            prompt_path=(target / "prompt.md").resolve(),
            result_path=result_path,
        ),
        encoding="utf-8",
    )
    request = {
        "req": req,
        "round": round_n,
        "slug": slug,
        "version": version,
        "kind": kind,
        "model": model or kind,
        "plan_sha256": plan_sha,
        "plan_size_chars": len(plan_text),
        "baseline_plan_content": plan_text if round_n == 1 else None,
        "started_at": datetime.now(tz=timezone.utc).isoformat(),
        "started_epoch": time.time(),
        # Taken last, so this directory's own files are already on disk.
        "git_status": _git_status_lines(),
    }
    (target / "request.json").write_text(
        json.dumps(request, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return {
        "req": req,
        "round": round_n,
        "dir": str(target),
        "task": str(task_path),
        "result": str(result_path),
        "plan_sha256": plan_sha,
        "envelope": (
            f"[HERDR-ORCH v0] req={req} "
            f"from=planner@{env.get('HERDR_PANE_ID') or 'unknown'} type=request "
            f"Read and follow {task_path} "
            f"(adversarial plan review, round {round_n}; read-only)."
        ),
    }


def _task_text(
    *,
    req: str,
    round_n: int,
    plan_path: Path,
    plan_sha: str,
    prompt_path: Path,
    result_path: Path,
) -> str:
    return f"""# Adversarial plan review — round {round_n}

Request `{req}`. You are the reviewer for one round of an adversarial plan
review. This is a delegated task under the herdr workspace policy: load the
`herdr-workspace-policy` skill first.

## What to do

1. Read `{prompt_path}` and follow it. It carries your role, the plan under
   review and the output format. The plan is `{plan_path}`; you may open any
   file in the repo to verify what the plan claims.
2. Write your answer to `{result_path}` in exactly this shape:

   ```
   req: {req}
   status: completed
   round: {round_n}
   plan_sha256: {plan_sha}

   <the single JSON object the prompt's output format asks for>
   ```

   The first two lines must be exactly as shown. `plan_sha256` is the hash of
   the plan text embedded in the prompt; copy it as given.
3. If you cannot complete the review, write the same first line, then
   `status: failed` or `status: blocked`, then the reason. Never write
   `completed` without the JSON object, and never report a review you did not
   do.

## Scope

Read-only. Create or change nothing except `{result_path}`. No git write
commands. Do not edit the plan: the planner decides which findings to accept.

Deadline: 30 minutes. The result file is the channel; reply in the terminal
with at most one line.
"""


def load_request(req: str, round_n: int) -> tuple[Path, dict[str, Any]]:
    target = round_dir(req, round_n)
    path = target / "request.json"
    if not path.is_file():
        raise FileNotFoundError(
            f"{path} not found; run `pane_round.py prompt {round_n}` first"
        )
    return target, json.loads(path.read_text(encoding="utf-8"))


# --- Result validation -------------------------------------------------------


class PaneResultError(Exception):
    """`result.md` is not a completed, valid review for this request.

    `kind` drives the planner's next step (SKILL.md, "When the pane does not
    deliver"): `missing`, `blocked`, `failed`, `invalid`, or `anomaly`.
    """

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


def parse_result(
    text: str, *, req: str, round_n: int, plan_sha256: str, model: str
) -> ReviewResult:
    """Validate a pane result file and parse its review payload.

    Valid iff the first two lines are exactly `req: <req>` and `status:
    completed` (POLICY §4), the header names this round and the hash of the
    plan the prompt carried, and the payload passes the same schema and
    invariant checks as a headless claude round. `failed` / `blocked` is never
    a completed round and never `NO_FINDINGS`.
    """
    lines = text.splitlines()
    if len(lines) < 2 or lines[0].rstrip() != f"req: {req}":
        raise PaneResultError(
            "invalid", f"result does not start with 'req: {req}' (wrong or stale request)"
        )
    status = lines[1].rstrip().removeprefix("status: ")
    if lines[1].rstrip() != f"status: {status}" or status not in _RESULT_STATUSES:
        raise PaneResultError(
            "invalid", f"line 2 must be 'status: <{'|'.join(_RESULT_STATUSES)}>'"
        )
    if status != "completed":
        detail = "\n".join(lines[2:]).strip() or "(no explanation given)"
        raise PaneResultError(status, f"reviewer reported {status}: {detail}")

    header: dict[str, str] = {}
    for line in lines[2:]:
        match = _HEADER_FIELD.match(line)
        if not match:
            break
        header[match.group(1)] = match.group(2)
    if header.get("round") != str(round_n):
        raise PaneResultError(
            "invalid", f"result names round {header.get('round')!r}, expected {round_n}"
        )
    if header.get("plan_sha256") != plan_sha256:
        raise PaneResultError(
            "invalid",
            f"result reviewed plan {str(header.get('plan_sha256'))[:12]}…, but the "
            f"prompt carried {plan_sha256[:12]}… (plan-hash mismatch)",
        )
    try:
        # The whole file is kept as the raw response: the header is part of
        # what the reviewer said, and it contains no braces to confuse the
        # JSON extraction.
        return parse_claude_response(text, round_n=round_n, model=model)
    except ReviewSchemaError as exc:
        raise PaneResultError("invalid", f"malformed review payload: {exc}") from exc


def _load_result(target: Path, request: dict[str, Any]) -> ReviewResult:
    path = target / "result.md"
    if not path.is_file():
        raise PaneResultError("missing", f"{path} does not exist")
    result = parse_result(
        path.read_text(encoding="utf-8"),
        req=request["req"],
        round_n=request["round"],
        plan_sha256=request["plan_sha256"],
        model=f"{request['model']} (pane)",
    )
    result.transport = request["kind"]
    return result


def find_anomalies(request: dict[str, Any]) -> list[str]:
    """Detection, not containment: what changed while the pane held the brief.

    Compares the plan hash and `git status --porcelain` against the snapshot
    `prompt` took, ignoring this skill's own write locations. A borrowed pane
    is read-only by contract only, so this catches some accidental writes and
    nothing more. The caller reports and stops; it never reverts.
    """
    found: list[str] = []
    plan_path = Path("plans") / f"{request['version']}-{request['slug']}.md"
    if _sha256(plan_path.read_text(encoding="utf-8")) != request["plan_sha256"]:
        found.append(f"{plan_path} changed since the prompt was built")
    before, after = request.get("git_status"), _git_status_lines()
    if before is not None and after is not None:
        found.extend(f"git status: {line}" for line in sorted(set(before) ^ set(after)))
    return found


def read_result(round_n: int, *, req: str) -> dict[str, Any]:
    """Step 3's input for a pane round: the validated review, with item ids."""
    target, request = load_request(req, round_n)
    result = _load_result(target, request)
    anomalies = find_anomalies(request)
    if anomalies:
        raise PaneResultError(
            "anomaly",
            "the repo changed while the pane held the brief — stop and report, "
            "do not revert: " + "; ".join(anomalies),
        )
    return {
        "ok": True,
        "status": result.status,
        "findings": [
            {"id": f"f_r{round_n}_{i}", **finding.to_dict()}
            for i, finding in enumerate(result.findings, start=1)
        ],
        "open_questions": [oq.to_dict() for oq in result.open_questions],
        "transport": result.transport,
        "model": result.model,
    }


# --- Persistence (replaces step 6 for a pane round) --------------------------


def persist_round(
    round_n: int,
    decisions_file: str | Path,
    *,
    req: str,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Write the round's sidecar and fixes-md, then evaluate the exit.

    `decisions_file` is JSON: `{"decisions": [{item_id, decision, rationale,
    stated_edit?}], "plan_edits": [{section, summary}], "deferrals_at_exit":
    [{item_id, severity, reason, target_version}]?,
    "user_deferred_open_questions": true?}` (the last only when the user
    deferred open questions in the interactive flow). Run it after the plan
    edits of step 5, exactly where step 6 runs; run it again with
    `deferrals_at_exit` when the soft-block flow asks for a re-persist, and
    that run's `exit` is the promoted (`resolved_with_deferrals`) decision.
    The file lives at `.scratch/apr-pane/<req>/round-N/decisions.json`.

    The round costs $0.00 of API spend, so the running total and the
    accounting-completeness flag are carried over from the prior sidecars
    unchanged — restored, never reset.
    """
    env = dict(os.environ if env is None else env)
    target, request = load_request(req, round_n)
    slug, version, kind = request["slug"], request["version"], request["kind"]
    result = _load_result(target, request)
    prior = _prior_sidecars(slug, version, round_n)

    payload = json.loads(Path(decisions_file).read_text(encoding="utf-8"))
    deferrals = payload.get("deferrals_at_exit")
    plan_text = (Path("plans") / f"{version}-{slug}.md").read_text(encoding="utf-8")
    previous_size = (
        prior[-1]["stats"]["plan_size_chars"] if prior else request["plan_size_chars"]
    )
    cumulative = float(prior[-1]["stats"]["cumulative_cost_usd"]) if prior else 0.0

    state = RoundState(
        round_n=round_n,
        slug=slug,
        version=version,
        transport=kind,
        model=result.model,
        started_at=request["started_at"],
        completed_at=datetime.now(tz=timezone.utc).isoformat(),
        reviewer_response=result,
        decisions=[
            PlannerDecision(
                item_id=d["item_id"],
                decision=d["decision"],
                rationale=d["rationale"],
                stated_edit=d.get("stated_edit"),
            )
            for d in payload.get("decisions", [])
        ],
        plan_edits=[
            PlanEdit(section=e["section"], summary=e["summary"])
            for e in payload.get("plan_edits", [])
        ],
        deferrals_at_exit=(
            [
                Deferral(
                    item_id=d["item_id"],
                    severity=d["severity"],
                    reason=d["reason"],
                    target_version=d.get("target_version"),
                )
                for d in deferrals
            ]
            if deferrals is not None
            else None
        ),
        plan_content_at_end=plan_text,
        baseline_plan_content=request["baseline_plan_content"],
        round_usage=ReviewUsage(0, 0, 0.0),
        # The ledger is where the sidecar explains its own cost figure.
        reviewer_attempts=[
            {
                "transport": kind,
                "outcome": f"success ({COST_NOTE})",
                "cost_usd": 0.0,
                "tokens_input": 0,
                "tokens_output": 0,
            }
        ],
        cost_accounting_complete=cost_tracker.restore_accounting_complete_from_sidecars(
            Path("plans/fixs"), slug, version
        ),
        cumulative_cost_usd=cumulative,
        duration_seconds=max(0.0, time.time() - float(request["started_epoch"])),
        plan_size_delta=len(plan_text) - int(previous_size),
    )

    sidecar = build_sidecar(state, raw_response_text=result.raw_response_text)
    validate_sidecar(sidecar)
    sidecar_path = write_sidecar_atomic(sidecar, slug=slug, version=version)
    fixes_md = regenerate_fixes_md(slug=slug, version=version)

    max_rounds = int(env.get("ADVERSARIAL_MAX_ROUNDS") or DEFAULT_MAX_ROUNDS)
    cost_cap = cost_tracker.cap_threshold_usd(max_rounds, kind)
    decision = evaluate_exit(
        state,
        max_rounds=max_rounds,
        cumulative_cost_usd=cumulative,
        cost_cap_usd=cost_cap,
    )
    if state.deferrals_at_exit and decision.needs_soft_block:
        # The soft-block re-persist: promote here, because a pane round has no
        # ExitDecision in the planner's hands. `exit` is then the final line.
        # Promotion is refused (the soft-blocked decision stands) unless the
        # deferrals cover every item, and while an open question remains that
        # the user did not defer personally.
        decision = escalate_to_resolved_with_deferrals(
            decision,
            state.deferrals_at_exit,
            user_deferred_open_questions=payload.get("user_deferred_open_questions") is True,
        )
    return {
        "ok": True,
        "sidecar": str(sidecar_path),
        "fixes_md": str(fixes_md),
        "transport": kind,
        "model": result.model,
        "cost_usd": 0.0,
        "cost_note": COST_NOTE,
        "cumulative_cost_usd": cumulative,
        "cost_accounting_complete": state.cost_accounting_complete,
        "cost_cap_usd": cost_cap,
        "exit": exit_decision_summary(decision),
    }


# --- CLI ---------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    p_select = sub.add_parser("select", help="pick the reviewer / validate the pane")
    p_select.add_argument("--pane", help="pane the user named: tab label, agent name or pane id")
    p_select.add_argument("--spoke", action="store_true", help="this session is a herdr spoke")
    p_select.add_argument("--expect-kind", choices=PANE_KINDS)

    p_prompt = sub.add_parser("prompt", help="build prompt.md + TASK.md for round N")
    p_prompt.add_argument("round_n", type=int)
    p_prompt.add_argument("--plan", required=True, help="the plan file, e.g. plans/v2.2-foo.md")
    p_prompt.add_argument("--kind", required=True, choices=PANE_KINDS)
    p_prompt.add_argument("--req", help="request id from round 1 (omit to mint one)")
    p_prompt.add_argument("--model", help="the pane's model, if known (recorded as '<model> (pane)')")
    p_prompt.add_argument("--consistency-only", action="store_true")

    p_read = sub.add_parser("read", help="validate result.md and run the anomaly check")
    p_read.add_argument("round_n", type=int)
    p_read.add_argument("--req", required=True)

    p_persist = sub.add_parser("persist", help="write the sidecar; print the exit decision")
    p_persist.add_argument("round_n", type=int)
    p_persist.add_argument("decisions_file")
    p_persist.add_argument("--req", required=True)

    args = parser.parse_args(argv)

    # Here, not at import: the skill's .env carries ADVERSARIAL_PANE_REVIEWER
    # and the loop knobs. Shell values still win.
    from _dotenv import load_local_env

    load_local_env()
    env = dict(os.environ)

    try:
        if args.command == "select":
            workspace_id = env.get("HERDR_WORKSPACE_ID", "")
            out = select_reviewer(
                named=args.pane,
                env=env,
                is_hub=not args.spoke,
                fetch=lambda: fetch_live(workspace_id),
                expect_kind=args.expect_kind,
            )
            if out.get("configured_missing"):
                print(f"pane reviewer: {out['reason']}; using headless detection", file=sys.stderr)
        elif args.command == "prompt":
            out = build_request(
                args.round_n,
                args.plan,
                kind=args.kind,
                req=args.req,
                model=args.model,
                consistency_only=args.consistency_only,
                env=env,
            )
        elif args.command == "read":
            out = read_result(args.round_n, req=args.req)
        else:
            out = persist_round(args.round_n, args.decisions_file, req=args.req, env=env)
    except (PaneMissing, PaneInvalid) as exc:
        print(json.dumps({"ok": False, "kind": "pane_unusable", "error": str(exc)}, ensure_ascii=False))
        return 3
    except PaneResultError as exc:
        print(json.dumps({"ok": False, "kind": exc.kind, "error": str(exc)}, ensure_ascii=False))
        return 1
    except (ValueError, KeyError, OSError, RuntimeError) as exc:
        # Includes ResumeIntegrityError / SidecarSchemaError: an unreadable
        # audit trail is reported, never papered over with a zero.
        print(json.dumps({"ok": False, "kind": "error", "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        return 1
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
