"""Tests for scripts/pane_round.py — the herdr pane reviewer adapter.

No herdr, no reviewer: selection runs against canned `herdr tab list` /
`herdr agent list` JSON, and a "pane" is a test that writes `result.md` by
hand. What is real is everything the adapter reuses — the prompt builder, the
response parser, `RoundState`, the atomic sidecar write and the renderer.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import pane_round
from loop_state import (
    PlannerDecision,
    RoundState,
    SidecarSchemaError,
    build_sidecar,
    detect_resume,
    load_sidecars,
    take_initial_snapshot,
    validate_sidecar,
    write_sidecar_atomic,
)
from pane_round import (
    PaneInvalid,
    PaneMissing,
    PaneResultError,
    build_request,
    check_pane,
    parse_result,
    persist_round,
    read_result,
    resolve_pane,
    select_reviewer,
)
from parse_review import Finding, ReviewResult, ReviewUsage

# A dated plan name on purpose: the adapter must take the file as named.
PLAN_NAME = "2026-11-12-demo-plan.md"
VERSION, SLUG = "2026-11-12", "demo-plan"
PLAN_R1 = "# Demo plan\n\nOriginal body.\n"
PLAN_R2 = "# Demo plan\n\nOriginal body.\n\n## Added in round 1\n\nNew section.\n"

FINDINGS = {
    "status": "FINDINGS_PRESENT",
    "findings": [
        {
            "severity": "high",
            "category": "Pipeline",
            "where": "Design",
            "what_can_go_wrong": "The plan silently drops X.",
            "concrete_fix": "Guard the drop.",
        },
        {
            "severity": "medium",
            "category": "Verification",
            "where": "Design",
            "what_can_go_wrong": "No test covers the fallback.",
            "concrete_fix": "Add one.",
        },
    ],
    "open_questions": [],
}
NO_FINDINGS = {"status": "NO_FINDINGS", "findings": [], "open_questions": []}


# --- Selection: canned herdr JSON --------------------------------------------


def _agent(pane, tab, *, kind="codex", status="idle", seq=7, name=None, session="s-1"):
    agent = {
        "agent": kind,
        "agent_status": status,
        "pane_id": pane,
        "tab_id": tab,
        "workspace_id": pane.split(":")[0],
        "state_change_seq": seq,
        "agent_session": {"agent": kind, "kind": "id", "value": session},
    }
    if name:
        agent["name"] = name
    return agent


def _tab(tab_id, label):
    return {"tab_id": tab_id, "label": label, "workspace_id": tab_id.split(":")[0]}


TABS = [
    _tab("w1:t1", "Hub"),
    _tab("w1:t2", "review"),
    _tab("w1:t3", "empty"),
    _tab("w1:t4", "crowded"),
    _tab("w2:t9", "review"),  # same label, another workspace
]
AGENTS = [
    _agent("w1:p1", "w1:t1", kind="claude", session="hub"),
    _agent("w1:p2", "w1:t2", kind="codex", name="plan-critic", session="rev"),
    _agent("w1:p4", "w1:t4", kind="codex", session="a"),
    _agent("w1:p5", "w1:t4", kind="claude", session="b"),
    _agent("w2:p9", "w2:t9", kind="codex", session="other-ws"),
]
HUB_ENV = {
    "HERDR_ENV": "1",
    "HERDR_WORKSPACE_ID": "w1",
    "HERDR_PANE_ID": "w1:p1",
    "ADVERSARIAL_PANE_REVIEWER": "review",
}


def _fetch(tabs=TABS, agents=AGENTS):
    calls = []

    def fetch():
        calls.append(1)
        return tabs, agents

    fetch.calls = calls
    return fetch


def _select(**overrides):
    kwargs = dict(named=None, env=HUB_ENV, is_hub=True, fetch=_fetch(), settle_seconds=0)
    kwargs.update(overrides)
    return select_reviewer(**kwargs)


def test_resolve_tab_label_stays_inside_the_callers_workspace():
    agent = resolve_pane("review", workspace_id="w1", tabs=TABS, agents=AGENTS)
    assert agent["pane_id"] == "w1:p2"
    other = resolve_pane("review", workspace_id="w2", tabs=TABS, agents=AGENTS)
    assert other["pane_id"] == "w2:p9"


@pytest.mark.parametrize("identity", ["w1:p2", "plan-critic", "review"])
def test_a_named_pane_may_be_a_pane_id_an_agent_name_or_a_tab_label(identity):
    agent = resolve_pane(identity, workspace_id="w1", tabs=TABS, agents=AGENTS)
    assert agent["pane_id"] == "w1:p2"


def test_the_configured_identity_is_a_tab_label_only():
    with pytest.raises(PaneMissing):
        resolve_pane(
            "plan-critic", workspace_id="w1", tabs=TABS, agents=AGENTS, tab_label_only=True
        )


@pytest.mark.parametrize("identity", ["no-such-tab", "empty"])
def test_no_tab_or_no_agent_in_it_is_missing(identity):
    with pytest.raises(PaneMissing):
        resolve_pane(identity, workspace_id="w1", tabs=TABS, agents=AGENTS)


def test_a_shell_pane_without_an_agent_does_not_count():
    """`herdr pane list` shows it; `agent list` entries without `agent` are skipped."""
    agents = AGENTS + [{"pane_id": "w1:p9", "tab_id": "w1:t3", "agent_status": "unknown"}]
    with pytest.raises(PaneMissing):
        resolve_pane("empty", workspace_id="w1", tabs=TABS, agents=agents)


def test_two_agents_in_the_tab_is_reported_not_guessed():
    with pytest.raises(PaneInvalid, match="single agent pane"):
        resolve_pane("crowded", workspace_id="w1", tabs=TABS, agents=AGENTS)


def test_select_uses_the_configured_standing_reviewer_for_a_hub():
    fetch = _fetch()
    out = _select(fetch=fetch)
    assert out == {
        "reviewer": "pane",
        "source": "configured",
        "identity": "review",
        "pane_id": "w1:p2",
        "kind": "codex",
        "name": "plan-critic",
        "session": "rev",
    }
    assert len(fetch.calls) == 2  # two samples: settledness is proven, not assumed


def test_select_named_pane_wins_over_everything():
    env = {**HUB_ENV, "ADVERSARIAL_TRANSPORT": "openai", "ADVERSARIAL_PANE_REVIEWER": "empty"}
    out = _select(named="plan-critic", env=env)
    assert (out["reviewer"], out["source"], out["pane_id"]) == ("pane", "named", "w1:p2")


def test_select_explicit_transport_wins_over_the_configured_pane():
    fetch = _fetch()
    out = _select(env={**HUB_ENV, "ADVERSARIAL_TRANSPORT": "claude"}, fetch=fetch)
    assert out["reviewer"] == "headless"
    assert fetch.calls == []  # herdr is not even asked


@pytest.mark.parametrize(
    "env,is_hub",
    [
        ({**HUB_ENV, "ADVERSARIAL_PANE_REVIEWER": ""}, True),   # nothing configured
        ({**HUB_ENV, "HERDR_ENV": ""}, True),                   # not inside herdr
        (HUB_ENV, False),                                        # a spoke never uses a pane
    ],
)
def test_select_falls_through_to_headless(env, is_hub):
    out = _select(env=env, is_hub=is_hub)
    assert out["reviewer"] == "headless"
    assert out["configured_missing"] is False


def test_select_configured_pane_missing_falls_back_and_says_so():
    out = _select(env={**HUB_ENV, "ADVERSARIAL_PANE_REVIEWER": "empty"})
    assert out["reviewer"] == "headless"
    assert out["configured_missing"] is True
    assert "empty" in out["reason"]


def test_select_named_pane_that_is_missing_is_an_error_not_a_switch():
    with pytest.raises(PaneMissing):
        _select(named="no-such-pane")


def test_select_named_pane_from_a_spoke_is_refused():
    with pytest.raises(PaneInvalid, match="spoke"):
        _select(named="review", is_hub=False)


def test_select_configured_pane_that_is_busy_is_reported_not_bypassed():
    agents = [_agent("w1:p2", "w1:t2", status="working")]
    with pytest.raises(PaneInvalid, match="not settled"):
        _select(fetch=_fetch(agents=agents))


def test_check_pane_refuses_this_session():
    me = _agent("w1:p1", "w1:t1", kind="claude")
    with pytest.raises(PaneInvalid, match="this session"):
        check_pane(me, me, self_pane_id="w1:p1")


def test_check_pane_needs_two_agreeing_samples():
    """`agent_status` lags a prompt; `state_change_seq` reveals the churn."""
    first = _agent("w1:p2", "w1:t2", seq=7)
    with pytest.raises(PaneInvalid, match="changing state"):
        check_pane(first, _agent("w1:p2", "w1:t2", seq=8), self_pane_id="w1:p1")
    with pytest.raises(PaneInvalid, match="changed occupants"):
        check_pane(first, _agent("w1:p2", "w1:t2", session="s-2"), self_pane_id="w1:p1")
    check_pane(first, _agent("w1:p2", "w1:t2", seq=7), self_pane_id="w1:p1")


@pytest.mark.parametrize("status", ["working", "blocked", "unknown"])
def test_check_pane_refuses_an_unsettled_agent(status):
    agent = _agent("w1:p2", "w1:t2", status=status)
    with pytest.raises(PaneInvalid, match="not settled"):
        check_pane(agent, agent, self_pane_id="w1:p1")


def test_check_pane_kind_rules():
    gemini = _agent("w1:p2", "w1:t2", kind="gemini")
    with pytest.raises(PaneInvalid, match="must be one of"):
        check_pane(gemini, gemini, self_pane_id="w1:p1")
    codex = _agent("w1:p2", "w1:t2", kind="codex")
    with pytest.raises(PaneInvalid, match="expected 'claude'"):
        check_pane(codex, codex, self_pane_id="w1:p1", expect_kind="claude")


def test_select_herdr_failure_is_reported_not_a_headless_fallback():
    """A herdr error means 'cannot resolve', not 'missing' (crew_standing_reviewer's 2)."""

    def broken_fetch():
        raise PaneInvalid("herdr agent list exited 1: server not running")

    with pytest.raises(PaneInvalid, match="server not running"):
        _select(fetch=broken_fetch)


@pytest.mark.parametrize(
    "outcome",
    [
        OSError("no herdr binary"),
        pane_round.subprocess.TimeoutExpired("herdr", 30),
        (1, "", "boom"),
        (0, "not json", ""),
        (0, '{"error": "no result key"}', ""),
    ],
)
def test_fetch_live_turns_every_herdr_failure_into_pane_invalid(monkeypatch, outcome):
    def run(*_a, **_k):
        if isinstance(outcome, BaseException):
            raise outcome

        class _Proc:
            returncode, stdout, stderr = outcome

        return _Proc()

    monkeypatch.setattr(pane_round.subprocess, "run", run)
    with pytest.raises(PaneInvalid):
        pane_round.fetch_live("w1")


def test_fetch_live_without_a_workspace_id_is_pane_invalid(monkeypatch):
    monkeypatch.setattr(
        pane_round.subprocess, "run", lambda *a, **k: pytest.fail("herdr must not be called")
    )
    with pytest.raises(PaneInvalid, match="HERDR_WORKSPACE_ID"):
        pane_round.fetch_live("")


def test_a_moved_pane_is_found_again_by_identity_not_by_id():
    """A moved pane has a new id; the tab label still resolves it next round."""
    moved_tabs = [_tab("w1:t7", "review")]
    moved_agents = [_agent("w1:p77", "w1:t7", session="rev")]
    out = _select(fetch=_fetch(tabs=moved_tabs, agents=moved_agents))
    assert out["pane_id"] == "w1:p77"


# --- Rounds: a repo on disk --------------------------------------------------


@pytest.fixture
def repo(tmp_path, monkeypatch):
    (tmp_path / "plans" / "fixs").mkdir(parents=True)
    (tmp_path / "plans" / PLAN_NAME).write_text(PLAN_R1, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ADVERSARIAL_MAX_COST_USD", raising=False)
    take_initial_snapshot(Path("plans") / PLAN_NAME, slug=SLUG, version=VERSION)
    return tmp_path


def _request(round_n=1, **kwargs):
    kwargs.setdefault("kind", "codex")
    kwargs.setdefault("env", {"HERDR_PANE_ID": "w1:p1"})
    return build_request(round_n, f"plans/{PLAN_NAME}", **kwargs)


def _write_result(request, payload=FINDINGS, **header):
    """Play the pane: write result.md the way TASK.md asks for it."""
    fields = {
        "req": request["req"],
        "status": "completed",
        "round": request["round"],
        "plan_sha256": request["plan_sha256"],
    }
    fields.update(header)
    head = "\n".join(f"{key}: {value}" for key, value in fields.items())
    body = payload if isinstance(payload, str) else json.dumps(payload, indent=2)
    Path(request["result"]).write_text(f"{head}\n\n{body}\n", encoding="utf-8")


def _decisions(tmp_path, decisions, plan_edits=(), **extra):
    path = tmp_path / "decisions.json"
    path.write_text(
        json.dumps({"decisions": decisions, "plan_edits": list(plan_edits), **extra}),
        encoding="utf-8",
    )
    return path


ACCEPT_BOTH = [
    {"item_id": "f_r1_1", "decision": "accept", "rationale": "real", "stated_edit": "guard"},
    {"item_id": "f_r1_2", "decision": "reject", "rationale": "covered in Design"},
]


def test_prompt_writes_the_request_inside_the_repo(repo):
    request = _request(model="gpt-5.6-sol")

    target = repo / ".scratch" / "apr-pane" / request["req"] / "round-1"
    assert Path(request["dir"]) == Path(".scratch/apr-pane") / request["req"] / "round-1"
    assert {p.name for p in target.iterdir()} == {"prompt.md", "TASK.md", "request.json"}

    prompt = (target / "prompt.md").read_text(encoding="utf-8")
    assert "Original body." in prompt
    assert "<output_format>" in prompt  # the JSON contract parse_result validates

    task = (target / "TASK.md").read_text(encoding="utf-8")
    assert f"req: {request['req']}" in task
    assert f"plan_sha256: {request['plan_sha256']}" in task
    assert request["result"] in task and "herdr-workspace-policy" in task

    # One envelope line pointing at TASK.md, in the shape crew/brief.sh checks.
    assert request["envelope"].startswith("[HERDR-ORCH v0] ")
    assert f"req={request['req']}" in request["envelope"]
    assert request["task"] in request["envelope"]
    assert "\n" not in request["envelope"]

    # .scratch ignores itself; the target repo's own .gitignore is not touched.
    assert (repo / ".scratch" / ".gitignore").read_text(encoding="utf-8") == "*\n"
    assert not (repo / ".gitignore").exists()


def test_prompt_refuses_to_reuse_a_request_directory(repo):
    request = _request()
    with pytest.raises(ValueError, match="fresh request id"):
        _request(req=request["req"])


def test_read_returns_the_review_with_item_ids(repo):
    request = _request()
    _write_result(request)
    out = read_result(1, req=request["req"])
    assert out["status"] == "FINDINGS_PRESENT"
    assert [f["id"] for f in out["findings"]] == ["f_r1_1", "f_r1_2"]
    assert out["transport"] == "codex" and out["model"] == "codex (pane)"


def test_read_reports_a_missing_result(repo):
    request = _request()
    with pytest.raises(PaneResultError) as exc:
        read_result(1, req=request["req"])
    assert exc.value.kind == "missing"


def test_read_flags_a_plan_edited_by_the_reviewer(repo):
    request = _request()
    _write_result(request)
    (repo / "plans" / PLAN_NAME).write_text(PLAN_R1 + "reviewer was here\n", encoding="utf-8")
    with pytest.raises(PaneResultError) as exc:
        read_result(1, req=request["req"])
    assert exc.value.kind == "anomaly"
    assert "do not revert" in str(exc.value)


def test_read_flags_a_stray_write_but_not_the_skills_own(repo, monkeypatch):
    statuses = iter([[" M plans/x.md"], [" M plans/x.md", "?? src/oops.py"]])
    monkeypatch.setattr(pane_round, "_git_status_lines", lambda: next(statuses))
    request = _request()
    _write_result(request)
    with pytest.raises(PaneResultError, match=r"\?\? src/oops.py"):
        read_result(1, req=request["req"])


def test_git_status_filter_ignores_only_the_skills_write_locations(repo, monkeypatch):
    porcelain = "?? .scratch/\n M plans/fixs/a-b-round-1.json\n M plans/a-b.md\n?? src/x.py\n"

    class _Proc:
        returncode = 0
        stdout = porcelain

    monkeypatch.setattr(pane_round.subprocess, "run", lambda *a, **k: _Proc())
    assert pane_round._git_status_lines() == [" M plans/a-b.md", "?? src/x.py"]


# --- persist (plan B5) -------------------------------------------------------


def test_persist_valid_result(repo):
    request = _request(model="gpt-5.6-sol")
    _write_result(request)
    (repo / "plans" / PLAN_NAME).write_text(PLAN_R2, encoding="utf-8")  # step 5 edit

    out = persist_round(
        1,
        _decisions(repo, ACCEPT_BOTH, [{"section": "Design", "summary": "guard added"}]),
        req=request["req"],
        env={},
    )

    sidecar_path = repo / "plans" / "fixs" / f"{VERSION}-{SLUG}-round-1.json"
    assert Path(out["sidecar"]) == sidecar_path.relative_to(repo)
    sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
    validate_sidecar(sidecar)

    assert sidecar["transport"] == "codex"
    assert sidecar["model"] == "gpt-5.6-sol (pane)"
    assert sidecar["reviewer_independence"] == "cross-vendor"
    assert sidecar["stats"]["cost_usd"] == 0.0
    assert sidecar["stats"]["cumulative_cost_usd"] == 0.0
    assert sidecar["cost_accounting_complete"] is True
    assert sidecar["reviewer_attempts"] == [
        {
            "transport": "codex",
            "outcome": "success (subscription pane; no API charge measured)",
            "cost_usd": 0.0,
            "tokens_input": 0,
            "tokens_output": 0,
        }
    ]
    # Raw text kept verbatim, header included.
    assert sidecar["raw_response_text"].startswith(f"req: {request['req']}\nstatus: completed")
    assert sidecar["baseline_plan_content"] == PLAN_R1
    assert sidecar["plan_content"] == PLAN_R2
    assert sidecar["stats"]["plan_size_delta"] == len(PLAN_R2) - len(PLAN_R1)
    assert [d["item_id"] for d in sidecar["planner_decisions"]] == ["f_r1_1", "f_r1_2"]

    fixes_md = (repo / "plans" / "fixs" / f"{VERSION}-{SLUG}-fixes.md").read_text(
        encoding="utf-8"
    )
    assert "Codex CLI (gpt-5.6-sol (pane))" in fixes_md

    # Step 7 comes for free: an accepted finding needs a validation round.
    assert out["exit"] == {
        "reason": "no_exit",
        "open_highs": [],
        "open_questions": [],
        "unvalidated_accepts": [["f_r1_1", "high"]],
        "accounting_incomplete": False,
        "needs_soft_block": False,
    }
    # The dated plan keeps its name and resumes from its own sidecars.
    assert (repo / "plans" / PLAN_NAME).is_file()
    assert detect_resume(slug=SLUG, version=VERSION).last_completed_round == 1


def test_persist_claude_pane_is_recorded_same_vendor(repo):
    request = _request(kind="claude")
    _write_result(request, NO_FINDINGS)
    out = persist_round(1, _decisions(repo, []), req=request["req"], env={})
    sidecar = load_sidecars(slug=SLUG, version=VERSION)[0]
    assert sidecar["transport"] == "claude"
    assert sidecar["model"] == "claude (pane)"
    assert sidecar["reviewer_independence"] == "same-vendor"
    assert out["exit"]["reason"] == "approved"


def _assert_nothing_persisted(repo):
    assert list((repo / "plans" / "fixs").iterdir()) == []


def test_persist_wrong_req(repo):
    request = _request()
    _write_result(request, req="apr-someone-elses-request")
    with pytest.raises(PaneResultError, match="wrong or stale request") as exc:
        persist_round(1, _decisions(repo, ACCEPT_BOTH), req=request["req"], env={})
    assert exc.value.kind == "invalid"
    _assert_nothing_persisted(repo)


@pytest.mark.parametrize("status", ["blocked", "failed"])
def test_persist_blocked_is_not_a_completed_round(repo, status):
    """Never NO_FINDINGS: a blocked reviewer approved nothing."""
    request = _request()
    Path(request["result"]).write_text(
        f"req: {request['req']}\nstatus: {status}\n\nsandbox denied reading the repo\n",
        encoding="utf-8",
    )
    with pytest.raises(PaneResultError, match="sandbox denied") as exc:
        persist_round(1, _decisions(repo, []), req=request["req"], env={})
    assert exc.value.kind == status
    _assert_nothing_persisted(repo)


def test_persist_plan_hash_mismatch(repo):
    request = _request()
    _write_result(request, plan_sha256="0" * 64)
    with pytest.raises(PaneResultError, match="plan-hash mismatch") as exc:
        persist_round(1, _decisions(repo, ACCEPT_BOTH), req=request["req"], env={})
    assert exc.value.kind == "invalid"
    _assert_nothing_persisted(repo)


@pytest.mark.parametrize(
    "payload",
    [
        "The plan looks fine to me.",                                  # no JSON at all
        json.dumps({"status": "NO_FINDINGS", "findings": []}),         # missing key
        json.dumps({**FINDINGS, "status": "NO_FINDINGS"}),             # invariant broken
        json.dumps(
            {**NO_FINDINGS, "status": "FINDINGS_PRESENT",
             "findings": [{**FINDINGS["findings"][0], "severity": "critical"}]}
        ),                                                             # out-of-enum severity
    ],
)
def test_persist_malformed_payload(repo, payload):
    request = _request()
    _write_result(request, payload)
    with pytest.raises(PaneResultError, match="malformed review payload") as exc:
        persist_round(1, _decisions(repo, []), req=request["req"], env={})
    assert exc.value.kind == "invalid"
    _assert_nothing_persisted(repo)


def test_persist_refuses_a_decision_for_an_unknown_item(repo):
    request = _request()
    _write_result(request)
    bad = [{"item_id": "f_r1_9", "decision": "accept", "rationale": "typo"}]
    with pytest.raises(ValueError, match="unknown item_id"):
        persist_round(1, _decisions(repo, bad), req=request["req"], env={})
    _assert_nothing_persisted(repo)


def test_parse_result_rejects_a_round_from_another_request(repo):
    text = f"req: r\nstatus: completed\nround: 2\nplan_sha256: {'a' * 64}\n\n{json.dumps(NO_FINDINGS)}\n"
    with pytest.raises(PaneResultError, match="names round '2'"):
        parse_result(text, req="r", round_n=3, plan_sha256="a" * 64, model="m")
    with pytest.raises(PaneResultError, match="line 2"):
        parse_result("req: r\nstatus: done\n", req="r", round_n=1, plan_sha256="a", model="m")


def _headless_round_one(*, cumulative, accounting_complete=True):
    """A paid round 1 already on disk, as a headless transport would leave it."""
    state = RoundState(
        round_n=1,
        slug=SLUG,
        version=VERSION,
        transport="openai",
        model="gpt-5.6-sol",
        started_at="2026-11-12T00:00:00Z",
        completed_at="2026-11-12T00:01:00Z",
        reviewer_response=ReviewResult(
            status="FINDINGS_PRESENT",
            findings=[Finding("medium", "cat", "where", "what", "fix")],
            raw_response_text="{}",
            transport="openai",
            model="gpt-5.6-sol",
            usage=ReviewUsage(1000, 500, cumulative),
        ),
        decisions=[PlannerDecision("f_r1_1", "accept", "ok", "edited")],
        plan_content_at_end=PLAN_R2,
        baseline_plan_content=PLAN_R1,
        cost_accounting_complete=accounting_complete,
        cumulative_cost_usd=cumulative,
    )
    write_sidecar_atomic(
        build_sidecar(state, raw_response_text="{}"), slug=SLUG, version=VERSION
    )
    (Path("plans") / PLAN_NAME).write_text(PLAN_R2, encoding="utf-8")


def test_persist_carries_cumulative_cost_over_a_zero_dollar_round(repo):
    _headless_round_one(cumulative=1.25)

    request = _request(round_n=2)
    prompt = (Path(request["dir"]) / "prompt.md").read_text(encoding="utf-8")
    assert "Added in round 1" in prompt        # the round-2 diff, from the real builder
    assert "$1.2500" in prompt                 # prior spend reaches the reviewer too

    _write_result(request, NO_FINDINGS)
    out = persist_round(2, _decisions(repo, []), req=request["req"], env={})

    sidecar = load_sidecars(slug=SLUG, version=VERSION)[1]
    validate_sidecar(sidecar)
    assert sidecar["stats"]["cost_usd"] == 0.0
    assert sidecar["stats"]["cumulative_cost_usd"] == 1.25  # restored, never reset
    assert sidecar["baseline_plan_content"] is None
    assert out["cumulative_cost_usd"] == 1.25
    assert out["cost_accounting_complete"] is True
    assert out["exit"]["reason"] == "approved"
    assert detect_resume(slug=SLUG, version=VERSION).cumulative_cost_usd == 1.25


def test_persist_carries_incomplete_accounting_forward(repo):
    """A free round cannot launder an earlier unpriced one into a clean exit."""
    _headless_round_one(cumulative=0.5, accounting_complete=False)
    request = _request(round_n=2)
    _write_result(request, NO_FINDINGS)
    out = persist_round(2, _decisions(repo, []), req=request["req"], env={})
    assert out["cost_accounting_complete"] is False
    assert out["exit"]["accounting_incomplete"] is True
    assert out["exit"]["needs_soft_block"] is True


def test_persist_again_with_deferrals_keeps_the_running_total(repo):
    """The soft-block flow re-runs persistence; round N's own sidecar is not 'prior'."""
    _headless_round_one(cumulative=1.25)
    request = _request(round_n=2)
    _write_result(request, FINDINGS, round=2)
    decisions = [
        {"item_id": "f_r2_1", "decision": "reject", "rationale": "out of scope"},
        {"item_id": "f_r2_2", "decision": "uncertain", "rationale": "needs the user"},
    ]
    persist_round(2, _decisions(repo, decisions), req=request["req"], env={})
    deferrals = [
        {"item_id": "f_r2_2", "severity": "medium", "reason": "later", "target_version": "backlog"}
    ]
    out = persist_round(
        2, _decisions(repo, decisions, deferrals_at_exit=deferrals), req=request["req"], env={}
    )
    sidecar = load_sidecars(slug=SLUG, version=VERSION)[1]
    assert sidecar["deferrals_at_exit"] == deferrals
    assert out["cumulative_cost_usd"] == 1.25


def test_persist_again_with_deferrals_prints_the_promoted_exit(repo):
    """/autoship decides from the post-promotion line; for a pane round that is `exit`."""
    request = _request()
    _write_result(request)
    decisions = [
        {"item_id": "f_r1_1", "decision": "reject", "rationale": "out of scope"},
        {"item_id": "f_r1_2", "decision": "uncertain", "rationale": "later"},
    ]
    env = {"ADVERSARIAL_MAX_ROUNDS": "1"}
    first = persist_round(1, _decisions(repo, decisions), req=request["req"], env=env)
    assert first["exit"]["reason"] == "ceiling_hit"
    assert first["exit"]["needs_soft_block"] is True

    deferrals = [
        {"item_id": "f_r1_2", "severity": "medium",
         "reason": "auto-deferred by /autoship at exit", "target_version": "backlog"}
    ]
    out = persist_round(
        1, _decisions(repo, decisions, deferrals_at_exit=deferrals), req=request["req"], env=env
    )
    assert out["exit"]["reason"] == "resolved_with_deferrals"
    assert out["exit"]["needs_soft_block"] is False


def test_a_hand_written_history_file_is_an_integrity_failure_not_zero_spend(repo):
    """plans/fixs/ notes without schema_version are not resumable sidecars."""
    notes = repo / "plans" / "fixs" / f"{VERSION}-{SLUG}-round-1.json"
    notes.write_text(json.dumps({"notes": "round 1 was done by hand"}), encoding="utf-8")
    with pytest.raises(SidecarSchemaError):
        _request(round_n=2)
    assert json.loads(notes.read_text(encoding="utf-8")) == {
        "notes": "round 1 was done by hand"
    }  # reported, never rewritten


def test_persist_reads_the_round_ceiling_from_its_env(repo):
    request = _request()
    _write_result(request)
    out = persist_round(
        1, _decisions(repo, ACCEPT_BOTH), req=request["req"],
        env={"ADVERSARIAL_MAX_ROUNDS": "1"},
    )
    assert out["exit"]["reason"] == "ceiling_hit"
    assert out["exit"]["needs_soft_block"] is True
    assert out["cost_cap_usd"] == 5.0  # a codex pane: the flat default


def test_cli_reports_failures_as_json_with_an_exit_code(repo, capsys, monkeypatch):
    monkeypatch.setattr("_dotenv.load_local_env", lambda **_: {})
    request = _request()
    Path(request["result"]).write_text(
        f"req: {request['req']}\nstatus: blocked\n\npermission prompt\n", encoding="utf-8"
    )
    assert pane_round.main(["read", "1", "--req", request["req"]]) == 1
    printed = json.loads(capsys.readouterr().out)
    assert printed["ok"] is False and printed["kind"] == "blocked"


# --- Post-review fixes (2026-11-15) -------------------------------------------


def test_persist_does_not_promote_past_an_open_question(repo):
    """Mixed medium + unanswered question at the ceiling: the /autoship-style
    medium deferral must not turn the exit into a proceed line."""
    request = _request()
    payload = {**FINDINGS, "open_questions": ["Which budget applies?"]}
    _write_result(request, payload)
    decisions = [
        {"item_id": "f_r1_1", "decision": "reject", "rationale": "out of scope"},
        {"item_id": "f_r1_2", "decision": "uncertain", "rationale": "later"},
    ]
    env = {"ADVERSARIAL_MAX_ROUNDS": "1"}
    deferrals = [
        {"item_id": "f_r1_2", "severity": "medium",
         "reason": "auto-deferred by /autoship at exit", "target_version": "backlog"}
    ]
    out = persist_round(
        1, _decisions(repo, decisions, deferrals_at_exit=deferrals), req=request["req"], env=env
    )
    assert out["exit"]["reason"] == "ceiling_hit"
    assert out["exit"]["needs_soft_block"] is True
    assert out["exit"]["open_questions"] == ["oq_r1_1"]

    # The interactive flow: the user personally defers the question too.
    deferrals.append({"item_id": "oq_r1_1", "severity": "open_question",
                      "reason": "user: decide in v2", "target_version": "v2"})
    out = persist_round(
        1,
        _decisions(repo, decisions, deferrals_at_exit=deferrals,
                   user_deferred_open_questions=True),
        req=request["req"],
        env=env,
    )
    assert out["exit"]["reason"] == "resolved_with_deferrals"


def _fake_herdr(monkeypatch, tabs_stdout, agents_stdout):
    """Mock herdr: no real pane is contacted."""
    import subprocess

    def run(argv, **_kwargs):
        assert argv[0] == "herdr"
        out = tabs_stdout if argv[1] == "tab" else agents_stdout
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(pane_round.subprocess, "run", run)


GOOD_TABS = json.dumps({"result": {"tabs": []}})
GOOD_AGENTS = json.dumps({"result": {"agents": []}})


@pytest.mark.parametrize(
    "tabs_stdout,agents_stdout",
    [
        ("{}", GOOD_AGENTS),                                         # no result
        (json.dumps({"result": None}), GOOD_AGENTS),                 # null result
        (json.dumps({"result": {}}), GOOD_AGENTS),                   # missing tabs
        (json.dumps({"result": {"tabs": None}}), GOOD_AGENTS),       # null tabs
        (json.dumps({"result": {"tabs": [1]}}), GOOD_AGENTS),        # not objects
        (GOOD_TABS, json.dumps({"result": {}})),                     # missing agents
        (GOOD_TABS, json.dumps({"result": {"agents": None}})),       # null agents
        (GOOD_TABS, json.dumps({"result": {"agents": {"a": 1}}})),   # not a list
    ],
)
def test_malformed_herdr_lookup_is_invalid_not_missing(monkeypatch, tabs_stdout, agents_stdout):
    _fake_herdr(monkeypatch, tabs_stdout, agents_stdout)
    with pytest.raises(PaneInvalid, match="unexpected herdr"):
        pane_round.fetch_live("w1")
    # ...so a configured pane never falls back to headless on it.
    with pytest.raises(PaneInvalid):
        _select(fetch=lambda: pane_round.fetch_live("w1"))


def test_a_validated_empty_lookup_is_missing(monkeypatch):
    _fake_herdr(monkeypatch, GOOD_TABS, GOOD_AGENTS)
    assert pane_round.fetch_live("w1") == ([], [])
    out = _select(fetch=lambda: pane_round.fetch_live("w1"))
    assert out["reviewer"] == "headless" and out["configured_missing"] is True


FOREIGN_AGENTS = AGENTS + [
    _agent("w2:p8", "w2:t9", kind="codex", name="critic", session="far"),
]


@pytest.mark.parametrize("identity", ["critic", "w2:p9"])
def test_a_named_target_in_another_workspace_is_refused(identity):
    with pytest.raises(PaneInvalid, match="outside this workspace"):
        resolve_pane(identity, workspace_id="w1", tabs=TABS, agents=FOREIGN_AGENTS)
    with pytest.raises(PaneInvalid, match="outside this workspace"):
        _select(named=identity, fetch=_fetch(agents=FOREIGN_AGENTS))


def test_a_local_tab_label_wins_over_a_foreign_agent_name():
    tabs = TABS + [_tab("w1:t5", "critic")]
    agents = FOREIGN_AGENTS + [_agent("w1:p6", "w1:t5", kind="claude", session="loc")]
    assert resolve_pane("critic", workspace_id="w1", tabs=tabs, agents=agents)["pane_id"] == "w1:p6"
