"""The PR checker's code-made judgements: linked issues, evidence, and how verification becomes findings."""

from __future__ import annotations

from typing import Any

import pytest

from nightshift.worker import prcheck
from nightshift.worker.issue import IssueView, LinkedPR
from nightshift.worker.prcheck import PullRequest, Report, check_evidence, linked_issue_number
from nightshift.worker.verify import CommandResult, FixCheck


def _pr(**kw: Any) -> PullRequest:
    base: dict[str, Any] = dict(
        repo="o/r", number=5, url="https://github.com/o/r/pull/5", title="fix: a", body="", author="someone",
        state="open", draft=False, base_ref="main", base_sha="b" * 40, head_sha="h" * 40, files=["src/a.py"],
    )  # fmt: skip
    return PullRequest(**(base | kw))


def _run(ok: bool, command: str = "pytest -q") -> CommandResult:
    return CommandResult(command=command, ok=ok, exit_code=0 if ok else 1, timed_out=False, seconds=1, tail="")


def test_the_linked_issue_comes_from_closing_keywords() -> None:
    assert linked_issue_number(_pr(body="This change fixes #12 by ...")) == 12
    assert linked_issue_number(_pr(body="Closes: #7")) == 7
    assert linked_issue_number(_pr(body="See #9 for context")) is None  # a mention is not a link


def test_evidence() -> None:
    bare = Report(pr=_pr())
    check_evidence(bare.pr, bare)
    assert any("no test" in s for s in bare.should) and any("no test run" in s for s in bare.should)
    proven = Report(pr=_pr(files=["src/a.py", "tests/test_a.py"], body="```\n12 passed in 0.4s\n```"))
    check_evidence(proven.pr, proven)
    assert not proven.should and proven.passed == ["Tests changed: tests/test_a.py."]
    docs = Report(pr=_pr(files=["README.md"]))
    check_evidence(docs.pr, docs)
    assert not docs.should  # a docs change needs no test


def test_verification_becomes_findings() -> None:
    report = Report(pr=_pr())
    good = FixCheck(
        passed=True, test_files=["tests/t.py"], source_files=["a.py"], fails_without_fix=_run(False),
        passes_with_fix=_run(True), suite=[_run(True), _run(False, "pytest slow")], already_failing=["pytest slow"],
        reproduction=_run(True, "python repro.py"),
    )  # fmt: skip
    prcheck._findings(good, report, {"command": "python repro.py"})
    assert not report.must
    assert "The PR's tests fail without its source changes and pass with them." in report.passed
    assert "The linked issue's reproduction fails without the PR and passes with it." in report.passed
    assert "No regressions: 1 of 2 suites pass (1 already failing on the base)." in report.passed

    bad = FixCheck(
        passed=False, test_files=["tests/t.py"], source_files=["a.py"],
        problems=["the targeted test PASSES without the fix, so it does not reproduce the issue",
                  "these passed before the change and fail now: pytest -q"],
    )  # fmt: skip
    report = Report(pr=_pr())
    prcheck._findings(bad, report, None)
    assert report.must == [
        "The targeted test PASSES without the fix, so it does not reproduce the issue.",
        "These passed before the change and fail now: pytest -q.",
    ]
    assert report.verdict == "Needs work before review"


def test_the_report_reads_top_down() -> None:
    report = Report(pr=_pr(), must=["Fix X."], should=["Link the issue."], passed=["Template complete."])
    text = report.markdown()
    assert text.startswith("# PR check: o/r#5 fix: a\n\n**Needs work before review.**")
    assert text.index("## Must fix") < text.index("## Should fix") < text.index("## Checked and fine")
    assert Report(pr=_pr()).verdict == "Ready for a maintainer's review"


async def test_a_bad_url_is_refused() -> None:
    with pytest.raises(prcheck.PRCheckError, match="Not a pull request URL"):
        await prcheck.fetch_pull("https://github.com/o/r/issues/5")


def test_errors_in_a_report_carry_no_account_details() -> None:
    from nightshift.llm import ModelAPIError

    e = ModelAPIError(402, "This request requires more credits. To increase, visit https://openrouter.ai/keys/abc123")
    assert prcheck._short(e) == "ModelAPIError: 402: This request requires more credits"


def test_the_verification_summary_quotes_results_not_logs() -> None:
    log = "collected 9 items\n" + "log line\n" * 50 + "E   assert 1 == 2\n1 failed, 8 passed in 0.1s"
    noisy = CommandResult(command="pytest -q", ok=False, exit_code=1, timed_out=False, seconds=2, tail=log)
    check = FixCheck(passed=False, test_files=[], source_files=["a.py"], suite=[noisy], already_failing=["pytest -q"])
    text = prcheck.verification_summary(check)
    assert "Suite: `pytest -q` failed (exit 1)" in text and "1 failed, 8 passed" in text
    assert "log line" not in text and "Already failing on the base: pytest -q" in text


def test_tests_that_could_not_run_are_not_blamed_on_the_pr() -> None:
    def run(ok: bool, tail: str) -> CommandResult:
        return CommandResult(command="t", ok=ok, exit_code=0 if ok else 1, timed_out=False, seconds=1, tail=tail)

    skips = run(True, "3 skipped in 0.1s")
    skipped = FixCheck(passed=False, test_files=["t.py"], source_files=["a.py"], fails_without_fix=skips,
                       passes_with_fix=skips, problems=["the targeted test PASSES without the fix"])  # fmt: skip
    report = Report(pr=_pr())
    prcheck._findings(skipped, report, None)
    assert not report.must and "every test was skipped" in report.should[0]

    no_runner = "failed to load config from /work/repo/plugins/opencode/vitest.config.ts"
    broken = FixCheck(passed=False, test_files=["t.ts"], source_files=["a.ts"],
                      fails_without_fix=run(False, no_runner), passes_with_fix=run(False, no_runner),
                      problems=["the targeted test FAILS with the fix"])  # fmt: skip
    report = Report(pr=_pr())
    prcheck._findings(broken, report, None)
    assert not report.must and "could not run in this sandbox" in report.should[0]

    missing = CommandResult(command=".venv/bin/go test ./...", ok=False, exit_code=127, timed_out=False, seconds=0,
                            tail="bash: line 1: .venv/bin/go: No such file or directory")  # fmt: skip
    no_command = FixCheck(passed=False, test_files=["a_test.go"], source_files=["a.go"], fails_without_fix=missing,
                          passes_with_fix=missing, problems=["the targeted test FAILS with the fix"])  # fmt: skip
    report = Report(pr=_pr())
    prcheck._findings(no_command, report, None)  # go-contrib #10019: blocked for a command that never started
    assert not report.must and ".venv/bin/go: No such file" in report.should[0]

    same = run(False, "E   assert 1 == 2\n1 failed")  # the fix did not work: still a result, not an environment limit
    real = FixCheck(passed=False, test_files=["t.py"], source_files=["a.py"], fails_without_fix=same,
                    passes_with_fix=same, problems=["the targeted test FAILS with the fix"])  # fmt: skip
    report = Report(pr=_pr())
    prcheck._findings(real, report, None)
    assert report.must == ["The targeted test FAILS with the fix."]  # a real failure stays a must-fix


def test_a_referenced_issue_is_not_a_closed_one() -> None:
    pr = _pr(body="Refs #4417. Partial fix.")
    assert prcheck.linked_issue_number(pr) is None and prcheck.referenced_issue_number(pr) == 4417


def test_what_a_pr_is_decides_whether_its_tests_must_fail_without_it() -> None:
    """pydantic benchmark: benchmark, refactor and test-only PRs were blocked for tests that pass both ways."""
    check = FixCheck(
        passed=False, test_files=["tests/t.py"], source_files=["a.py"],
        problems=["the targeted test PASSES without the fix, so it does not reproduce the issue",
                  "the issue's reproduction still fails with the PR, so the issue is not fixed",
                  "these passed before the change and fail now: pytest -q"],
    )  # fmt: skip
    report = Report(pr=_pr())
    suspect = check.problems[:1]  # read before the call, which drops what it explains
    prcheck._findings(check, report, None, intent="refactor")
    assert report.must == ["These passed before the change and fail now: pytest -q."]  # a regression still blocks
    assert "The PR's tests pass with and without its source changes, as a refactor should." in report.passed
    assert any(s.startswith("The checker's reproduction of the linked issue still fails") for s in report.should)
    fix = Report(pr=_pr())
    prcheck._findings(check.model_copy(update={"problems": suspect}), fix, None, intent="fix")
    assert fix.must == ["The targeted test PASSES without the fix, so it does not reproduce the issue."]


def test_the_review_drops_the_title_link_and_cost() -> None:
    body = prcheck.review_body(Report(pr=_pr(), must=["Fix X."], cost_usd=0.43).markdown())
    assert body.startswith("**Needs work before review.**\n\n## Must fix")
    assert "https://github.com/o/r/pull/5" not in body and "$" not in body
    assert body.endswith(f"at {'h' * 7}._")


def test_a_check_that_could_not_run_is_never_ready() -> None:
    """The spend cap once stopped the plan and the review, and those checks read "Ready for review"."""
    report = Report(pr=_pr(), not_run=["The code review did not run: Daily budget reached."])
    assert report.verdict == "Not fully checked"
    assert "## Not checked\n\n- The code review did not run: Daily budget reached." in report.markdown()
    blocked = Report(pr=_pr(), must=["These passed before the change and fail now: pytest -q."],
                     not_run=["The code review did not run: timeout."])  # fmt: skip
    assert blocked.verdict == "Needs work before review"  # what was found still blocks


class _CI:
    """GitHub's CI for two commits: check runs per sha, and commit statuses."""

    def __init__(self, runs: dict[str, list[dict[str, Any]]], statuses: dict[str, list[dict[str, Any]]]) -> None:
        self.runs, self.statuses = runs, statuses

    async def rest_get(self, path: str) -> dict[str, Any]:
        sha = path.split("/commits/")[1].split("/")[0]
        if path.endswith("/status"):
            return {"statuses": self.statuses.get(sha, [])}
        return {"check_runs": self.runs.get(sha, [])}

    async def aclose(self) -> None:
        pass


def _run_(name: str, conclusion: str | None, status: str = "completed") -> dict[str, Any]:
    return {"name": name, "status": status, "conclusion": conclusion}


async def test_the_prs_own_ci_is_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    """opentelemetry-python #5237: its CI failed, the sandbox's narrow tests passed, and the checker said ready."""
    head, base = "h" * 40, "b" * 40
    ci = _CI(
        {head: [_run_("test (3.12)", "failure"), _run_("lint", "failure"), _run_("docs", "success"),
                _run_("codecov", "neutral"), _run_("e2e", None, status="in_progress")],
         base: [_run_("lint", "failure")]},
        {head: [{"context": "jenkins", "state": "success"}]},
    )  # fmt: skip
    monkeypatch.setattr(prcheck, "GitHubClient", lambda: ci)
    report = Report(pr=_pr())
    await prcheck.check_ci(_pr(), report)
    assert report.must == [f"CI fails on this PR at {head[:7]}: test (3.12)."]  # lint fails on the base too
    assert "CI also fails on the base branch, so not because of this PR: lint." in report.should
    assert "CI is still running: e2e. Check it again when done." in report.should

    green = _CI({head: [_run_("test", "success"), _run_("skip", "skipped")]}, {})
    monkeypatch.setattr(prcheck, "GitHubClient", lambda: green)
    report = Report(pr=_pr())
    await prcheck.check_ci(_pr(), report)
    assert report.passed == ["CI passes on this PR (1 checks)."] and not report.must and not report.should


async def test_a_benchmark_or_coverage_job_failing_is_advice(monkeypatch: pytest.MonkeyPatch) -> None:
    """pydantic #14104 failed only "CodSpeed Performance Analysis": a judgement about speed, not broken code."""
    head = "h" * 40
    ci = _CI({head: [_run_("CodSpeed Performance Analysis", "failure"), _run_("codecov/patch", "failure"),
                     _run_("changelog", "failure"), _run_("test", "success")], "b" * 40: []}, {})  # fmt: skip
    monkeypatch.setattr(prcheck, "GitHubClient", lambda: ci)
    report = Report(pr=_pr())
    await prcheck.check_ci(_pr(), report)
    assert not report.must
    assert report.should == [
        "A benchmark, coverage or changelog job reports a failure: CodSpeed Performance Analysis, changelog, "
        "codecov/patch. Maintainers often waive these: check what it asks for."
    ]


# ---------- reasons to close a PR that its code does not show ----------

PYDANTIC = (
    "Unless your change is trivial (typo, docs tweak etc.), please create an issue to discuss the change before\n"
    "creating a pull request. Any pull request fixing an existing issue without being assigned first will be\n"
    "automatically closed.\n\nTo make contributing as easy and fast as possible, run tests locally."
)


def _issue(**kw: Any) -> IssueView:
    base: dict[str, Any] = dict(number=12, title="t", body="", state="open", author="x", labels=[], assignees=[],
                                comments=[], linked_prs=[], url="u")  # fmt: skip
    return IssueView(**(base | kw))


def _fix(**kw: Any) -> LinkedPR:
    base: dict[str, Any] = dict(number=8, author="y", state="merged", title="t", closes=True,
                                merged_at="2026-11-01T00:00:00Z")  # fmt: skip
    return LinkedPR(**(base | kw))


def test_the_assignment_rule_is_read_from_the_repos_own_words() -> None:
    rule = prcheck.assignment_rule({"CONTRIBUTING.md": PYDANTIC})
    assert (
        rule == "Any pull request fixing an existing issue without being assigned first will be automatically closed."
    )
    tick = "* [ ] I have read the [guide](https://x) and I am assigned to the issue I am closing."
    said = prcheck.assignment_rule({".github/PULL_REQUEST_TEMPLATE.md": tick})
    assert said == "I have read the guide and I am assigned to the issue I am closing."
    assert prcheck.assignment_rule({"README.md": PYDANTIC}) is None
    for other in ("Open [an issue](https://x/new?assignees=&labels=bug).", "A reviewer will be assigned to your PR.",
                  "This will appropriately assign maintenance responsibilities.",
                  "Comments asking for assignment will be deleted."):  # fmt: skip
        assert prcheck.assignment_rule({"CONTRIBUTING.md": other}) is None, other


@pytest.mark.parametrize(
    ("author", "assignees", "rule", "must", "should"),
    [
        ({}, [], "Be assigned.", 1, 0),
        ({}, ["bob"], "Be assigned.", 1, 0),
        ({}, ["bob"], None, 0, 1),  # no such rule: maintainers merge these too
        ({}, [], None, 0, 0),
        ({}, ["Someone"], "Be assigned.", 0, 0),  # logins ignore case
        ({"association": "MEMBER"}, [], "Be assigned.", 0, 0),
    ],
)
def test_whose_issue_it_is(
    author: dict[str, str], assignees: list[str], rule: str | None, must: int, should: int
) -> None:
    report = Report(pr=_pr(**author))
    prcheck.check_assignment(report.pr, _issue(assignees=assignees), rule, report)
    assert (len(report.must), len(report.should)) == (must, should)


def test_an_issue_another_pr_already_fixed() -> None:
    closed = {"state": "closed", "closed_at": "2026-11-01T00:00:00Z"}
    assert prcheck.fixed_already(_pr(), _issue(**closed, linked_prs=[_fix()])) == [8]
    for pr in (_fix(closes=False), _fix(merged_at=None, state="closed"), _fix(number=5)):  # mentions, unmerged, itself
        assert prcheck.fixed_already(_pr(), _issue(**closed, linked_prs=[pr])) == []
    assert prcheck.fixed_already(_pr(), _issue(linked_prs=[_fix()])) == []  # still open: one part of the work
    earlier = _pr(state="closed", decided_at="2026-10-01T00:00:00Z")
    assert prcheck.fixed_already(earlier, _issue(**closed, linked_prs=[_fix()])) == []  # fixed after the decision


async def test_the_reasons_reach_the_report(monkeypatch: pytest.MonkeyPatch) -> None:
    async def conventions(_: str) -> tuple[str, list[str]]:
        return "", []

    async def issue(*_: Any) -> IssueView:
        return _issue(state="closed", closed_at="2026-11-01T00:00:00Z", assignees=["bob"],
                      linked_prs=[_fix(), _fix(number=9, state="open", closes=False, merged_at=None)])  # fmt: skip

    async def docs(_: str) -> dict[str, str]:
        return {"CONTRIBUTING.md": PYDANTIC}

    monkeypatch.setattr(prcheck, "repo_conventions", conventions)
    monkeypatch.setattr(prcheck, "fetch_issue", issue)
    monkeypatch.setattr(prcheck, "_repo_docs", docs)
    report = Report(pr=_pr(body="Fixes #12"))
    await prcheck.check_guidelines(report.pr, report)
    fixed, assigned = report.must
    assert "already fixed by #8" in fixed and "assigned to bob" in assigned and "automatically closed" in assigned
    assert report.should == ["Other PRs also reference #12: #9 (open, by y)."]  # #8 is not said twice


async def test_an_unsigned_agreement_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    head, base = "h" * 40, "b" * 40
    ci = _CI({head: [_run_("test", "success"), _run_("DCO", "action_required"),
                     _run_("lint / dco-check", None, status="in_progress")]},
             {head: [{"context": "license/cla", "state": "pending"}, {"context": "EasyCLA", "state": "failure"}],
              base: [{"context": "EasyCLA", "state": "failure"}]})  # fmt: skip
    monkeypatch.setattr(prcheck, "GitHubClient", lambda: ci)
    report = Report(pr=_pr())
    await prcheck.check_ci(_pr(), report)
    assert report.must == [
        "The contributor agreement or sign-off is not done (DCO, EasyCLA, license/cla): it cannot be merged before."
    ]
    assert report.should == ["CI is still running: lint / dco-check. Check it again when done."]


# ---------- what the sandbox cannot do is not the PR's fault, and the Reviewer is told so ----------


def _tail(text: str, ok: bool = False) -> CommandResult:
    return CommandResult(command="pytest -q t.py", ok=ok, exit_code=0 if ok else 1, timed_out=False, seconds=1,
                         tail=text)  # fmt: skip


def _checked(before: str, after: str) -> tuple[FixCheck, Report]:
    check = FixCheck(passed=False, test_files=["t.py"], source_files=["a.py"], fails_without_fix=_tail(before),
                     passes_with_fix=_tail(after), problems=["the targeted test FAILS with the fix"])  # fmt: skip
    report = Report(pr=_pr())
    prcheck._findings(check, report, None)
    return check, report


def test_an_error_the_pr_did_not_cause_does_not_block_it() -> None:
    """playwright-python #3231 (merged): its 3 failing tests pass with it, and one teardown error is there both ways."""
    check, report = _checked("3 failed, 6 deselected, 2 warnings, 1 error in 2.04s",
                             "3 passed, 6 deselected, 2 warnings, 1 error in 1.05s")  # fmt: skip
    assert not report.must
    assert any("with and without the PR" in s for s in report.should)
    assert "The PR's tests fail without its source changes and pass with them." in report.passed
    told = check.report()
    assert told.startswith("Verification PASSED.") and "with and without the PR" in told


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("3 failed, 1 error in 1s", "1 failed, 2 passed, 1 error in 1s"),  # a test still fails
        ("3 failed, 1 error in 1s", "3 passed, 2 errors in 1s"),  # a new error
        ("3 failed in 1s", "3 passed, 1 error in 1s"),  # the error came with the PR
        ("3 failed, 1 error in 1s", "1 passed, 1 error in 1s"),  # two tests are gone, not fixed
        ("4 failed, 4 errors in 1s", "++++ Timeout ++++"),  # playwright-python #3341 (closed): it hangs
        ("1 error in 1s", "1 error in 1s"),  # nothing was fixed
        ("ERROR t.py::a - X\n2 failed, 1 error in 1s", "ERROR t.py::b - X\n2 passed, 1 error in 1s"),  # another one
    ],
)
def test_a_failure_that_is_the_prs_still_blocks(before: str, after: str) -> None:
    check, report = _checked(before, after)
    assert report.must == ["The targeted test FAILS with the fix."]
    assert check.report().startswith("Verification FAILED.")


def test_the_reviewer_is_not_told_a_sandbox_limit_is_a_failure() -> None:
    """The Reviewer read "Verification FAILED" for tests that never ran, and repeated it as a blocker."""
    check, report = _checked("ModuleNotFoundError: No module named 'x'", "ModuleNotFoundError: No module named 'x'")
    told = check.report()
    assert not report.must
    assert told.startswith("Verification INCOMPLETE.") and "FAILED" not in told
    assert "says nothing about the PR" in told


def test_a_refactor_whose_tests_pass_both_ways_did_not_fail_verification() -> None:
    check = FixCheck(passed=False, test_files=["t.py"], source_files=["a.py"], fails_without_fix=_run(True),
                     passes_with_fix=_run(True),
                     problems=["the targeted test PASSES without the fix"])  # fmt: skip
    prcheck._findings(check, Report(pr=_pr()), None, "refactor")
    assert check.report().startswith("Verification PASSED.")


def test_a_pr_that_changes_nothing_has_nothing_to_merge() -> None:
    """0 of 905 merged outside PRs were empty; 11 of 703 rejected ones were (fastapi, client_python, otel-go)."""
    empty = Report(pr=_pr(files=[], empty=True))
    check_evidence(empty.pr, empty)
    assert empty.must == ["The PR changes no files: there is nothing to merge."]
    assert prcheck.nothing_to_run(empty.pr) and not prcheck.nothing_to_run(_pr())


@pytest.mark.parametrize(
    ("issue", "decided", "must"),
    [
        ({}, None, True),
        ({"closed_by_bot": True}, None, False),  # sarama: a stale bot closed it, and the PR was merged
        ({"state_reason": "completed"}, None, False),
        ({"state": "open", "state_reason": "reopened"}, None, False),
        ({}, "2026-10-30T00:00:00Z", False),  # closed after the PR was decided
    ],
)
async def test_an_issue_the_maintainers_declined(
    monkeypatch: pytest.MonkeyPatch, issue: dict[str, Any], decided: str | None, must: bool
) -> None:
    async def conventions(_: str) -> tuple[str, list[str]]:
        return "", []

    async def fetch(*_: Any) -> IssueView:
        return _issue(
            **({"state": "closed", "state_reason": "not_planned", "closed_at": "2026-11-01T00:00:00Z"} | issue)
        )

    async def docs(_: str) -> dict[str, str]:
        return {}

    monkeypatch.setattr(prcheck, "repo_conventions", conventions)
    monkeypatch.setattr(prcheck, "fetch_issue", fetch)
    monkeypatch.setattr(prcheck, "_repo_docs", docs)
    report = Report(pr=_pr(body="Fixes #12", decided_at=decided))
    await prcheck.check_guidelines(report.pr, report)
    assert any("closed as not planned" in s for s in report.must) is must


async def test_only_someone_elses_pr_gets_the_severity_rules() -> None:
    """A task's own review treats majors as blocking, so the rules for what blocks a stranger's PR stay out of it."""
    from nightshift.worker import reviewer

    asked: list[str] = []

    class LLM:
        async def parse(self, **kw: Any) -> None:
            asked.append(kw["system"])

    for untrusted in (True, False):
        await reviewer.review(
            LLM(), repo="o/r", issue="i", plan="p", diff="d", verification="v", rules="", change_context="",  # type: ignore[arg-type]
            untrusted=untrusted,
        )  # fmt: skip
    assert asked == [reviewer.REVIEWER_SYSTEM + reviewer.PR_SEVERITY, reviewer.REVIEWER_SYSTEM]


# ---------- a wrong test command says nothing about the PR ----------

WRONG_PATH = (  # otel-python-contrib #5321, merged with green CI
    "collected 0 items\n\n============================ no tests ran in 0.00s =============================\n"
    "py312-test-opentelemetry-instrumentation-wsgi: exit 4 (1.91 seconds) /work/repo> pytest /work/repo/x -q\n"
    "  evaluation failed :( (5.02 seconds)\nERROR: file or directory not found: tests/test_getter.py\n"
)
WRONG_ENV = (  # otel-python-contrib #5591, merged with green CI
    "py312-test-sqlalchemy: Exception running subprocess [Errno 2] No such file or directory: 'pytest'\n"
    "  py312-test-sqlalchemy: FAIL code 2 (0.01=setup[0.01]+cmd[0.00] seconds)\n  evaluation failed :( (0.39 seconds)"
)


@pytest.mark.parametrize(
    ("output", "why"), [(WRONG_PATH, "file or directory not found"), (WRONG_ENV, "Exception running subprocess")]
)
def test_a_command_that_ran_no_test_does_not_block(output: str, why: str) -> None:
    check, report = _checked(output, output)
    assert not report.must and why in report.should[0]
    assert check.report().startswith("Verification INCOMPLETE.")


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("2 failed in 0.3s", WRONG_PATH),  # the tests ran without the PR: the PR may have broken the run
        (WRONG_PATH, "1 failed, 3 passed in 0.3s"),
        (
            "1 error in 0.1s\nImportError: cannot import name 'x'",
            "1 error in 0.1s\nImportError: cannot import name 'x'",
        ),
    ],
)
def test_a_failure_of_tests_that_ran_still_blocks(before: str, after: str) -> None:
    assert _checked(before, after)[1].must == ["The targeted test FAILS with the fix."]


class _Box:
    """A sandbox where nothing changed but one test and one source file; only the git questions are answered."""

    async def exec(self, command: str, **_: Any) -> Any:
        from types import SimpleNamespace

        out = "a.py\ntests/t.py\n" if "--name-only" in command else ""
        return SimpleNamespace(stdout=out, ok=True)


@pytest.mark.parametrize(
    ("better", "ran"),
    [
        ("pytest pkg/tests/t.py", ["pytest tests/t.py", "pytest pkg/tests/t.py"]),
        ("", ["pytest tests/t.py"]),  # no better command: the first result stands
        ("pytest tests/t.py", ["pytest tests/t.py"]),  # the same one is not run again
    ],
)
async def test_a_wrong_command_is_corrected_once(monkeypatch: pytest.MonkeyPatch, better: str, ran: list[str]) -> None:
    commands: list[str] = []
    asked: list[str] = []

    async def check_fix(_: Any, __: str, command: str, reproduction: Any = None) -> FixCheck:
        commands.append(command)
        good = command.startswith("pytest pkg/")
        return FixCheck(
            passed=good, test_files=["tests/t.py"], source_files=["a.py"],
            fails_without_fix=_tail("1 failed in 1s" if good else WRONG_PATH),
            passes_with_fix=_tail("1 passed in 1s", ok=True) if good else _tail(WRONG_PATH),
            problems=[] if good else ["the targeted test FAILS with the fix"],
        )  # fmt: skip

    async def check_suites(*_: Any) -> None:
        return None

    async def correct(command: str, output: str) -> str:
        asked.append(command)
        assert "file or directory not found" in output
        return better

    monkeypatch.setattr(prcheck, "check_fix", check_fix)
    monkeypatch.setattr(prcheck, "check_suites", check_suites)
    plan = prcheck.CheckPlan(targeted_command="pytest tests/t.py")
    check = await prcheck._verify(_Box(), "base", plan, [], [], None, correct)  # type: ignore[arg-type]
    assert commands == ran and asked == ["pytest tests/t.py"]
    assert check.passed is (len(ran) == 2)


def test_the_words_that_find_the_repos_own_test_setup() -> None:
    files = ["instrumentation/opentelemetry-instrumentation-wsgi/tests/test_getter.py", "tests/test_a.py"]
    assert prcheck.config_terms(files) == ["instrumentation", "opentelemetry-instrumentation-wsgi", "wsgi"]
