"""Budget-paced GitHub issue autopilot dispatcher.

This script selects a bounded number of open issues and (optionally) assigns
Copilot to them, while respecting pacing and quality guardrails.
"""

from __future__ import annotations

import argparse
import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any
from urllib import error, parse, request

COPILOT_ACTOR_ID = "BOT_kgDOC9w8XQ"
AGENT_ORIGIN_LABEL = "agent-origin"
BA_DOCS_ONLY_LABEL = "ba-docs-only"
MAX_OPEN_WORK_PRS = 5
MAX_OPEN_BA_DOCS_PRS = 1
DOCS_DIAGRAM_EXTENSIONS = frozenset({".drawio", ".mmd", ".puml", ".png", ".svg"})


def _copilot_actor_id() -> str:
    return os.getenv("AUTOPILOT_COPILOT_ACTOR_ID", COPILOT_ACTOR_ID).strip() or COPILOT_ACTOR_ID


@dataclass(frozen=True)
class BudgetStatus:
    allowed_today: float
    spent: float
    can_spend: bool


@dataclass(frozen=True)
class IssueCandidate:
    number: int
    title: str
    labels: set[str]
    assignees: set[str]
    url: str
    body: str = ""


@dataclass(frozen=True)
class Config:
    owner: str
    repo: str
    token: str
    dry_run: bool
    monthly_budget_usd: float
    month_spend_used_usd: float
    reserve_ratio: float
    max_new_assignments: int
    max_open_work_prs: int
    allow_idle_fallback: bool


@dataclass(frozen=True)
class AgentPrCapacity:
    work: int
    ba_docs: int


def capacity_bounded_assignment_count(
    capacity: AgentPrCapacity,
    *,
    requested_assignments: int,
    max_work_prs: int,
) -> int:
    if capacity.ba_docs > MAX_OPEN_BA_DOCS_PRS:
        return 0
    work_limit = min(max_work_prs, MAX_OPEN_WORK_PRS)
    remaining_slots = max(0, work_limit - capacity.work)
    return min(max(0, requested_assignments), remaining_slots)


def _days_in_month(today: date) -> int:
    next_month = date(today.year + 1, 1, 1) if today.month == 12 else date(today.year, today.month + 1, 1)
    return (next_month - date(today.year, today.month, 1)).days


def compute_budget_status(
    *,
    today: date,
    monthly_budget_usd: float,
    month_spend_used_usd: float,
    reserve_ratio: float,
) -> BudgetStatus:
    automation_budget = monthly_budget_usd * max(0.0, 1.0 - reserve_ratio)
    month_days = _days_in_month(today)
    allowed_today = automation_budget * (today.day / month_days)
    allowed_today_rounded = round(allowed_today, 2)
    return BudgetStatus(
        allowed_today=allowed_today_rounded,
        spent=month_spend_used_usd,
        can_spend=month_spend_used_usd < allowed_today_rounded,
    )


# Labels that exclude an issue from autopilot auto-assignment:
#   epic         — trackers spanning many PRs, not a single agent task
#   no-autopilot — manual gate for work that needs human design/approval
#                  (infra, OpenTofu, CI/CD, workflows) or can't be validated
#                  autonomously right now
#   blocked      — a prerequisite is not yet done; do not start out of order
_AUTOPILOT_EXCLUDED_LABELS = frozenset({"epic", "no-autopilot", "blocked"})
_PRIORITY_LABEL_ORDER = ("priority:now", "priority:next", "priority:backlog")
_PRIORITY_LABELS = frozenset(_PRIORITY_LABEL_ORDER)


def issue_priority_score(labels: set[str]) -> int:
    """Score an issue for autopilot eligibility (higher = assigned sooner).

    Auto-assignment is MoSCoW-driven: only ``moscow:must`` and ``moscow:should``
    are eligible. ``moscow:could`` / ``moscow:wont`` / untagged issues score 0
    and are never auto-assigned, and any issue carrying an excluded label
    (see ``_AUTOPILOT_EXCLUDED_LABELS``) is skipped. Security floats to the top
    of its MoSCoW tier (floor: the top security item is never starved).
    ``priority:*`` labels only refine ordering within a tier; ``discovered`` is
    provenance-only and no longer affects the score.
    """
    # Epics and human-gated (`no-autopilot`) work are never auto-assigned.
    if labels & _AUTOPILOT_EXCLUDED_LABELS:
        return 0
    if "moscow:must" in labels:
        score = 2000
    elif "moscow:should" in labels:
        score = 1000
    else:
        return 0
    # Security floor: lift the top security item to the front of its tier.
    if "security" in labels:
        score += 500
    # Legacy priority hints refine ordering within a MoSCoW tier.
    if "priority:now" in labels:
        score += 100
    elif "priority:next" in labels:
        score += 50
    return score


def fallback_priority_score(labels: set[str]) -> int:
    """Score an issue for the idle-fallback tier (next-most-valuable work).

    This tier is only consulted when no ``moscow:must`` / ``moscow:should``
    issue is eligible, so the fleet does not sit idle with budget available.
    It relaxes exactly one MoSCoW rung — ``moscow:could`` — and keeps every
    other safety gate intact: the excluded labels (``epic`` / ``no-autopilot``
    / ``blocked``) still score 0, and ``moscow:wont`` and untagged issues stay
    ineligible (``wont`` is an explicit do-not-do; untagged work is unrated and
    must not be picked up autonomously). Security and ``priority:*`` refine
    ordering within the tier exactly as in the primary scorer.
    """
    if labels & _AUTOPILOT_EXCLUDED_LABELS:
        return 0
    if "moscow:could" not in labels:
        return 0
    score = 500
    if "security" in labels:
        score += 500
    if "priority:now" in labels:
        score += 100
    elif "priority:next" in labels:
        score += 50
    return score


def normalize_priority_labels(labels: set[str]) -> set[str]:
    """Normalize active issue priority labels to a single priority:* value.

    Active work items should always carry exactly one ``priority:*`` label for
    consistent board ordering and autopilot ranking. Epics and explicit
    ``moscow:wont`` items are excluded from normalization.
    """
    if "epic" in labels or "moscow:wont" in labels:
        return set(labels)

    chosen_priority = next((label for label in _PRIORITY_LABEL_ORDER if label in labels), "priority:backlog")
    normalized = {label for label in labels if label.strip() and label not in _PRIORITY_LABELS}
    normalized.add(chosen_priority)
    return normalized


def _update_priority_labels(
    *, token: str, owner: str, repo: str, issue_number: int, before: set[str], after: set[str]
) -> set[str]:
    path = f"/repos/{owner}/{repo}/issues/{issue_number}/labels"
    added = (after - before) & _PRIORITY_LABELS
    if added:
        _github_api(token=token, method="POST", path=path, body={"labels": sorted(added)})
    for label in sorted((before - after) & _PRIORITY_LABELS):
        try:
            _github_api(token=token, method="DELETE", path=f"{path}/{parse.quote(label, safe='')}")
        except RuntimeError as exc:
            if not isinstance(exc.__cause__, error.HTTPError) or exc.__cause__.code != 404:
                raise
    current = _github_api(token=token, method="GET", path=f"/repos/{owner}/{repo}/issues/{issue_number}")
    labels = {label["name"] for label in current["labels"] if label["name"].strip()}
    if labels & _PRIORITY_LABELS != after & _PRIORITY_LABELS:
        raise RuntimeError(f"Issue #{issue_number} priority labels changed during normalization")
    return labels


def normalize_open_issue_priorities(
    *,
    issues: list[IssueCandidate],
    token: str,
    owner: str,
    repo: str,
    dry_run: bool,
) -> list[IssueCandidate]:
    """Return issues with normalized active-item priority labels.

    In non-dry runs, this also writes normalized labels back to GitHub.
    """
    normalized_issues: list[IssueCandidate] = []
    normalized_count = 0
    for issue in issues:
        normalized_labels = normalize_priority_labels(issue.labels)
        if normalized_labels != issue.labels:
            normalized_count += 1
            if not dry_run:
                normalized_labels = _update_priority_labels(
                    token=token,
                    owner=owner,
                    repo=repo,
                    issue_number=issue.number,
                    before=issue.labels,
                    after=normalized_labels,
                )
        normalized_issues.append(
            IssueCandidate(
                number=issue.number,
                title=issue.title,
                labels=normalized_labels,
                assignees=issue.assignees,
                url=issue.url,
                body=issue.body,
            )
        )
    mode = "dry-run" if dry_run else "write"
    print(f"priority_hygiene: normalized={normalized_count} mode={mode}")
    return normalized_issues


# Quadrant heuristics (#1010): Unplanned = carries `discovered` (found mid-work,
# usually urgent); Planned = does not. Operations/Delivery are derived from
# topical labels — an issue can match both facets (e.g. a discovered security
# bug is Unplanned+Operations); an issue matching neither facet is Unclassified
# rather than silently miscounted into one side.
_OPERATIONS_LABELS = frozenset(
    {
        "operations",
        "infra",
        "infrastructure",
        "ci",
        "ci-cd",
        "deployment",
        "tech-debt",
        "security",
        "observability",
        "refactor",
    }
)
_DELIVERY_LABELS = frozenset({"enhancement", "frontend", "pipeline", "billing", "export", "ux", "api", "eudr"})


@dataclass(frozen=True)
class MixReport:
    """Quadrant + security mix across a snapshot of open issues (#1010).

    Visibility only — this repo treats the 25%-per-quadrant balance as a
    soft, human-reviewed attractor, not a hard-blocked quota, so this report
    surfaces the mix without enforcing it.
    """

    total: int
    planned_delivery: int
    planned_operations: int
    unplanned_delivery: int
    unplanned_operations: int
    unclassified: int
    security: int

    @property
    def security_share(self) -> float:
        return self.security / self.total if self.total else 0.0

    def as_dict(self) -> dict[str, float | int]:
        return {
            "total": self.total,
            "planned_delivery": self.planned_delivery,
            "planned_operations": self.planned_operations,
            "unplanned_delivery": self.unplanned_delivery,
            "unplanned_operations": self.unplanned_operations,
            "unclassified": self.unclassified,
            "security": self.security,
            "security_share": round(self.security_share, 3),
        }


def compute_mix_report(issues: list[IssueCandidate]) -> MixReport:
    """Compute the quadrant + security mix for a snapshot of open issues."""
    planned_delivery = planned_operations = 0
    unplanned_delivery = unplanned_operations = 0
    unclassified = 0
    security = 0

    for issue in issues:
        if "security" in issue.labels:
            security += 1
        is_unplanned = "discovered" in issue.labels
        is_operations = bool(issue.labels & _OPERATIONS_LABELS)
        is_delivery = bool(issue.labels & _DELIVERY_LABELS)
        if is_operations:
            if is_unplanned:
                unplanned_operations += 1
            else:
                planned_operations += 1
        elif is_delivery:
            if is_unplanned:
                unplanned_delivery += 1
            else:
                planned_delivery += 1
        else:
            unclassified += 1

    return MixReport(
        total=len(issues),
        planned_delivery=planned_delivery,
        planned_operations=planned_operations,
        unplanned_delivery=unplanned_delivery,
        unplanned_operations=unplanned_operations,
        unclassified=unclassified,
        security=security,
    )


_BLOCKING_RE = re.compile(r"(?:blocked[\s-]*by|depends[\s-]*on)\s*:?\s*#(\d+)", re.IGNORECASE)


def parse_blocking_refs(body: str) -> set[int]:
    """Return the issue numbers this issue declares itself blocked by.

    Recognises the repo convention ``blocked by #N`` and ``depends on #N``
    (case-insensitive) in an issue body. If any referenced issue is still
    open, the issue is held back from auto-assignment so agents drain the
    backlog in dependency order instead of grabbing blocked work.
    """
    if not body:
        return set()
    return {int(match) for match in _BLOCKING_RE.findall(body)}


_CLOSING_RE = re.compile(r"\b(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?)\b\s*:?\s*#(\d+)", re.IGNORECASE)


def parse_closing_refs(body: str) -> set[int]:
    """Return issue numbers a PR body declares it will close.

    Recognises GitHub's closing keywords (``closes`` / ``fixes`` / ``resolves``
    and their tenses) followed by ``#N``. Used to skip auto-assigning an issue
    that already has an open PR against it, so the autopilot never re-dispatches
    work that is already in progress.
    """
    if not body:
        return set()
    return {int(match) for match in _CLOSING_RE.findall(body)}


def select_issues(
    issues: list[IssueCandidate],
    *,
    max_new_assignments: int,
    issues_with_open_prs: set[int] | None = None,
    allow_idle_fallback: bool = True,
) -> list[IssueCandidate]:
    # An issue is held back if it declares a dependency on another issue that
    # is still open (present in this open-issue snapshot). Self-clearing: once
    # the blocker closes it drops out of ``open_numbers`` and the dependent
    # issue becomes eligible with no manual intervention. It is also held back
    # if an open PR already links it (``Closes #N``) so the autopilot never
    # re-dispatches work already in progress.
    open_numbers = {issue.number for issue in issues}
    in_progress = issues_with_open_prs or set()

    primary = _rank_eligible(
        issues,
        scorer=issue_priority_score,
        in_progress=in_progress,
        open_numbers=open_numbers,
        limit=max_new_assignments,
    )
    if primary or not allow_idle_fallback:
        return primary

    # Idle fallback: no Must/Should work is dispatchable, so relax to the next
    # most valuable tier (Could) rather than leave the fleet idle. All other
    # gates (excluded labels, assignment, in-progress, dependency blocks) still
    # apply via the shared ranker.
    return _rank_eligible(
        issues,
        scorer=fallback_priority_score,
        in_progress=in_progress,
        open_numbers=open_numbers,
        limit=max_new_assignments,
    )


def _rank_eligible(
    issues: list[IssueCandidate],
    *,
    scorer: Callable[[set[str]], int],
    in_progress: set[int],
    open_numbers: set[int],
    limit: int,
) -> list[IssueCandidate]:
    eligible = [
        issue
        for issue in issues
        if scorer(issue.labels) > 0
        and not issue.assignees
        and issue.number not in in_progress
        and not (parse_blocking_refs(issue.body) & open_numbers)
    ]
    ordered = sorted(
        eligible,
        # Score DESC (higher tier / security / priority first), then OLDEST
        # issue first within a score band (lower number sorts ahead under
        # reverse=True via the negation) so agents drain the backlog bottom-up
        # instead of grabbing the newest.
        key=lambda issue: (scorer(issue.labels), -issue.number),
        reverse=True,
    )
    return ordered[:limit]


def _github_api(
    *,
    token: str,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
) -> Any:
    url = f"https://api.github.com{path}"
    payload = None
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if body is not None:
        payload = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = request.Request(url=url, data=payload, method=method, headers=headers)
    try:
        with request.urlopen(req, timeout=30) as resp:
            data = resp.read()
            return json.loads(data.decode("utf-8")) if data else None
    except error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="ignore")
        raise RuntimeError(f"GitHub API error {exc.code} on {method} {path}: {detail}") from exc


def _fetch_paginated(token: str, path: str) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    page = 1
    while True:
        separator = "&" if "?" in path else "?"
        page_path = f"{path}{separator}per_page=100&page={page}"
        batch = _github_api(token=token, method="GET", path=page_path)
        if not isinstance(batch, list):
            raise RuntimeError(f"GitHub API returned a non-list response for {page_path}")
        if any(not isinstance(item, dict) for item in batch):
            raise RuntimeError(f"GitHub API returned malformed list items for {page_path}")
        if not batch:
            break
        results.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return results


def _github_graphql(*, token: str, query: str, variables: dict[str, Any]) -> dict[str, Any]:
    payload = json.dumps({"query": query, "variables": variables}).encode("utf-8")
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    req = request.Request(
        url="https://api.github.com/graphql",
        data=payload,
        method="POST",
        headers=headers,
    )
    try:
        with request.urlopen(req, timeout=30) as resp:
            data = resp.read()
            parsed = json.loads(data.decode("utf-8")) if data else {}
    except error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="ignore")
        raise RuntimeError(f"GitHub GraphQL error {exc.code}: {detail}") from exc

    errors = parsed.get("errors")
    if errors:
        raise RuntimeError(f"GitHub GraphQL returned errors: {errors}")

    result = parsed.get("data")
    if not isinstance(result, dict):
        raise RuntimeError("GitHub GraphQL response missing 'data' object")
    return result


def load_open_issues(*, token: str, owner: str, repo: str) -> list[IssueCandidate]:
    raw_issues = _fetch_paginated(token, f"/repos/{owner}/{repo}/issues?state=open")
    out: list[IssueCandidate] = []
    for issue in raw_issues:
        # GitHub issues endpoint includes pull requests.
        if "pull_request" in issue:
            continue
        labels = {label.get("name", "") for label in issue.get("labels", []) if isinstance(label, dict)}
        assignees = {assignee.get("login", "") for assignee in issue.get("assignees", []) if isinstance(assignee, dict)}
        out.append(
            IssueCandidate(
                number=int(issue["number"]),
                title=str(issue.get("title", "")),
                labels=labels,
                assignees=assignees,
                url=str(issue.get("html_url", "")),
                body=str(issue.get("body") or ""),
            )
        )
    return out


def _pr_label_names(pr: dict[str, Any], *, number: int) -> set[str]:
    labels = pr.get("labels")
    if not isinstance(labels, list):
        raise RuntimeError(f"Open PR #{number} is missing labels metadata")
    names: set[str] = set()
    for label in labels:
        if not isinstance(label, dict) or not isinstance(label.get("name"), str):
            raise RuntimeError(f"Open PR #{number} has malformed labels metadata")
        names.add(label["name"])
    return names


def _is_agent_origin_pr(pr: dict[str, Any], *, number: int) -> tuple[bool, set[str]]:
    user = pr.get("user")
    title = pr.get("title")
    if not isinstance(user, dict) or not isinstance(user.get("login"), str):
        raise RuntimeError(f"Open PR #{number} is missing author metadata")
    if not isinstance(title, str):
        raise RuntimeError(f"Open PR #{number} is missing title metadata")
    login = user["login"]
    labels = _pr_label_names(pr, number=number)
    if login in {"dependabot", "dependabot[bot]"}:
        return False, labels
    return login == "Copilot" or title.startswith("[WIP]") or AGENT_ORIGIN_LABEL in labels, labels


def _is_ba_doc_path(path: str) -> bool:
    if path.startswith("/") or "\\" in path or any(part in {"", ".."} for part in path.split("/")):
        return False
    if path.startswith("docs/") and path.endswith(".md"):
        return True
    if path.startswith("docs/diagrams/"):
        suffix = os.path.splitext(path)[1].lower()
        return suffix in DOCS_DIAGRAM_EXTENSIONS
    return False


def _changed_files_are_ba_docs(*, token: str, owner: str, repo: str, number: int) -> bool:
    pr_details = _github_api(token=token, method="GET", path=f"/repos/{owner}/{repo}/pulls/{number}")
    if not isinstance(pr_details, dict):
        raise RuntimeError(f"Open PR #{number} is missing pull request details")
    changed_files = pr_details.get("changed_files")
    if not isinstance(changed_files, int) or isinstance(changed_files, bool) or changed_files < 0:
        raise RuntimeError(f"Open PR #{number} is missing changed-file count metadata")
    files = _fetch_paginated(token, f"/repos/{owner}/{repo}/pulls/{number}/files")
    if not isinstance(files, list):
        raise RuntimeError(f"Open PR #{number} is missing changed-file metadata")
    if len(files) != changed_files:
        raise RuntimeError(
            f"Open PR #{number} changed-file metadata mismatch: expected {changed_files}, received {len(files)}"
        )
    if not files:
        return False
    filenames: list[str] = []
    for file in files:
        filename = file.get("filename")
        if not isinstance(filename, str) or not filename:
            raise RuntimeError(f"Open PR #{number} has missing filename metadata")
        status = file.get("status")
        if not isinstance(status, str) or not status:
            raise RuntimeError(f"Open PR #{number} has missing file status metadata")
        previous_filename = file.get("previous_filename")
        if status == "renamed" and (not isinstance(previous_filename, str) or not previous_filename):
            raise RuntimeError(f"Open PR #{number} has missing previous filename metadata")
        if previous_filename is not None:
            if not isinstance(previous_filename, str) or not previous_filename:
                raise RuntimeError(f"Open PR #{number} has malformed previous filename metadata")
            filenames.append(previous_filename)
        filenames.append(filename)
    return all(_is_ba_doc_path(filename) for filename in filenames)


def load_open_agent_pr_capacity(*, token: str, owner: str, repo: str) -> AgentPrCapacity:
    pulls = _fetch_paginated(token, f"/repos/{owner}/{repo}/pulls?state=open")
    if not isinstance(pulls, list):
        raise RuntimeError("GitHub API expected a list of open PRs")
    work_count = 0
    ba_docs_count = 0
    for pr in pulls:
        if not isinstance(pr, dict):
            raise RuntimeError("GitHub API returned malformed open PR metadata")
        number = pr.get("number")
        if not isinstance(number, int) or number <= 0:
            raise RuntimeError("Open PR is missing valid number metadata")
        is_agent_origin, labels = _is_agent_origin_pr(pr, number=number)
        if not is_agent_origin:
            continue
        if BA_DOCS_ONLY_LABEL in labels and _changed_files_are_ba_docs(
            token=token,
            owner=owner,
            repo=repo,
            number=number,
        ):
            ba_docs_count += 1
        else:
            work_count += 1
    return AgentPrCapacity(work=work_count, ba_docs=ba_docs_count)


def load_open_pr_linked_issues(*, token: str, owner: str, repo: str) -> set[int]:
    """Return issue numbers referenced by an open PR's closing keywords.

    An issue already targeted by an open PR (``Closes #N``) is in progress;
    the autopilot must not re-dispatch it to another agent.
    """
    pulls = _fetch_paginated(token, f"/repos/{owner}/{repo}/pulls?state=open")
    linked: set[int] = set()
    for pr in pulls:
        linked |= parse_closing_refs(str(pr.get("body") or ""))
    return linked


def assign_issue_to_copilot(*, token: str, owner: str, repo: str, issue_number: int) -> None:
    issue_data = _github_graphql(
        token=token,
        query=(
            "query AssignableIssue($owner: String!, $repo: String!, $number: Int!) {"
            " repository(owner: $owner, name: $repo) {"
            "   issue(number: $number) {"
            "     id"
            "     assignees(first: 100) { nodes { id login } }"
            "   }"
            " }"
            "}"
        ),
        variables={"owner": owner, "repo": repo, "number": issue_number},
    )
    repository = issue_data.get("repository")
    issue = repository.get("issue") if isinstance(repository, dict) else None
    if not isinstance(issue, dict):
        raise RuntimeError(f"Issue #{issue_number} not found for {owner}/{repo}")

    assignable_id = issue.get("id")
    if not isinstance(assignable_id, str) or not assignable_id:
        raise RuntimeError(f"Issue #{issue_number} missing assignable id")

    assignees_obj = issue.get("assignees")
    nodes = assignees_obj.get("nodes", []) if isinstance(assignees_obj, dict) else []
    existing_actor_ids: list[str] = []
    existing_actor_id_set: set[str] = set()
    existing_logins: set[str] = set()
    copilot_actor_id = _copilot_actor_id()
    for node in nodes:
        if not isinstance(node, dict):
            continue
        actor_id = node.get("id")
        login = node.get("login")
        if isinstance(actor_id, str) and actor_id:
            existing_actor_ids.append(actor_id)
            existing_actor_id_set.add(actor_id)
        if isinstance(login, str) and login:
            existing_logins.add(login)

    if "Copilot" in existing_logins or copilot_actor_id in existing_actor_id_set:
        return

    actor_ids = list(dict.fromkeys([*existing_actor_ids, copilot_actor_id]))
    _github_graphql(
        token=token,
        query=(
            "mutation ReplaceActorsForAssignable($input: ReplaceActorsForAssignableInput!) {"
            "  replaceActorsForAssignable(input: $input) { __typename }"
            "}"
        ),
        variables={"input": {"assignableId": assignable_id, "actorIds": actor_ids}},
    )


def post_issue_comment(
    *,
    token: str,
    owner: str,
    repo: str,
    issue_number: int,
    body: str,
) -> None:
    _github_api(
        token=token,
        method="POST",
        path=f"/repos/{owner}/{repo}/issues/{issue_number}/comments",
        body={"body": body},
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--monthly-budget-usd", type=float, required=True)
    parser.add_argument("--month-spend-used-usd", type=float, required=True)
    parser.add_argument("--reserve-ratio", type=float, default=0.25)
    parser.add_argument("--max-new-assignments", type=int, default=2)
    # Work-lane cap includes drafts and ready PRs. One BA docs-only PR is
    # separately allowed when explicitly labelled and file-verified.
    parser.add_argument("--max-open-work-prs", type=int, default=MAX_OPEN_WORK_PRS)
    # Idle fallback: when no Must/Should work is dispatchable, relax to the
    # next most valuable tier (Could) so the fleet does not sit idle with
    # budget available. Pass --no-idle-fallback to keep the strict behaviour.
    parser.add_argument("--no-idle-fallback", action="store_true")
    parser.add_argument("--today", default="")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    token = os.getenv("GITHUB_TOKEN", "").strip()
    if not token:
        raise ValueError("GITHUB_TOKEN is required")

    today = date.fromisoformat(args.today) if args.today else datetime.now(UTC).date()
    cfg = Config(
        owner=args.owner,
        repo=args.repo,
        token=token,
        dry_run=bool(args.dry_run),
        monthly_budget_usd=float(args.monthly_budget_usd),
        month_spend_used_usd=float(args.month_spend_used_usd),
        reserve_ratio=float(args.reserve_ratio),
        max_new_assignments=int(args.max_new_assignments),
        max_open_work_prs=int(args.max_open_work_prs),
        allow_idle_fallback=not bool(args.no_idle_fallback),
    )

    budget = compute_budget_status(
        today=today,
        monthly_budget_usd=cfg.monthly_budget_usd,
        month_spend_used_usd=cfg.month_spend_used_usd,
        reserve_ratio=cfg.reserve_ratio,
    )
    if not budget.can_spend:
        print(f"budget_throttle: spent={budget.spent:.2f} allowed_today={budget.allowed_today:.2f}; no new assignments")
        return 0

    open_pr_capacity = load_open_agent_pr_capacity(token=cfg.token, owner=cfg.owner, repo=cfg.repo)
    assignment_capacity = capacity_bounded_assignment_count(
        open_pr_capacity,
        requested_assignments=cfg.max_new_assignments,
        max_work_prs=cfg.max_open_work_prs,
    )
    if assignment_capacity == 0:
        print(
            f"queue_throttle: work_prs={open_pr_capacity.work} "
            f"max_work_prs={min(cfg.max_open_work_prs, MAX_OPEN_WORK_PRS)} "
            f"ba_docs_prs={open_pr_capacity.ba_docs} "
            f"max_ba_docs_prs={MAX_OPEN_BA_DOCS_PRS}; no new assignments"
        )
        return 0

    issues = load_open_issues(token=cfg.token, owner=cfg.owner, repo=cfg.repo)
    issues = normalize_open_issue_priorities(
        issues=issues,
        token=cfg.token,
        owner=cfg.owner,
        repo=cfg.repo,
        dry_run=cfg.dry_run,
    )

    # Visibility only (#1010) — surfaced every run so the quadrant/security
    # mix is a glance-able fact, not a manual audit. Does not gate selection.
    mix = compute_mix_report(issues)
    print(
        f"mix_report: total={mix.total} "
        f"planned_delivery={mix.planned_delivery} planned_operations={mix.planned_operations} "
        f"unplanned_delivery={mix.unplanned_delivery} unplanned_operations={mix.unplanned_operations} "
        f"unclassified={mix.unclassified} security={mix.security} "
        f"security_share={mix.security_share:.1%}"
    )

    in_progress = load_open_pr_linked_issues(token=cfg.token, owner=cfg.owner, repo=cfg.repo)
    targets = select_issues(
        issues,
        max_new_assignments=assignment_capacity,
        issues_with_open_prs=in_progress,
        allow_idle_fallback=cfg.allow_idle_fallback,
    )

    if not targets:
        print("no eligible issues found")
        return 0

    tier = "primary (Must/Should)" if issue_priority_score(targets[0].labels) > 0 else "fallback (Could)"
    print(f"selected issues [{tier} tier]:")
    for target in targets:
        print(f"- #{target.number} {target.title} ({target.url})")

    if cfg.dry_run:
        print("dry-run enabled; no assignment actions were performed")
        return 0

    for target in targets:
        assign_issue_to_copilot(
            token=cfg.token,
            owner=cfg.owner,
            repo=cfg.repo,
            issue_number=target.number,
        )
        post_issue_comment(
            token=cfg.token,
            owner=cfg.owner,
            repo=cfg.repo,
            issue_number=target.number,
            body=(
                "Autopilot dispatcher assigned Copilot under monthly pacing policy "
                f"(budget spent {budget.spent:.2f} / allowed today {budget.allowed_today:.2f})."
            ),
        )

    print(f"assigned {len(targets)} issue(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
