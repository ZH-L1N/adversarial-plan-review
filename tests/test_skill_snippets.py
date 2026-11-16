"""Execute the Python that SKILL.md embeds in its Loop steps.

Nothing can import a Markdown code block, which is how the step 1-2 snippet
shipped referencing `cost_tracker`, `SLUG` and `VERSION` without defining any
of them. These tests lift the snippets out of SKILL.md, fill in the
placeholders the planner fills in, and run them with the reviewer stubbed.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import reviewer
import run_review_round
from loop_state import RoundState
from parse_review import ReviewResult, ReviewUsage
from run_review_round import AttemptRecord, RoundRunOutcome

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL = (REPO_ROOT / "SKILL.md").read_text(encoding="utf-8")
_OPEN = 'uv run --no-project --with openai python -c "\n'


def _snippet(marker: str) -> str:
    """The body of the first `python -c "…"` block after `marker`."""
    after = SKILL[SKILL.index(marker):]
    start = after.index(_OPEN) + len(_OPEN)
    body = after[start : after.index('\n"\n```', start) + 1]
    # The body sits inside a double-quoted bash string: any of these would be
    # rewritten (or end the string) before Python ever saw it.
    for char in ('"', "$", "`", "\\"):
        assert char not in body, f"{char!r} in the {marker!r} snippet breaks the bash quoting"
    return body.replace("<skill-dir>/scripts", str(REPO_ROOT / "scripts"))


def _result(status="NO_FINDINGS"):
    return ReviewResult(
        status=status,
        raw_response_text="{}",
        transport="claude",
        model="claude-opus-5-5",
        usage=ReviewUsage(1000, 500, 0.25),
    )


def test_step_1_2_snippet_runs_without_nameerror(isolated_repo, monkeypatch, capsys):
    calls = {}

    def fake_round(**kwargs):
        calls.update(kwargs)
        return RoundRunOutcome(
            result=_result(),
            transport="claude",
            attempts=[AttemptRecord("claude", "success", 0.25, 1000, 500)],
        )

    monkeypatch.setattr(run_review_round, "run_review_round", fake_round)
    monkeypatch.setattr(
        reviewer, "detect_transport", lambda: reviewer.TransportSelection("claude", "test")
    )

    code = (
        _snippet("**1-2. Build and invoke, in one call.**")
        .replace("round_n=N", "round_n=1")
        .replace("CONSISTENCY_ONLY", "False")
        .replace("CUMULATIVE_COST", "0.0")
    )
    exec(compile(code, "SKILL.md step 1-2", "exec"), {})

    assert calls["slug"] == "<slug>" and calls["version"] == "<version>"
    printed = json.loads(capsys.readouterr().out)
    assert printed["transport"] == "claude"
    assert printed["cumulative_cost_usd"] == 0.25
    assert printed["cost_accounting_complete"] is True


@pytest.mark.parametrize("transport,cap", [("claude", "7.50"), ("openai", "5.00")])
def test_step_7_snippet_prints_the_cap_and_one_json_decision(
    monkeypatch, capsys, transport, cap
):
    monkeypatch.delenv("ADVERSARIAL_MAX_COST_USD", raising=False)
    monkeypatch.delenv("ADVERSARIAL_MAX_ROUNDS", raising=False)
    state = RoundState(
        round_n=1,
        slug="s",
        version="v1",
        transport=transport,
        model="m",
        started_at="2026-11-12T00:00:00Z",
        reviewer_response=_result(),
    )

    code = _snippet("**7. Termination check")
    exec(compile(code, "SKILL.md step 7", "exec"), {"state": state, "new_cumulative_cost": 0.25})

    captured = capsys.readouterr()
    assert f"effective cost cap (USD): {cap}" in captured.err
    assert json.loads(captured.out) == {
        "reason": "approved",
        "open_highs": [],
        "open_questions": [],
        "unvalidated_accepts": [],
        "accounting_incomplete": False,
        "needs_soft_block": False,
    }
