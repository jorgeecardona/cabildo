"""CI of a GitLab or GitHub project: see a pipeline's jobs, wait for it, read a job's log,
start a pipeline, play or retry a job. The project is the repo you are in, or one you name.

``cabildo ci`` and the ``ci_*`` MCP tools call these. Output is plain lines, one per job, so
it pipes into ``grep`` and ``awk``; ``--json`` gives the same data as JSON. All HTTP goes
through ``gitlab.api``, so the token rules are the same as the pipeline poller's.
"""

from __future__ import annotations

import asyncio
import re
import time
import urllib.parse
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from enum import IntEnum
from typing import Any

from . import ci_watch, github, gitlab, waits

Call = Callable[..., object]  # gitlab.api(host, endpoint, method="GET")

_RUNNING = frozenset(
    {
        "created",
        "waiting_for_resource",
        "preparing",
        "pending",
        "running",
        "canceling",
        "scheduled",
    }
)
_PROJECT = re.compile(r"[\w.-]+(?:/[\w.-]+)*")
_PASSED = {"success": True, "failed": False, "canceled": False}
LOG_CHARS = 30_000  # the most a log excerpt returns, so one call cannot fill a context
MAX_ERRORS = 3  # failed polls in a row before a wait gives up


class Exit(IntEnum):
    """Exit code of ``cabildo ci status``: a script can branch on it."""

    PASSED = 0
    FAILED = 1
    RUNNING = 2
    NONE = 3  # no pipeline, or no GitLab remote


@dataclass(frozen=True)
class Job:
    """One job of a pipeline."""

    id: int
    name: str
    stage: str
    status: str  # GitLab's job status: success, failed, running, manual, ...
    url: str
    allow_failure: bool = False


@dataclass(frozen=True)
class Pipeline:
    """One pipeline and its jobs, in stage order."""

    id: int
    sha: str
    ref: str
    status: str
    url: str
    jobs: tuple[Job, ...]

    @property
    def exit(self) -> Exit:
        """The exit code for this pipeline's status."""
        if self.status == "success":
            return Exit.PASSED
        if self.status in _RUNNING:
            return Exit.RUNNING
        return Exit.FAILED


class CiError(RuntimeError):
    """No GitLab or GitHub remote here, or the forge refused the call."""


def is_github(repo: ci_watch.GitlabRepo) -> bool:
    """Return True when ``repo`` is on GitHub (github.com or a GitHub Enterprise host)."""
    return "github" in repo.host


def repo_here(cwd: str) -> ci_watch.GitlabRepo:
    """Return the forge repo (GitLab or GitHub) of ``cwd``'s ``origin`` remote.

    Raises:
        CiError: ``cwd`` has no ``origin``, or it is not a ``host:owner/name`` remote.
    """
    url = gitlab._remote_url(cwd)
    repo = ci_watch.parse_remote(url) if url else None
    if repo is None:
        raise CiError(f"no GitLab or GitHub origin remote in {cwd}")
    return repo


def named_repo(project: str, here: ci_watch.GitlabRepo | None) -> ci_watch.GitlabRepo:
    """The repo of ``project`` (``group/name``, or a numeric id) on the host of ``here``.

    A URL or a host is refused: the token must not go to a host that a tool call names.

    Raises:
        CiError: ``project`` is not a project path or id.
    """
    path = project.strip().strip("/")
    if not _PROJECT.fullmatch(path) or {".", ".."} & set(path.split("/")):
        raise CiError(f"project must be a path such as group/name, or an id, not {project!r}")
    return ci_watch.GitlabRepo(here.host if here else "gitlab.com", path)


def passed(status: str) -> bool | None:
    """True or False for a final status; None while it runs or waits for a person."""
    return _PASSED.get(status)


def running(status: str) -> bool:
    """Whether a pipeline or job of this status can still change on its own."""
    return status in _RUNNING


def _dicts(value: object) -> list[dict[str, Any]]:
    return [x for x in value if isinstance(x, dict)] if isinstance(value, list) else []


def _job(raw: dict[str, Any]) -> Job:
    return Job(
        id=int(raw["id"]),
        name=str(raw.get("name", "")),
        stage=str(raw.get("stage", "")),
        status=str(raw.get("status", "")),
        url=str(raw.get("web_url", "")),
        allow_failure=bool(raw.get("allow_failure")),
    )


def _call(call: Call, repo: ci_watch.GitlabRepo, endpoint: str, method: str = "GET") -> object:
    try:
        return call(repo.host, f"{repo.api}/{endpoint}", method)
    except gitlab.GitlabError as e:
        raise CiError(str(e)) from e


def _gh(
    call: Call | None,
    repo: ci_watch.GitlabRepo,
    endpoint: str,
    method: str = "GET",
    body: dict[str, Any] | None = None,
) -> object:
    try:
        return (call or github.api)(
            repo.host, f"{github.repo_api(repo.path)}/{endpoint}", method, body
        )
    except github.GithubError as e:
        raise CiError(str(e)) from e


def _gh_pipeline(
    repo: ci_watch.GitlabRepo,
    sha: str | None,
    ref: str | None,
    run_id: int | None,
    call: Call | None,
) -> Pipeline | None:
    if run_id is None:
        query = {
            "per_page": "1",
            **({"head_sha": sha} if sha else {}),
            **({"branch": ref} if ref else {}),
        }
        found = _gh(call, repo, f"actions/runs?{urllib.parse.urlencode(query)}")
        runs = _dicts(found.get("workflow_runs") if isinstance(found, dict) else None)
        if not runs:
            return None
        run_id = int(runs[0]["id"])
    raw = _gh(call, repo, f"actions/runs/{run_id}")
    if not isinstance(raw, dict):
        return None
    listed = _gh(call, repo, f"actions/runs/{run_id}/jobs?per_page=100")
    jobs = _dicts(listed.get("jobs") if isinstance(listed, dict) else None)
    workflow = str(raw.get("name", ""))
    return Pipeline(
        id=run_id,
        sha=str(raw.get("head_sha", "")),
        ref=str(raw.get("head_branch", "")),
        status=github.status_name(str(raw.get("status", "")), raw.get("conclusion")),
        url=str(raw.get("html_url", "")),
        jobs=tuple(
            sorted(
                (
                    Job(
                        id=int(j["id"]),
                        name=str(j.get("name", "")),
                        stage=workflow,
                        status=github.status_name(str(j.get("status", "")), j.get("conclusion")),
                        url=str(j.get("html_url", "")),
                    )
                    for j in jobs
                ),
                key=lambda j: j.id,
            )
        ),
    )


def pipeline(
    repo: ci_watch.GitlabRepo,
    *,
    sha: str | None = None,
    ref: str | None = None,
    pipeline_id: int | None = None,
    call: Call | None = None,
) -> Pipeline | None:
    """Return the newest pipeline (GitHub: workflow run) for ``sha`` or ``ref``, or by id."""
    if is_github(repo):
        return _gh_pipeline(repo, sha, ref, pipeline_id, call)
    call = call or gitlab.api
    if pipeline_id is None:
        query = {"per_page": "1", **({"sha": sha} if sha else {}), **({"ref": ref} if ref else {})}
        found = _dicts(_call(call, repo, f"pipelines?{urllib.parse.urlencode(query)}"))
        if not found:
            return None
        pipeline_id = int(found[0]["id"])
    raw = _call(call, repo, f"pipelines/{pipeline_id}")
    if not isinstance(raw, dict):
        return None
    jobs = _dicts(
        _call(call, repo, f"pipelines/{pipeline_id}/jobs?per_page=100&include_retried=false")
    )
    return Pipeline(
        id=pipeline_id,
        sha=str(raw.get("sha", "")),
        ref=str(raw.get("ref", "")),
        status=str(raw.get("status", "")),
        url=str(raw.get("web_url", "")),
        jobs=tuple(sorted((_job(j) for j in jobs), key=lambda j: j.id)),
    )


def run(
    repo: ci_watch.GitlabRepo,
    ref: str,
    *,
    workflow: str | None = None,
    call: Call | None = None,
) -> Pipeline:
    """Start a new pipeline on ``ref`` and return it.

    On GitHub this dispatches ``workflow`` (file name such as ``ci.yml``, or its id); the
    workflow needs a ``workflow_dispatch`` trigger.
    """
    if is_github(repo):
        if not workflow:
            raise CiError("GitHub needs the workflow to run, for example: ci run ci.yml")
        answer = _gh(
            call,
            repo,
            f"actions/workflows/{urllib.parse.quote(workflow)}/dispatches",
            "POST",
            {"ref": ref, "return_run_details": True},
        )
        run_id = answer.get("workflow_run_id") if isinstance(answer, dict) else None
        found = _gh_pipeline(repo, None, None if run_id else ref, run_id, call)
        if found is None:
            raise CiError(f"dispatched {workflow} on {ref}, but no run is listed yet")
        return found
    call = call or gitlab.api
    raw = _call(call, repo, f"pipeline?{urllib.parse.urlencode({'ref': ref})}", "POST")
    if not isinstance(raw, dict):
        raise CiError("GitLab did not return the new pipeline")
    found = pipeline(repo, pipeline_id=int(raw["id"]), call=call)
    if found is None:
        raise CiError(f"pipeline {raw['id']} vanished")
    return found


def play(repo: ci_watch.GitlabRepo, job_id: int, *, call: Call | None = None) -> Job:
    """Start a manual job and return it.

    GitHub has no manual jobs: ``job_id`` is a workflow run id, and every deployment of that
    run that waits for a reviewer is approved.
    """
    if is_github(repo):
        pending = _dicts(_gh(call, repo, f"actions/runs/{job_id}/pending_deployments"))
        envs = [
            int(p["environment"]["id"]) for p in pending if isinstance(p.get("environment"), dict)
        ]
        if not envs:
            raise CiError(f"run {job_id} has no deployment waiting for approval")
        _gh(
            call,
            repo,
            f"actions/runs/{job_id}/pending_deployments",
            "POST",
            {"environment_ids": envs, "state": "approved", "comment": "approved with cabildo"},
        )
        return Job(id=job_id, name="deployment", stage="", status="running", url="")
    call = call or gitlab.api
    raw = _call(call, repo, f"jobs/{job_id}/play", "POST")
    if not isinstance(raw, dict):
        raise CiError(f"GitLab did not return job {job_id}")
    return _job(raw)


def retry(repo: ci_watch.GitlabRepo, job_id: int, *, call: Call | None = None) -> Job:
    """Run a finished job again and return the new job (on GitHub: the same job id)."""
    if is_github(repo):
        _gh(call, repo, f"actions/jobs/{job_id}/rerun", "POST")
        return Job(id=job_id, name="", stage="", status="running", url="")
    call = call or gitlab.api
    raw = _call(call, repo, f"jobs/{job_id}/retry", "POST")
    if not isinstance(raw, dict):
        raise CiError(f"GitLab did not return a retry of job {job_id}")
    return _job(raw)


def job(repo: ci_watch.GitlabRepo, job_id: int, *, call: Call | None = None) -> Job:
    """Return one job by its id."""
    if is_github(repo):
        raw = _gh(call, repo, f"actions/jobs/{job_id}")
        if not isinstance(raw, dict):
            raise CiError(f"GitHub did not return job {job_id}")
        return Job(
            id=job_id,
            name=str(raw.get("name", "")),
            stage=str(raw.get("workflow_name", "")),
            status=github.status_name(str(raw.get("status", "")), raw.get("conclusion")),
            url=str(raw.get("html_url", "")),
        )
    raw = _call(call or gitlab.api, repo, f"jobs/{job_id}")
    if not isinstance(raw, dict):
        raise CiError(f"GitLab did not return job {job_id}")
    return _job(raw)


def trace(repo: ci_watch.GitlabRepo, job_id: int, *, call: Call | None = None) -> str:
    """Return the whole log of a job, as the forge stores it."""
    if is_github(repo):
        return str(_gh(call, repo, f"actions/jobs/{job_id}/logs") or "")
    return str(_call(call or gitlab.api, repo, f"jobs/{job_id}/trace") or "")


@dataclass(frozen=True)
class Summary:
    """One pipeline of a list, without its jobs. ``source`` is what started it."""

    id: int
    status: str
    ref: str
    sha: str
    source: str  # push, schedule, web, ... (GitHub: the event)
    name: str  # GitHub: the workflow
    created_at: str
    url: str


# GitLab's status names as GitHub's run list filters them
_GH_STATUS = {
    "failed": "failure",
    "canceled": "cancelled",
    "running": "in_progress",
    "pending": "queued",
    "manual": "waiting",
}


def pipelines(
    repo: ci_watch.GitlabRepo,
    *,
    ref: str | None = None,
    sha: str | None = None,
    status: str | None = None,
    source: str | None = None,
    limit: int = 10,
    call: Call | None = None,
) -> tuple[Summary, ...]:
    """The newest pipelines (GitHub: workflow runs) that fit every filter given.

    Raises:
        CiError: ``limit`` is not 1 to 100, or the forge refused the call.
    """
    if not 1 <= limit <= 100:
        raise CiError("limit must be 1 to 100")
    github_repo = is_github(repo)
    names = ("branch", "head_sha", "event") if github_repo else ("ref", "sha", "source")
    if github_repo and status:
        status = _GH_STATUS.get(status, status)
    filters = zip((*names, "status"), (ref, sha, source, status), strict=True)
    query = urllib.parse.urlencode(
        {"per_page": limit, **{name: value for name, value in filters if value}}
    )
    if github_repo:
        found = _gh(call, repo, f"actions/runs?{query}")
        runs = _dicts(found.get("workflow_runs") if isinstance(found, dict) else None)
    else:
        runs = _dicts(_call(call or gitlab.api, repo, f"pipelines?{query}"))
    return tuple(
        Summary(
            id=int(r["id"]),
            status=github.status_name(str(r.get("status", "")), r.get("conclusion"))
            if github_repo
            else str(r.get("status", "")),
            ref=str(r.get("head_branch" if github_repo else "ref") or ""),
            sha=str(r.get("head_sha" if github_repo else "sha", "")),
            source=str(r.get("event" if github_repo else "source", "")),
            name=str(r.get("name") or ""),
            created_at=str(r.get("created_at", "")),
            url=str(r.get("html_url" if github_repo else "web_url", "")),
        )
        for r in runs
    )


@dataclass(frozen=True)
class Excerpt:
    """Part of a job log. ``matched`` counts the lines that fit ``grep`` (None without one)."""

    text: str
    total_lines: int
    matched: int | None
    truncated: bool  # lines that fit were left out, from the start


def excerpt(log: str, *, grep: str | None = None, context: int = 0, tail: int = 100) -> Excerpt:
    """The last ``tail`` lines of ``log``, or of its lines that match ``grep``.

    ``grep`` is a Python regular expression; each match comes with ``context`` lines around
    it, numbered as ``grep -n`` does, with ``--`` between separate groups.

    Raises:
        CiError: ``grep`` is not a regular expression, or ``tail`` is below 1.
    """
    if tail < 1:
        raise CiError("tail must be 1 or more")
    lines = ci_watch.clean_lines(log)
    shown, matched = lines, None
    if grep is not None:
        try:
            pattern = re.compile(grep)
        except re.error as e:
            raise CiError(f"bad grep pattern: {e}") from e
        hits = {i for i, line in enumerate(lines) if pattern.search(line)}
        matched = len(hits)
        around = max(context, 0)
        keep = sorted(
            {j for i in hits for j in range(max(i - around, 0), min(i + around + 1, len(lines)))}
        )
        shown = []
        for before, i in zip([None, *keep], keep, strict=False):
            if around and before is not None and i > before + 1:
                shown.append("--")
            shown.append(f"{i + 1}{':' if i in hits else '-'}{lines[i]}")
    text = "\n".join(shown[-tail:])
    truncated = len(shown) > tail or len(text) > LOG_CHARS
    return Excerpt(text[-LOG_CHARS:], len(lines), matched, truncated)


async def wait(
    fetch: Callable[[], Pipeline | Job | None],
    *,
    limit_s: float,
    appear: float = ci_watch.APPEAR_SECONDS,
    every: float = ci_watch.POLL_SECONDS,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    now: Callable[[], float] = time.monotonic,
) -> Pipeline | Job | None:
    """Call ``fetch`` until what it returns stops running, and return that.

    ``limit_s`` is cut to ``waits.MAX_WAIT_S``. After ``limit_s`` seconds it returns the last answer, still running. It returns None when
    ``fetch`` found nothing for ``appear`` seconds. ``fetch`` runs in a thread.

    Raises:
        CiError: ``fetch`` failed ``MAX_ERRORS`` times in a row.
    """
    limit_s = min(limit_s, waits.MAX_WAIT_S)
    start = now()
    found: Pipeline | Job | None = None
    errors = 0
    while True:
        try:
            found = await asyncio.to_thread(fetch)
            errors = 0
        except CiError:
            errors += 1
            if errors >= MAX_ERRORS:
                raise
        else:
            if found is not None and not running(found.status):
                return found
        waited = now() - start
        if waited >= limit_s or (found is None and not errors and waited >= appear):
            return found
        await sleep(max(min(every, limit_s - waited), 1.0))


def failed_logs(
    repo: ci_watch.GitlabRepo, jobs: tuple[Job, ...], *, call: Call | None = None
) -> tuple[ci_watch.FailedJob, ...]:
    """The log tails of the failed jobs, those that fail the pipeline first."""
    failed = sorted((j for j in jobs if j.status == "failed"), key=lambda j: j.allow_failure)
    out: list[ci_watch.FailedJob] = []
    for j in failed[: ci_watch.MAX_FAILED_JOBS]:
        try:
            tail = ci_watch.clean_tail(trace(repo, j.id, call=call))[-LOG_CHARS // 3 :]
        except CiError as e:
            tail = f"(could not fetch the log: {e})"
        out.append(ci_watch.FailedJob(j.id, j.name, j.stage, j.url, tail))
    return tuple(out)


def find_job(p: Pipeline, name_or_id: str) -> Job | None:
    """Return the job of ``p`` whose id or name is ``name_or_id``."""
    for job in p.jobs:
        if name_or_id in (str(job.id), job.name):
            return job
    return None


def lines(p: Pipeline) -> str:
    """Render ``p`` as tab-separated lines: a header line, then ``status stage name id`` per job."""
    head = f"pipeline\t{p.status}\t{p.ref}\t{p.sha[:8]}\t{p.id}\t{p.url}"
    rows = [f"{j.status}\t{j.stage}\t{j.name}\t{j.id}" for j in p.jobs]
    return "\n".join([head, *rows])


def as_dict(p: Pipeline) -> dict[str, Any]:
    """Return ``p`` as plain data for ``--json`` and the MCP tools."""
    return asdict(p)
