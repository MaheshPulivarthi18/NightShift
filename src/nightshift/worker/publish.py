"""Gate 2 and the publisher: the only code that writes to GitHub, run on the host with the operator's `gh` login.

Before anything public, `prepare` checks freshness right then:
  - the issue is still open and nobody else has claimed it or opened a PR for it
  - upstream has not changed the files the fix touches since the commit it was verified on
    (if it has, the fix must be re-run on the new commit: its tests proved nothing about that code)
and applies the verified diff to a fresh clone of the current default branch.

`publish` repeats the freshness check, commits as the operator, pushes to the operator's fork and opens
the PR. Nothing in the repo is executed on the host: git only clones, applies and commits.
Publishing again after a failure picks up from what GitHub already has: the pushed branch, the opened PR.
Rehearsal tasks can never be published.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
from pathlib import Path
from typing import Any

import structlog
from pydantic import BaseModel

from nightshift.config import get_settings
from nightshift.db import Repo, Task
from nightshift.github import GitHubClient, GitHubError
from nightshift.worker.issue import fetch_issue

log = structlog.get_logger()


class PublishError(RuntimeError):
    pass


COMMAND_SECONDS = 600.0  # per git or gh command


class Prepared(BaseModel):
    workdir: str
    branch: str
    default_branch: str
    head: str  # upstream commit the change is applied on
    drift: list[str]  # files the fix touches that changed upstream since the verified base
    files: list[str]


async def _run(*args: str, cwd: Path | None = None, stdin: str | None = None, check: bool = True) -> str:
    """Run git or gh as the operator (their gh login and SSH keys), never with NightShift's token."""
    env = {k: v for k, v in os.environ.items() if k not in ("GITHUB_TOKEN", "GH_TOKEN")}
    proc = await asyncio.create_subprocess_exec(
        *args,
        cwd=cwd,
        env=env,
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(
            proc.communicate(stdin.encode() if stdin is not None else None), COMMAND_SECONDS
        )
    except TimeoutError as e:  # stopped, so it cannot push or post after this was reported as failed
        proc.kill()
        await proc.wait()
        raise PublishError(f"`{' '.join(args[:4])}` gave no answer within {COMMAND_SECONDS:.0f} s") from e
    if check and proc.returncode != 0:
        raise PublishError(f"`{' '.join(args[:4])}` failed: {(err or out).decode(errors='replace')[-800:]}")
    return out.decode(errors="replace")


def attribution_for(repo: Repo) -> str:
    """The commit's last line for this repo: what Gate 2 remembered for it, else the global setting."""
    return str((repo.publish or {}).get("attribution", get_settings().commit_attribution))


def branch_name(task: Task, repo: Repo | None = None) -> str:
    prefix = (repo.publish or {}).get("branch_prefix", get_settings().branch_prefix) if repo else None
    prefix = get_settings().branch_prefix if prefix is None else prefix
    slug = re.sub(r"[^a-z0-9]+", "-", str(task.issue.get("title", "")).lower()).strip("-")[:40].strip("-")
    name = f"{task.issue_number}-{slug or 'fix'}"
    return f"{prefix}/{name}" if prefix else name


BRANCH_RE = re.compile(r"^(?!/)(?!.*\.\.)(?!.*//)[A-Za-z0-9._/-]{1,120}(?<![/.])$")


def with_attribution(message: str, attribution: str) -> str:
    message = message.strip()
    return f"{message}\n\n{attribution.strip()}\n" if attribution.strip() else message + "\n"


def strip_attribution(message: str) -> str:
    """A commit message without the attribution line older drafts ended with."""
    line = get_settings().commit_attribution.strip()
    text = message.rstrip()
    if line and text.endswith(line):
        text = text[: -len(line)].rstrip()
    return text


def _prose(markdown: str) -> str:
    """Markdown without fenced code blocks and HTML comments: a `# comment` in a code sample is no heading."""
    markdown = re.sub(r"<!--.*?-->", "", markdown, flags=re.S)
    return re.sub(r"^(```|~~~).*?^\1[^\n]*$", "", markdown, flags=re.S | re.M)


def template_headings(template: str) -> list[str]:
    """The section headings of a PR template, e.g. ["Description", "Testing"]."""
    return [m.strip().strip("#").strip() for m in re.findall(r"^#{1,6}\s+(.+?)\s*$", _prose(template), re.M)]


def missing_sections(body: str, headings: list[str]) -> list[str]:
    present = {h.strip().lower() for h in re.findall(r"^#{1,6}\s+(.+?)\s*#*\s*$", _prose(body), re.M)}
    return [h for h in headings if h.lower() not in present]


async def freshness(full_name: str, task: Task) -> list[str]:
    """Reasons it is no longer safe to publish; empty when the issue is still ours to fix."""
    issue = await fetch_issue(full_name, task.issue_number)
    return issue.blockers(get_settings().github_login or None)


async def open_prs_warning(full_name: str) -> list[str]:
    """A note when you already have many open PRs on this repo, opened with NightShift or not: reviewing them is
    the maintainers' time. Nothing when GitHub cannot say; it never blocks."""
    login, limit = get_settings().github_login, get_settings().max_open_prs_per_repo
    if not login or limit <= 0:
        return []
    gh = GitHubClient()
    try:
        data = await gh.graphql(
            "query($q: String!) { search(query: $q, type: ISSUE) { issueCount } }",
            {"q": f"repo:{full_name} is:pr is:open author:{login}"},
        )
    except GitHubError as e:
        log.warning("open_prs_not_counted", repo=full_name, error=str(e)[:200])
        return []
    finally:
        await gh.aclose()
    count = (data.get("search") or {}).get("issueCount") or 0
    if count < limit:
        return []
    return [f"You already have {count} open pull request{'s' if count != 1 else ''} on {full_name}. Consider waiting "
            "until some are reviewed: a long queue from one person is a burden on maintainers."]  # fmt: skip


async def prepare(repo: Repo, task: Task, workdir: Path, url: str | None = None, branch: str | None = None) -> Prepared:
    """Fresh clone of upstream (or `url`), the verified diff applied on its current default branch."""
    if not task.diff:
        raise PublishError("The task has no diff.")
    if workdir.exists():
        shutil.rmtree(workdir)
    url = url or f"https://github.com/{repo.full_name}.git"
    await _run("git", "clone", "--quiet", "--filter=blob:none", url, str(workdir))
    default = (await _run("git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD", cwd=workdir)).strip()
    default = default.removeprefix("origin/")
    head = (await _run("git", "rev-parse", "HEAD", cwd=workdir)).strip()
    files = sorted(
        {m for m in re.findall(r"^\+\+\+ b/(.+)$", task.diff, re.M)}
        | {m for m in re.findall(r"^--- a/(.+)$", task.diff, re.M)}
    )
    drift: list[str] = []
    if head != task.base_commit:
        changed = await _run("git", "diff", "--name-only", task.base_commit, head, "--", *files, cwd=workdir)
        drift = [p for p in changed.splitlines() if p]
    branch = branch or branch_name(task, repo)
    if not BRANCH_RE.match(branch):
        raise PublishError(f"Not a usable branch name: {branch!r}")
    await _run("git", "checkout", "--quiet", "-b", branch, cwd=workdir)
    await _run("git", "apply", "--index", "--whitespace=nowarn", "-", cwd=workdir, stdin=task.diff)
    return Prepared(workdir=str(workdir), branch=branch, default_branch=default, head=head, drift=drift, files=files)


async def _pushed_before(wd: Path, fork: str, branch: str) -> str | None:
    """The fork's tip of `branch` when it already holds the commit about to be pushed, from an attempt that
    failed later; None when there is no such branch. Same means the same message and change on an upstream
    commit: the id always differs (its time, and upstream may have moved on). Any other content is refused, as
    replacing it would take a forced push."""
    ref = f"refs/heads/{branch}"
    listed = (await _run("git", "ls-remote", "--heads", fork, ref, cwd=wd)).split()
    if not listed:
        return None
    await _run("git", "fetch", "--quiet", fork, f"+{ref}:refs/remotes/fork/pushed", cwd=wd)
    tip = (await _run("git", "rev-parse", "refs/remotes/fork/pushed", cwd=wd)).strip()

    async def content(commit: str) -> str:
        return await _run("git", "show", "--no-ext-diff", "--format=%B", "--binary", "--full-index", commit, cwd=wd)

    parent = await _run("git", "rev-parse", "--verify", "--quiet", f"{tip}^", cwd=wd, check=False)
    shared = await _run("git", "merge-base", tip, "HEAD", cwd=wd, check=False)
    if not parent.strip() or parent != shared or await content(tip) != await content("HEAD"):
        raise PublishError(
            f"Your fork already has a branch {branch} with other changes, and NightShift never overwrites one. "
            "Choose another branch name, or delete that branch on GitHub."
        )
    return tip


async def _opened_before(full_name: str, login: str, branch: str, tip: str) -> dict[str, Any] | None:
    """The open PR from this branch at `tip`, when an earlier attempt opened it without getting to record it."""
    raw = await _run("gh", "pr", "list", "--repo", full_name, "--head", branch, "--state", "all",
                     "--json", "url,state,headRefOid,headRepositoryOwner,title,body")  # fmt: skip
    ours = [p for p in json.loads(raw or "[]") if p["headRefOid"] == tip
            and str((p.get("headRepositoryOwner") or {}).get("login", "")).lower() == login.lower()]  # fmt: skip
    if found := next((p for p in ours if p["state"] == "OPEN"), None):
        return dict(found)
    if ours:
        raise PublishError(
            f"This change was already published as {ours[0]['url']}, which is {ours[0]['state'].lower()} now. "
            "Reopen it on GitHub, or choose another branch name to open a new one."
        )
    return None


async def publish(repo: Repo, task: Task, prepared: Prepared, *, title: str, body: str, message: str) -> str:
    """Commit, push to the operator's fork, open the PR. Returns the PR URL. Gate 2 must already be passed.
    In a repo the operator owns there is no fork (GitHub refuses to fork your own repo): the branch goes to the
    repo itself. After an attempt that failed half way, it continues from the branch or PR already there."""
    login = get_settings().github_login
    if not login:
        raise PublishError("Set NIGHTSHIFT_GITHUB_LOGIN to the account that will open the PR.")
    if blockers := await freshness(repo.full_name, task):
        raise PublishError("Not publishing: " + "; ".join(blockers))
    if prepared.drift:
        raise PublishError(
            "Upstream changed files this fix touches since it was verified: " + ", ".join(prepared.drift)
            + ". Re-run the task on the new commit."
        )  # fmt: skip
    wd = Path(prepared.workdir)
    await _run("git", "commit", "--quiet", "-F", "-", cwd=wd, stdin=message)
    owner, name = repo.full_name.split("/", 1)
    own = owner.lower() == login.lower()
    if not own:
        await _run("gh", "repo", "fork", repo.full_name, "--clone=false")  # no-op when the fork exists
    fork = ""
    for _ in range(12):  # GitHub creates forks asynchronously
        fork = await _run("gh", "repo", "view", f"{login}/{name}", "--json", "sshUrl", "--jq", ".sshUrl", check=False)
        if fork.strip():
            break
        await asyncio.sleep(5)
    fork = fork.strip()
    if not fork:
        raise PublishError(f"The fork {login}/{name} did not appear on GitHub.")
    if tip := await _pushed_before(wd, fork, prepared.branch):
        if pr := await _opened_before(repo.full_name, login, prepared.branch, tip):
            if (pr["title"], pr["body"].split()) != (title, body.split()):  # as approved now, not at the first try
                await _run("gh", "pr", "edit", pr["url"], "--title", title, "--body-file", "-", stdin=body)
            return str(pr["url"])
    else:
        await _run("git", "push", "--quiet", fork, f"HEAD:refs/heads/{prepared.branch}", cwd=wd)
    try:
        url = await _run(
            "gh", "pr", "create", "--repo", repo.full_name, "--base", prepared.default_branch,
            "--head", f"{login}:{prepared.branch}", "--title", title, "--body-file", "-", stdin=body,
        )  # fmt: skip
    except PublishError as e:
        raise PublishError(
            f"The branch is on your fork, but the pull request was not confirmed: {e}. To continue from there, "
            "publish again."
        ) from e
    return url.strip().splitlines()[-1]


# ---------- follow-ups on a published PR ----------


class PullInfo(BaseModel):
    """A published pull request, as GitHub reports it."""

    number: int
    url: str
    state: str  # OPEN, CLOSED, MERGED
    head_owner: str
    head_branch: str
    head_url: str  # where its branch can be fetched from


PR_URL_RE = re.compile(r"^https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)/?$")


async def pull_info(repo: Repo, url: str) -> PullInfo:
    """Read a PR of this repo with the operator's gh login."""
    m = PR_URL_RE.match(url.strip())
    if not m or m.group(1).lower() != repo.full_name.lower():
        raise PublishError(f"{url} is not a pull request of {repo.full_name}.")
    raw = json.loads(
        await _run(
            "gh", "pr", "view", m.group(2), "--repo", repo.full_name,
            "--json", "number,url,state,headRefName,headRepositoryOwner,headRepository",
        )
    )  # fmt: skip
    owner, name = raw["headRepositoryOwner"]["login"], raw["headRepository"]["name"]
    return PullInfo(
        number=raw["number"], url=raw["url"], state=raw["state"], head_owner=owner, head_branch=raw["headRefName"],
        head_url=f"https://github.com/{owner}/{name}.git",
    )  # fmt: skip


async def pull_diff(repo: Repo, pr: PullInfo) -> str:
    """What the PR changes now, as one diff against its base (not one patch per commit, which can fail to
    apply when commits touch the same lines): the published fix when NightShift did not record it."""
    return await _run("gh", "pr", "diff", str(pr.number), "--repo", repo.full_name)


class FollowUp(BaseModel):
    workdir: str
    branch: str  # the PR's branch, which the commit is pushed to
    files: list[str]  # files the follow-up commit changes; none when an earlier attempt already pushed it


async def prepare_follow_up(
    repo: Repo, task: Task, pr: PullInfo, published: str, workdir: Path, url: str | None = None
) -> FollowUp:
    """The PR's branch with one more change staged: the difference between the fix that was published
    (`published`) and the revised fix (`task.diff`), both taken from the verified base commit."""
    if not task.diff:
        raise PublishError("The task has no diff.")
    if pr.state != "OPEN":
        raise PublishError(f"{pr.url} is {pr.state.lower()}; a follow-up needs an open PR.")
    if workdir.exists():
        shutil.rmtree(workdir)
    await _run("git", "clone", "--quiet", "--filter=blob:none", url or f"https://github.com/{repo.full_name}.git",
               str(workdir))  # fmt: skip
    ident = ("-c", "user.email=nightshift@localhost", "-c", "user.name=NightShift")  # local commits, never pushed
    for name, patch in (("published", published), ("revised", task.diff)):
        await _run("git", "checkout", "--quiet", "-B", name, task.base_commit, cwd=workdir)
        await _run("git", "apply", "--3way", "--index", "--whitespace=nowarn", "-", stdin=patch, cwd=workdir)
        await _run("git", *ident, "commit", "--quiet", "--allow-empty", "-m", name, cwd=workdir)
    change = await _run("git", "diff", "--binary", "published", "revised", cwd=workdir)
    if not change.strip():
        raise PublishError("The revised fix is the same as the published one: nothing to push.")
    await _run("git", "fetch", "--quiet", pr.head_url, f"refs/heads/{pr.head_branch}:refs/remotes/pr/head", cwd=workdir)
    await _run("git", "checkout", "--quiet", "-B", pr.head_branch, "refs/remotes/pr/head", cwd=workdir)
    await _run("git", "apply", "--3way", "--index", "--whitespace=nowarn", "-", stdin=change, cwd=workdir)
    files = [f for f in (await _run("git", "diff", "--cached", "--name-only", cwd=workdir)).splitlines() if f]
    return FollowUp(workdir=str(workdir), branch=pr.head_branch, files=files)


async def push_follow_up(repo: Repo, task: Task, pr: PullInfo, prepared: FollowUp, *, message: str) -> str:
    """Commit the staged follow-up and push it to the PR's branch on the operator's fork (never forced). Does
    nothing when an earlier attempt already pushed it."""
    login = get_settings().github_login
    if not login or pr.head_owner.lower() != login.lower():
        raise PublishError(f"{pr.url} comes from {pr.head_owner}'s fork, not yours ({login or 'unset'}).")
    if blockers := await freshness(repo.full_name, task):
        raise PublishError("Not pushing: " + "; ".join(blockers))
    if not prepared.files:
        return pr.url
    wd = Path(prepared.workdir)
    await _run("git", "commit", "--quiet", "-F", "-", cwd=wd, stdin=message)
    fork = (await _run("gh", "repo", "view", f"{login}/{repo.full_name.split('/', 1)[1]}", "--json", "sshUrl",
                       "--jq", ".sshUrl")).strip()  # fmt: skip
    await _run("git", "push", "--quiet", fork, f"HEAD:refs/heads/{prepared.branch}", cwd=wd)
    return pr.url


async def update_body(repo: Repo, pr: PullInfo, body: str) -> None:
    await _run("gh", "pr", "edit", str(pr.number), "--repo", repo.full_name, "--body-file", "-", stdin=body)


async def post_claim(repo: Repo, task: Task, text: str) -> str:
    """Post the approved claim comment on the issue (after a freshness check). Returns the comment URL."""
    if blockers := await freshness(repo.full_name, task):
        raise PublishError("Not claiming: " + "; ".join(blockers))
    out = await _run(
        "gh", "issue", "comment", str(task.issue_number), "--repo", repo.full_name, "--body-file", "-", stdin=text
    )
    return out.strip().splitlines()[-1]


async def update_branch(repo: Repo, number: int) -> None:
    """Merge the base branch into the PR's branch, on GitHub, with your gh login. Never a rebase: that would
    rewrite the branch reviewers have read."""
    await _run("gh", "pr", "update-branch", str(number), "--repo", repo.full_name)


async def post_comment(repo: Repo, number: int, text: str) -> str:
    """Post a comment on an issue with your gh login. Returns the comment URL."""
    out = await _run("gh", "issue", "comment", str(number), "--repo", repo.full_name, "--body-file", "-", stdin=text)
    return out.strip().splitlines()[-1]


def summary(prepared: Prepared, title: str, body: str) -> dict[str, Any]:
    return {"branch": prepared.branch, "base": prepared.default_branch, "head": prepared.head,
            "drift": prepared.drift, "files": prepared.files, "title": title, "body": body}  # fmt: skip
