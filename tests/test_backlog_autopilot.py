from __future__ import annotations

from datetime import date
from pathlib import Path

from scripts.backlog_autopilot import (
    COPILOT_ACTOR_ID,
    AgentPrCapacity,
    IssueCandidate,
    _fetch_paginated,
    _is_ba_doc_path,
    assign_issue_to_copilot,
    capacity_bounded_assignment_count,
    compute_budget_status,
    compute_mix_report,
    fallback_priority_score,
    load_open_agent_pr_capacity,
    normalize_open_issue_priorities,
    normalize_priority_labels,
    parse_args,
    parse_blocking_refs,
    parse_closing_refs,
    select_issues,
)


def _issue(
    number: int,
    labels: set[str],
    assignees: set[str] | None = None,
    body: str = "",
) -> IssueCandidate:
    return IssueCandidate(
        number=number,
        title=f"Issue {number}",
        labels=labels,
        assignees=assignees or set(),
        url=f"https://example.invalid/{number}",
        body=body,
    )


def test_budget_status_allows_when_spend_below_pacing_target() -> None:
    status = compute_budget_status(
        today=date(2026, 6, 15),
        monthly_budget_usd=300.0,
        month_spend_used_usd=50.0,
        reserve_ratio=0.25,
    )
    assert status.allowed_today > 50.0
    assert status.can_spend is True


def test_budget_status_blocks_when_spend_above_pacing_target() -> None:
    status = compute_budget_status(
        today=date(2026, 6, 5),
        monthly_budget_usd=300.0,
        month_spend_used_usd=120.0,
        reserve_ratio=0.25,
    )
    assert status.can_spend is False


def test_select_issues_assigns_must_before_should_and_excludes_others() -> None:
    # Auto-assignment is MoSCoW-driven: Must ranks above Should, and
    # Could/Won't/untagged/epic are never auto-assigned.
    issues = [
        _issue(1, {"moscow:should"}),
        _issue(2, {"moscow:could"}),  # not auto-eligible
        _issue(3, {"moscow:must"}),
        _issue(4, {"moscow:wont"}),  # not auto-eligible
        _issue(5, {"epic", "moscow:must"}),  # epics are trackers, excluded
        _issue(6, set()),  # untagged, excluded
    ]
    selected = select_issues(issues, max_new_assignments=5)
    assert [issue.number for issue in selected] == [3, 1]


def test_select_issues_excludes_no_autopilot_label() -> None:
    # `no-autopilot` gates approval-gated / human-design work out of the fleet.
    issues = [
        _issue(1, {"moscow:must", "no-autopilot"}),
        _issue(2, {"moscow:should"}),
    ]
    selected = select_issues(issues, max_new_assignments=5)
    assert [issue.number for issue in selected] == [2]


def test_parse_blocking_refs_reads_blocked_by_and_depends_on() -> None:
    body = "Foo.\nBlocked by #686.\nAlso depends on #700.\nsee #5 for context."
    assert parse_blocking_refs(body) == {686, 700}


def test_parse_blocking_refs_empty_when_no_dependency() -> None:
    assert parse_blocking_refs("Just a plain issue mentioning #5.") == set()


def test_select_issues_skips_issue_blocked_by_open_issue() -> None:
    # #10 depends on #9, and #9 is still open in this snapshot -> hold #10 back.
    issues = [
        _issue(9, {"moscow:must"}),
        _issue(10, {"moscow:must"}, body="Depends on #9."),
    ]
    selected = select_issues(issues, max_new_assignments=5)
    assert [issue.number for issue in selected] == [9]


def test_select_issues_assigns_when_blocker_is_closed() -> None:
    # #9 is absent from the snapshot (closed) -> #10's dependency is met.
    issues = [_issue(10, {"moscow:must"}, body="Blocked by #9.")]
    selected = select_issues(issues, max_new_assignments=5)
    assert [issue.number for issue in selected] == [10]


def test_select_issues_excludes_blocked_label() -> None:
    # `blocked` gates an issue whose prerequisite is not yet done.
    issues = [
        _issue(1, {"moscow:must", "blocked"}),
        _issue(2, {"moscow:should"}),
    ]
    selected = select_issues(issues, max_new_assignments=5)
    assert [issue.number for issue in selected] == [2]


def test_parse_closing_refs_reads_closing_keywords() -> None:
    body = "Work.\nCloses #1055\nfixes #7\nresolved #9\nsee #3 for context."
    assert parse_closing_refs(body) == {1055, 7, 9}


def test_select_issues_skips_issue_with_open_linked_pr() -> None:
    # #5 already has an open PR (Closes #5) -> do not re-dispatch it; #6 is free.
    issues = [_issue(5, {"moscow:must"}), _issue(6, {"moscow:must"})]
    selected = select_issues(issues, max_new_assignments=5, issues_with_open_prs={5})
    assert [issue.number for issue in selected] == [6]


def test_select_issues_security_floats_to_top_within_tier() -> None:
    # Security floor: within a MoSCoW tier the top security item is never starved.
    issues = [
        _issue(10, {"moscow:must"}),
        _issue(11, {"moscow:must", "security"}),
    ]
    selected = select_issues(issues, max_new_assignments=1)
    assert [issue.number for issue in selected] == [11]


def test_select_issues_prefers_oldest_within_same_tier() -> None:
    # Within one MoSCoW tier, the oldest (lowest-numbered) issues go first so
    # agents drain the backlog bottom-up rather than grabbing the newest.
    issues = [
        _issue(300, {"moscow:should"}),
        _issue(100, {"moscow:should"}),
        _issue(200, {"moscow:should"}),
    ]
    selected = select_issues(issues, max_new_assignments=2)
    assert [issue.number for issue in selected] == [100, 200]


def test_select_issues_skips_assigned_issues() -> None:
    issues = [
        _issue(10, {"moscow:must"}, {"someone"}),
        _issue(11, {"moscow:should"}),
    ]
    selected = select_issues(issues, max_new_assignments=2)
    assert [issue.number for issue in selected] == [11]


def test_select_issues_falls_back_to_could_when_no_must_or_should() -> None:
    # Idle fallback: when nothing in the Must/Should tier is dispatchable, the
    # autopilot relaxes to the next most valuable tier (Could) rather than idle.
    issues = [
        _issue(1, {"moscow:could"}),
        _issue(2, {"moscow:could"}),
    ]
    selected = select_issues(issues, max_new_assignments=1)
    # Oldest Could first, consistent with primary-tier ordering.
    assert [issue.number for issue in selected] == [1]


def test_select_issues_does_not_use_fallback_when_primary_available() -> None:
    # Could work must never be picked while Must/Should work is dispatchable.
    issues = [
        _issue(1, {"moscow:could"}),
        _issue(2, {"moscow:should"}),
    ]
    selected = select_issues(issues, max_new_assignments=5)
    assert [issue.number for issue in selected] == [2]


def test_select_issues_fallback_disabled_returns_empty() -> None:
    # With the fallback gate off, an all-Could backlog yields nothing.
    issues = [_issue(1, {"moscow:could"})]
    selected = select_issues(issues, max_new_assignments=5, allow_idle_fallback=False)
    assert selected == []


def test_select_issues_fallback_still_excludes_wont_untagged_and_gated() -> None:
    # The fallback tier relaxes exactly one rung (Could). Won't, untagged, and
    # excluded-label work stay ineligible even when nothing else is available.
    issues = [
        _issue(1, {"moscow:wont"}),
        _issue(2, set()),  # untagged
        _issue(3, {"moscow:could", "no-autopilot"}),
        _issue(4, {"moscow:could", "epic"}),
        _issue(5, {"moscow:could", "blocked"}),
    ]
    selected = select_issues(issues, max_new_assignments=5)
    assert selected == []


def test_select_issues_fallback_respects_assignment_and_dependency_blocks() -> None:
    # Fallback Could work is still skipped when assigned or blocked by an open
    # issue, exactly like the primary tier.
    issues = [
        _issue(10, {"moscow:could"}, {"someone"}),
        _issue(11, {"moscow:could"}, body="Blocked by #12."),
        _issue(12, {"moscow:could"}),
    ]
    selected = select_issues(issues, max_new_assignments=5)
    # #10 assigned, #11 blocked by open #12 -> only #12 is dispatchable.
    assert [issue.number for issue in selected] == [12]


def test_fallback_priority_score_ranks_could_and_gates_others() -> None:
    assert fallback_priority_score({"moscow:could"}) > 0
    # Security and priority hints refine ordering within the Could tier.
    assert fallback_priority_score({"moscow:could", "security"}) > fallback_priority_score({"moscow:could"})
    assert fallback_priority_score({"moscow:could", "priority:now"}) > fallback_priority_score({"moscow:could"})
    # Non-Could and gated labels score 0.
    assert fallback_priority_score({"moscow:should"}) == 0
    assert fallback_priority_score({"moscow:wont"}) == 0
    assert fallback_priority_score(set()) == 0
    assert fallback_priority_score({"moscow:could", "no-autopilot"}) == 0


def test_no_idle_fallback_flag_defaults_to_enabled() -> None:
    # The idle fallback is on by default; --no-idle-fallback opts out.
    argv = [
        "backlog_autopilot",
        "--owner",
        "o",
        "--repo",
        "r",
        "--monthly-budget-usd",
        "200",
        "--month-spend-used-usd",
        "0",
    ]
    import sys

    original = sys.argv
    try:
        sys.argv = argv
        assert parse_args().no_idle_fallback is False
        sys.argv = [*argv, "--no-idle-fallback"]
        assert parse_args().no_idle_fallback is True
    finally:
        sys.argv = original


def test_assign_issue_to_copilot_adds_actor_id(monkeypatch) -> None:
    calls: list[tuple[str, dict[str, object]]] = []

    def fake_graphql(*, token: str, query: str, variables: dict[str, object]) -> dict[str, object]:
        calls.append((query, variables))
        if "query AssignableIssue" in query:
            return {
                "repository": {
                    "issue": {
                        "id": "I_123",
                        "assignees": {"nodes": [{"id": "U_1", "login": "Hardcoreprawn"}]},
                    }
                }
            }
        return {"replaceActorsForAssignable": {"__typename": "ReplaceActorsForAssignablePayload"}}

    monkeypatch.setattr("scripts.backlog_autopilot._github_graphql", fake_graphql)

    assign_issue_to_copilot(token="t", owner="o", repo="r", issue_number=850)

    assert len(calls) == 2
    mutation_variables = calls[1][1]
    assert mutation_variables["input"] == {
        "assignableId": "I_123",
        "actorIds": ["U_1", COPILOT_ACTOR_ID],
    }


def test_assign_issue_to_copilot_noop_when_already_assigned(monkeypatch) -> None:
    calls: list[str] = []

    def fake_graphql(*, token: str, query: str, variables: dict[str, object]) -> dict[str, object]:
        calls.append(query)
        return {
            "repository": {
                "issue": {
                    "id": "I_123",
                    "assignees": {"nodes": [{"id": COPILOT_ACTOR_ID, "login": "Copilot"}]},
                }
            }
        }

    monkeypatch.setattr("scripts.backlog_autopilot._github_graphql", fake_graphql)

    assign_issue_to_copilot(token="t", owner="o", repo="r", issue_number=850)

    assert len(calls) == 1


def test_max_open_work_prs_default_enforces_wip_limit(monkeypatch) -> None:
    # WIP limit contract: the autopilot must not start new agent work beyond
    # 5 concurrent open agent work PRs. This default is the enforced ceiling when
    # the AUTOPILOT_MAX_OPEN_WORK_PRS repo variable is unset.
    monkeypatch.setattr(
        "sys.argv",
        [
            "backlog_autopilot",
            "--owner",
            "o",
            "--repo",
            "r",
            "--monthly-budget-usd",
            "200",
            "--month-spend-used-usd",
            "0",
        ],
    )
    args = parse_args()
    assert args.max_open_work_prs == 5


def test_workflow_fallback_matches_work_lane_default() -> None:
    workflow = Path(__file__).parents[1] / ".github" / "workflows" / "backlog-autopilot.yml"
    content = workflow.read_text(encoding="utf-8")
    assert "vars.AUTOPILOT_MAX_OPEN_WORK_PRS || '5'" in content
    assert "AUTOPILOT_MAX_OPEN_AUTOPILOT_PRS" not in content


def test_open_agent_pr_capacity_separates_verified_ba_docs(monkeypatch) -> None:
    open_prs = [
        {
            "number": 1,
            "user": {"login": "Copilot"},
            "draft": True,
            "title": "fix: agent draft",
            "labels": [],
        },
        {
            "number": 2,
            "user": {"login": "Hardcoreprawn"},
            "draft": False,
            "title": "fix: owner-orchestrated agent",
            "labels": [{"name": "agent-origin"}],
        },
        {
            "number": 3,
            "user": {"login": "Copilot"},
            "draft": False,
            "title": "BA documentation",
            "labels": [{"name": "ba-docs-only"}],
        },
        {
            "number": 4,
            "user": {"login": "Hardcoreprawn"},
            "draft": False,
            "title": "[WIP] mixed files are work",
            "labels": [{"name": "ba-docs-only"}],
        },
        {
            "number": 5,
            "user": {"login": "Hardcoreprawn"},
            "draft": False,
            "title": "docs: human-only",
            "labels": [],
        },
        {
            "number": 6,
            "user": {"login": "dependabot[bot]"},
            "draft": False,
            "title": "deps: bump",
            "labels": [{"name": "agent-origin"}],
        },
        {
            "number": 7,
            "user": {"login": "Copilot"},
            "draft": False,
            "title": "docs: not opted in to BA lane",
            "labels": [],
        },
        {
            "number": 8,
            "user": {"login": "Hardcoreprawn"},
            "draft": False,
            "title": "mislabelled docs lane",
            "labels": [{"name": "agent-origin"}, {"name": "ba-docs-only"}],
        },
    ]

    def fake_api(*, token: str, method: str, path: str) -> dict[str, int]:
        changed_files = {"/pulls/3": 1, "/pulls/4": 2, "/pulls/8": 1}
        for suffix, count in changed_files.items():
            if path.endswith(suffix):
                return {"changed_files": count}
        raise AssertionError(f"unexpected path: {path}")

    def fake_fetch(token: str, path: str) -> list[dict[str, object]]:
        if path.endswith("/pulls?state=open"):
            return open_prs
        if path.endswith("/pulls/3/files"):
            return [{"filename": "docs/adr/0001-example.md", "status": "modified"}]
        if path.endswith("/pulls/4/files"):
            return [
                {"filename": "docs/adr/0001-example.md", "status": "modified"},
                {"filename": "tests/test_example.py", "status": "modified"},
            ]
        if path.endswith("/pulls/8/files"):
            return [{"filename": "README.md", "status": "modified"}]
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(
        "scripts.backlog_autopilot._fetch_paginated",
        fake_fetch,
    )
    monkeypatch.setattr("scripts.backlog_autopilot._github_api", fake_api)

    capacity = load_open_agent_pr_capacity(token="t", owner="o", repo="r")

    assert capacity == AgentPrCapacity(work=5, ba_docs=1)


def test_ba_docs_label_requires_complete_file_metadata(monkeypatch) -> None:
    import pytest

    open_prs = [
        {
            "number": 9,
            "user": {"login": "Hardcoreprawn"},
            "title": "BA documentation",
            "labels": [{"name": "agent-origin"}, {"name": "ba-docs-only"}],
        }
    ]

    monkeypatch.setattr(
        "scripts.backlog_autopilot._github_api",
        lambda **_kwargs: {"changed_files": 1},
    )

    def fake_fetch(token: str, path: str) -> list[dict[str, object]]:
        if path.endswith("/pulls?state=open"):
            return open_prs
        return [{}]

    monkeypatch.setattr("scripts.backlog_autopilot._fetch_paginated", fake_fetch)

    with pytest.raises(RuntimeError, match="filename"):
        load_open_agent_pr_capacity(token="t", owner="o", repo="r")


def test_capacity_gate_enforces_independent_work_and_ba_docs_limits() -> None:
    for ba_docs in (0, 1):
        assert (
            capacity_bounded_assignment_count(
                AgentPrCapacity(work=4, ba_docs=ba_docs), requested_assignments=2, max_work_prs=5
            )
            == 1
        )
        assert (
            capacity_bounded_assignment_count(
                AgentPrCapacity(work=5, ba_docs=ba_docs), requested_assignments=2, max_work_prs=5
            )
            == 0
        )
        assert (
            capacity_bounded_assignment_count(
                AgentPrCapacity(work=6, ba_docs=ba_docs), requested_assignments=2, max_work_prs=5
            )
            == 0
        )

    assert (
        capacity_bounded_assignment_count(AgentPrCapacity(work=0, ba_docs=2), requested_assignments=2, max_work_prs=5)
        == 0
    )
    assert (
        capacity_bounded_assignment_count(AgentPrCapacity(work=5, ba_docs=0), requested_assignments=2, max_work_prs=6)
        == 0
    )


def test_open_pr_metadata_failure_is_not_an_empty_queue(monkeypatch) -> None:
    import pytest

    monkeypatch.setattr("scripts.backlog_autopilot._fetch_paginated", lambda token, path: None)
    with pytest.raises(RuntimeError, match="expected a list"):
        load_open_agent_pr_capacity(token="t", owner="o", repo="r")


def test_paginated_pr_metadata_rejects_nonlists_and_malformed_items(monkeypatch) -> None:
    import pytest

    for response, error_message in (("bad response", "non-list"), ([{}, None], "malformed")):
        monkeypatch.setattr(
            "scripts.backlog_autopilot._github_api",
            lambda response=response, **_kwargs: response,
        )
        with pytest.raises(RuntimeError, match=error_message):
            _fetch_paginated("t", "/repos/o/r/pulls")

    monkeypatch.setattr("scripts.backlog_autopilot._github_api", lambda **_kwargs: [])
    assert _fetch_paginated("t", "/repos/o/r/pulls") == []


def test_paginated_pr_metadata_reads_every_page(monkeypatch) -> None:
    batches = [[{"number": number} for number in range(100)], [{"number": 101}]]
    calls = 0

    def fake_api(**_kwargs: object) -> list[dict[str, int]]:
        nonlocal calls
        batch = batches[calls]
        calls += 1
        return batch

    monkeypatch.setattr("scripts.backlog_autopilot._github_api", fake_api)

    assert len(_fetch_paginated("t", "/repos/o/r/pulls")) == 101
    assert calls == 2


def test_missing_pr_labels_fail_closed(monkeypatch) -> None:
    import pytest

    monkeypatch.setattr(
        "scripts.backlog_autopilot._fetch_paginated",
        lambda token, path: [{"number": 12, "user": {"login": "Hardcoreprawn"}, "title": "manual PR"}],
    )
    with pytest.raises(RuntimeError, match="labels metadata"):
        load_open_agent_pr_capacity(token="t", owner="o", repo="r")


def test_incomplete_open_pr_metadata_fails_closed(monkeypatch) -> None:
    import pytest

    invalid_prs = [
        (None, "malformed open PR"),
        ({"number": 0, "user": {"login": "Copilot"}, "title": "a", "labels": []}, "valid number"),
        ({"number": 1, "user": None, "title": "a", "labels": []}, "author metadata"),
        ({"number": 1, "user": {"login": "Copilot"}, "title": None, "labels": []}, "title metadata"),
        (
            {"number": 1, "user": {"login": "Copilot"}, "title": "a", "labels": [{}]},
            "malformed labels",
        ),
    ]
    for pr, error_message in invalid_prs:
        monkeypatch.setattr(
            "scripts.backlog_autopilot._fetch_paginated",
            lambda token, path, pr=pr: [pr],
        )
        with pytest.raises(RuntimeError, match=error_message):
            load_open_agent_pr_capacity(token="t", owner="o", repo="r")


def test_ba_doc_path_allowlist_handles_diagrams_and_unsafe_paths() -> None:
    assert _is_ba_doc_path("docs/diagrams/architecture.mmd")
    assert not _is_ba_doc_path("docs/diagrams/architecture.txt")
    assert not _is_ba_doc_path("docs/../README.md")
    assert not _is_ba_doc_path("/docs/architecture.md")
    assert not _is_ba_doc_path("README.md")


def test_ba_docs_metadata_errors_and_empty_file_list_fail_closed(monkeypatch) -> None:
    import pytest

    open_pr = {
        "number": 16,
        "user": {"login": "Hardcoreprawn"},
        "title": "BA docs",
        "labels": [{"name": "agent-origin"}, {"name": "ba-docs-only"}],
    }

    def capacity_for(details: object, files: list[dict[str, object]]) -> AgentPrCapacity:
        monkeypatch.setattr(
            "scripts.backlog_autopilot._fetch_paginated",
            lambda token, path: [open_pr] if path.endswith("/pulls?state=open") else files,
        )
        monkeypatch.setattr("scripts.backlog_autopilot._github_api", lambda **_kwargs: details)
        return load_open_agent_pr_capacity(token="t", owner="o", repo="r")

    for details, files, error_message in (
        (None, [], "pull request details"),
        ({}, [], "changed-file count"),
        ({"changed_files": True}, [], "changed-file count"),
        ({"changed_files": 2}, [{"filename": "docs/guide.md", "status": "modified"}], "mismatch"),
        (
            {"changed_files": 1},
            [{"filename": "docs/guide.md", "previous_filename": 42, "status": "modified"}],
            "malformed previous filename",
        ),
        ({"changed_files": 1}, [{"filename": "docs/guide.md"}], "file status"),
    ):
        with pytest.raises(RuntimeError, match=error_message):
            capacity_for(details, files)

    assert capacity_for({"changed_files": 0}, []) == AgentPrCapacity(work=1, ba_docs=0)


def test_changed_file_api_error_propagates(monkeypatch) -> None:
    import pytest

    def failing_api(**_kwargs: object) -> None:
        raise RuntimeError("GitHub API error")

    def fake_fetch(token: str, path: str) -> list[dict[str, object]]:
        if path.endswith("/pulls?state=open"):
            return [
                {
                    "number": 13,
                    "user": {"login": "Hardcoreprawn"},
                    "title": "BA documentation",
                    "labels": [{"name": "agent-origin"}, {"name": "ba-docs-only"}],
                }
            ]
        return [{"filename": "docs/adr/0001-example.md"}]

    monkeypatch.setattr("scripts.backlog_autopilot._fetch_paginated", fake_fetch)
    monkeypatch.setattr("scripts.backlog_autopilot._github_api", failing_api)
    with pytest.raises(RuntimeError, match="GitHub API error"):
        load_open_agent_pr_capacity(token="t", owner="o", repo="r")


def test_renamed_runtime_file_cannot_enter_ba_docs_lane(monkeypatch) -> None:
    open_pr = {
        "number": 14,
        "user": {"login": "Hardcoreprawn"},
        "title": "Rename runtime file into docs",
        "labels": [{"name": "agent-origin"}, {"name": "ba-docs-only"}],
        "changed_files": 1,
    }

    monkeypatch.setattr(
        "scripts.backlog_autopilot._fetch_paginated",
        lambda token, path: (
            [open_pr]
            if path.endswith("/pulls?state=open")
            else [{"filename": "docs/tool.md", "previous_filename": "scripts/tool.py", "status": "renamed"}]
        ),
    )
    monkeypatch.setattr(
        "scripts.backlog_autopilot._github_api",
        lambda **_kwargs: {"changed_files": 1},
    )

    capacity = load_open_agent_pr_capacity(token="t", owner="o", repo="r")

    assert capacity == AgentPrCapacity(work=1, ba_docs=0)


def test_renamed_file_without_previous_path_fails_closed(monkeypatch) -> None:
    import pytest

    open_pr = {
        "number": 15,
        "user": {"login": "Hardcoreprawn"},
        "title": "Rename into docs",
        "labels": [{"name": "agent-origin"}, {"name": "ba-docs-only"}],
        "changed_files": 1,
    }

    monkeypatch.setattr(
        "scripts.backlog_autopilot._fetch_paginated",
        lambda token, path: (
            [open_pr] if path.endswith("/pulls?state=open") else [{"filename": "docs/tool.md", "status": "renamed"}]
        ),
    )
    monkeypatch.setattr(
        "scripts.backlog_autopilot._github_api",
        lambda **_kwargs: {"changed_files": 1},
    )

    with pytest.raises(RuntimeError, match="previous filename"):
        load_open_agent_pr_capacity(token="t", owner="o", repo="r")


def test_mix_report_classifies_planned_vs_unplanned_and_delivery_vs_operations() -> None:
    issues = [
        _issue(1, {"enhancement"}),  # planned delivery
        _issue(2, {"discovered", "enhancement"}),  # unplanned delivery
        _issue(3, {"tech-debt"}),  # planned operations
        _issue(4, {"discovered", "security"}),  # unplanned operations + security
        _issue(5, {"epic"}),  # unclassified
    ]

    mix = compute_mix_report(issues)

    assert mix.total == 5
    assert mix.planned_delivery == 1
    assert mix.unplanned_delivery == 1
    assert mix.planned_operations == 1
    assert mix.unplanned_operations == 1
    assert mix.unclassified == 1
    assert mix.security == 1
    assert mix.security_share == 0.2


def test_mix_report_operations_label_wins_when_issue_matches_both_facets() -> None:
    # An issue carrying both an operations label and a delivery label is
    # counted once, as operations — operations/security work is the facet
    # the balance rule exists to protect from being crowded out.
    issues = [_issue(1, {"security", "enhancement"})]

    mix = compute_mix_report(issues)

    assert mix.planned_operations == 1
    assert mix.planned_delivery == 0


def test_mix_report_empty_snapshot_has_zero_security_share() -> None:
    mix = compute_mix_report([])

    assert mix.total == 0
    assert mix.security_share == 0.0


def test_normalize_priority_labels_adds_backlog_for_active_issue_without_priority() -> None:
    normalized = normalize_priority_labels({"moscow:should"})
    assert normalized == {"moscow:should", "priority:backlog"}


def test_normalize_priority_labels_keeps_highest_priority_when_multiple_present() -> None:
    normalized = normalize_priority_labels({"moscow:must", "priority:next", "priority:backlog"})
    assert normalized == {"moscow:must", "priority:next"}


def test_normalize_priority_labels_skips_epics_and_wont_items() -> None:
    assert normalize_priority_labels({"epic"}) == {"epic"}
    assert normalize_priority_labels({"moscow:wont"}) == {"moscow:wont"}


def test_normalize_open_issue_priorities_updates_labels_via_api_when_not_dry_run(monkeypatch) -> None:
    calls: list[tuple[str, str, dict[str, object]]] = []

    def fake_api(*, token: str, method: str, path: str, body: dict[str, object] | None = None) -> dict[str, object]:
        calls.append((method, path, body or {}))
        if method == "GET":
            labels = (
                ["moscow:should", "priority:backlog", "concurrent"]
                if path.endswith("/1")
                else ["priority:now", "security"]
            )
            return {"labels": [{"name": label} for label in labels]}
        return {}

    monkeypatch.setattr("scripts.backlog_autopilot._github_api", fake_api)
    issues = [
        _issue(1, {"moscow:should", "", " "}),
        _issue(2, {"moscow:must", "priority:now"}),
        _issue(3, {"priority:now", "priority:backlog", "security"}),
    ]

    normalized = normalize_open_issue_priorities(
        issues=issues,
        token="t",
        owner="o",
        repo="r",
        dry_run=False,
    )

    assert normalized[0].labels == {"moscow:should", "priority:backlog", "concurrent"}
    assert normalized[1].labels == {"moscow:must", "priority:now"}
    assert calls == [
        (
            "POST",
            "/repos/o/r/issues/1/labels",
            {"labels": ["priority:backlog"]},
        ),
        ("GET", "/repos/o/r/issues/1", {}),
        ("DELETE", "/repos/o/r/issues/3/labels/priority%3Abacklog", {}),
        ("GET", "/repos/o/r/issues/3", {}),
    ]


def test_priority_normalization_rejects_concurrent_priority_loss(monkeypatch) -> None:
    import pytest

    def fake_api(**kwargs):
        return {"labels": [{"name": "security"}]}

    monkeypatch.setattr("scripts.backlog_autopilot._github_api", fake_api)
    with pytest.raises(RuntimeError, match="priority labels changed"):
        normalize_open_issue_priorities(
            issues=[_issue(1, {"priority:now", "priority:next"})],
            token="t",
            owner="o",
            repo="r",
            dry_run=False,
        )


def test_priority_normalization_accepts_verified_already_removed_label(monkeypatch) -> None:
    from urllib.error import HTTPError

    def fake_api(**kwargs):
        if kwargs["method"] == "DELETE":
            raise RuntimeError("GitHub API error") from HTTPError("url", 404, "Not Found", {}, None)
        return {"labels": [{"name": "priority:now"}, {"name": "security"}]}

    monkeypatch.setattr("scripts.backlog_autopilot._github_api", fake_api)
    normalized = normalize_open_issue_priorities(
        issues=[_issue(1, {"priority:now", "priority:next"})],
        token="t",
        owner="o",
        repo="r",
        dry_run=False,
    )
    assert normalized[0].labels == {"priority:now", "security"}


def test_priority_normalization_dry_run_never_writes(monkeypatch) -> None:
    def unexpected_api(**kwargs):
        raise AssertionError("dry run must not write labels")

    monkeypatch.setattr("scripts.backlog_autopilot._github_api", unexpected_api)
    normalized = normalize_open_issue_priorities(
        issues=[_issue(1, {"security"})], token="t", owner="o", repo="r", dry_run=True
    )
    assert normalized[0].labels == {"security", "priority:backlog"}
