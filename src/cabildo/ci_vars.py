"""CI/CD variables of the GitLab project you are in: list, set and delete them.

A value goes to GitLab in the JSON body of the request, never in the URL, and nothing here
returns one. It can come from 1Password, a file or a ``.env`` file, so a secret does not have
to be written in an agent's tool call.
"""

from __future__ import annotations

import re
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from . import ci, envfile, gitlab, onepassword
from .ci_watch import GitlabRepo

Call = Callable[..., object]  # gitlab.api(host, endpoint, method="GET", body=None)
Kind = Literal["env_var", "file"]

_KEY = re.compile(r"[A-Za-z0-9_]{1,255}")
_PAGE = 100


@dataclass(frozen=True)
class Variable:
    """One variable as GitLab describes it, without its value."""

    key: str
    environment_scope: str
    variable_type: str
    protected: bool
    masked: bool
    hidden: bool
    raw: bool
    description: str


@dataclass(frozen=True)
class Source:
    """A value to store, and ``origin``: where it came from, safe to show to a person."""

    value: onepassword.Secret
    origin: str


@dataclass(frozen=True)
class Settings:
    """What to set besides the value. None keeps what the variable has."""

    variable_type: Kind | None = None
    protected: bool | None = None
    masked: bool | None = None
    raw: bool | None = None
    description: str | None = None


def source(
    key: str,
    *,
    value: str | None = None,
    value_file: str | None = None,
    env_file: str | None = None,
    base: Path,
) -> Source:
    """The value for ``key`` from exactly one of the three places.

    ``value`` is the text itself, or an ``op://`` reference. ``value_file`` gives the whole
    file. ``env_file`` gives its entry named ``key``. Relative paths start at ``base``.

    Raises:
        ci.CiError: not exactly one place, an unreadable file, no such entry, or 1Password
            refused. The message never holds a value.
    """
    if sum(x is not None for x in (value, value_file, env_file)) != 1:
        raise ci.CiError("give exactly one of value, value_file or env_file")
    if value is not None:
        if value.startswith(envfile.REF_PREFIX):
            return Source(_from_op(value), value)
        return Source(onepassword.Secret(value), "the text in the tool call")
    path = (base / Path(value_file or env_file or "").expanduser()).resolve()
    try:
        if value_file is not None:
            return Source(onepassword.Secret(path.read_text(encoding="utf-8")), f"file {path}")
        entry = next((e for e in envfile.read(path).entries if e.name == key), None)
    except UnicodeError:
        raise ci.CiError(f"{path} is not UTF-8 text") from None
    except (OSError, envfile.EnvFileError) as e:
        raise ci.CiError(f"cannot read {path}: {e}") from e
    if entry is None:
        raise ci.CiError(f"{path} has no entry {key}")
    if entry.reference:
        return Source(_from_op(entry.value), f"{entry.value} (named in {path})")
    return Source(onepassword.Secret(entry.value), f"entry {key} of {path}")


def _from_op(ref: str) -> onepassword.Secret:
    try:
        return onepassword.read(ref)
    except onepassword.OpError as e:
        raise ci.CiError(str(e)) from e


def _call(
    call: Call | None,
    repo: GitlabRepo,
    endpoint: str,
    method: str = "GET",
    body: dict[str, Any] | None = None,
) -> object:
    if ci.is_github(repo):
        raise ci.CiError("the CI/CD variable tools work on GitLab only")
    try:
        return (call or gitlab.api)(repo.host, f"{repo.api}/{endpoint}", method, body)
    except gitlab.GitlabError as e:
        text = str(e)
        secret = str(body.get("value", "")) if body else ""
        if secret:
            text = text.replace(secret, "<value>")
        raise ci.CiError(text) from None


def _variable(raw: dict[str, Any]) -> Variable:
    return Variable(
        key=str(raw["key"]),
        environment_scope=str(raw.get("environment_scope", "*")),
        variable_type=str(raw.get("variable_type", "env_var")),
        protected=bool(raw.get("protected")),
        masked=bool(raw.get("masked")),
        hidden=bool(raw.get("hidden")),
        raw=bool(raw.get("raw")),
        description=str(raw.get("description") or ""),
    )


def variables(repo: GitlabRepo, *, call: Call | None = None) -> tuple[Variable, ...]:
    """Every variable of the project, without values."""
    found: list[Variable] = []
    page = 1
    while True:
        answer = _call(call, repo, f"variables?per_page={_PAGE}&page={page}")
        if not isinstance(answer, list):
            raise ci.CiError("GitLab did not return a list of variables")
        found += [_variable(v) for v in answer if isinstance(v, dict)]
        if len(answer) < _PAGE:
            return tuple(found)
        page += 1


def find(repo: GitlabRepo, key: str, scope: str, *, call: Call | None = None) -> Variable | None:
    """The variable ``key`` of exactly this environment scope, or None.

    Raises:
        ci.CiError: ``key`` is not a name GitLab accepts, or the call failed.
    """
    if not _KEY.fullmatch(key):
        raise ci.CiError("a key has only A-Z, a-z, 0-9 and _, at most 255 characters")
    return next(
        (v for v in variables(repo, call=call) if (v.key, v.environment_scope) == (key, scope)),
        None,
    )


def _one(key: str, scope: str) -> str:
    """The endpoint of one variable of one environment scope."""
    return f"variables/{key}?{urllib.parse.urlencode({'filter[environment_scope]': scope})}"


def store(
    repo: GitlabRepo,
    key: str,
    scope: str,
    new: Source,
    settings: Settings,
    existing: Variable | None,
    *,
    call: Call | None = None,
) -> Variable:
    """Create the variable, or update ``existing``, and return it.

    A new variable is ``raw`` unless ``settings`` says otherwise, so GitLab does not expand a
    ``$`` in it. A value of an ``env_var`` loses its final newline, which a file usually has.
    """
    value = new.value.reveal()
    kind = settings.variable_type or (existing.variable_type if existing else "env_var")
    if kind != "file":
        value = value.removesuffix("\n")
    body: dict[str, Any] = {
        name: given
        for name, given in (
            ("variable_type", settings.variable_type),
            ("protected", settings.protected),
            ("masked", settings.masked),
            ("raw", settings.raw),
            ("description", settings.description),
        )
        if given is not None
    }
    body["value"] = value
    if existing is None:
        body = {"raw": True, **body, "key": key, "environment_scope": scope}
        answer = _call(call, repo, "variables", "POST", body)
    else:
        answer = _call(call, repo, _one(key, scope), "PUT", body)
    if not isinstance(answer, dict):
        raise ci.CiError(f"GitLab did not return the variable {key}")
    return _variable(answer)


def delete(repo: GitlabRepo, key: str, scope: str, *, call: Call | None = None) -> None:
    """Delete the variable ``key`` of this environment scope."""
    _call(call, repo, _one(key, scope), "DELETE")
