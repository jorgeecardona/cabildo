#!/usr/bin/env bash
# The referee. The daemon runs this from the repo root before it pushes, and a
# non-zero exit means nothing pushes.
#
# Repo-owned on purpose: the agent asking to push does not get to choose the
# thing that judges it. Keep it fast and keep it honest — a gate nobody waits
# for gets deleted, and a gate that exits 0 on a broken suite is worse than no
# gate at all, because it hands out confidence nobody earned.
#
# It holds every check of `make check`, so the pre-push hook does not repeat them
# on a daemon push (REL-16). The checks run at the same time.
set -euo pipefail

cd "$(dirname "$0")/.."

# A push that changes only product/, docs/ or *.md has no code to check. An empty
# list means the daemon could not tell, so everything runs.
docs_only() {
    [[ -n "${CABILDO_CHANGED_FILES:-}" ]] &&
        ! grep -qvE '^(product/|docs/)|\.md$' <<<"$CABILDO_CHANGED_FILES"
}

# The daemon rebases before it runs this, which can bump __version__; re-sync so
# the installed metadata matches src/ (test_version compares the two).
if command -v uv >/dev/null 2>&1; then uv sync -q --frozen; fi

# Pick the interpreter, in order: an explicit $PYTHON; the repo's own venv
# (uv-managed and editable, so it tracks src/); Jorge's ~/.venv; then whatever
# python3 is on PATH. The repo venv comes before ~/.venv on purpose: a stale
# package install in ~/.venv silently tests old code, which is exactly the false
# "gate passed" this file exists to prevent. The daemon may run this from a
# service unit with a thinner environment, hence the fallbacks.
PY="${PYTHON:-}"
if [[ -z "$PY" ]]; then
    if [[ -x ".venv/bin/python" ]]; then PY=".venv/bin/python"
    elif [[ -x "$HOME/.venv/bin/python" ]]; then PY="$HOME/.venv/bin/python"
    else PY="python3"; fi
fi

echo "gate: $("$PY" --version) · $(git rev-parse --short HEAD)"

if docs_only; then
    echo "gate: only product/, docs/ or *.md changed: no code checks"
    # The register is what such a push changes: a lint error stops it.
    "$(dirname "$PY")/prodc" lint 2>&1 | tail -40
    exit
fi

logs=$(mktemp -d)
trap 'rm -rf "$logs"' EXIT
declare -A pids

start() { # name, command...
    local name=$1
    shift
    ( "$@" ) >"$logs/$name" 2>&1 &
    pids[$name]=$!
}

# The VS Code extension: type check and tests. Its tests also compare its records with src/.
vscode() { cd packages/vscode && pnpm install --frozen-lockfile --silent && pnpm test; }

start lint "$PY" -m ruff check src tests
start format "$PY" -m ruff format --check src tests
start typecheck "$PY" -m pyright
# 4 workers: more makes this machine throttle for heat.
# TMPDIR puts their temporary files with the logs, so the trap removes them. Not --basetemp:
# each forked worker would remove and remake the same folder.
start tests env TMPDIR="$logs" "$PY" -m pytest -q --parallel=fork --parallel-workers=4
start vscode vscode

failed=()
for name in lint format typecheck vscode tests; do
    wait "${pids[$name]}" || failed+=("$name")
    echo "== $name"
    tail -5 "$logs/$name"
done
# The daemon keeps the end of this output, so the failures come last.
for name in "${failed[@]}"; do
    echo "== FAILED: $name"
    tail -60 "$logs/$name"
done
[[ ${#failed[@]} -eq 0 ]]
