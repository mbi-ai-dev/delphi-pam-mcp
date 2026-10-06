#!/usr/bin/env bash
# Test a built delphi-pam-mcp wheel the way a user gets it: installed into a
# fresh venv on the key4hep Python (already set up by the caller), *without*
# this checkout's src/ or .venv.
#
# Usage: scripts/test_install.sh WHEEL [JUNIT_XML]
#
#   WHEEL      the wheel to install (dist/delphi_pam_mcp-*.whl)
#   JUNIT_XML  optional pytest JUnit report path (for GitLab's test report)
#
# Runs, from the checkout this script lives in:
#   1. install: pip install of the wheel (mcp from PyPI), commands and package
#      from the venv, the packaged externals.csv present
#   2. the test suite against the *installed* package
#   3. if $DELPHI_PAM is set (the DELPHI setup): the real thing -- the index
#      built from the DELPHI sources by delphi-pam-index, then the installed
#      server over MCP stdio (scripts/mcp_smoke.py), then a second start that
#      must reuse the index; cache and state in a temporary directory

set -euo pipefail

[ $# -ge 1 ] || { sed -n '6,10s/^# \{0,1\}//p' "$0" >&2; exit 2; }
wheel=$(cd "$(dirname "$1")" && pwd)/$(basename "$1")
junit=${2:-}
# absolute: pytest runs from a temporary directory below
[ -z "$junit" ] || junit="$(cd "$(dirname "$junit")" && pwd)/$(basename "$junit")"
repo=$(cd "$(dirname "$0")/.." && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

step() { echo; echo "=== $*"; }
fail() { echo "test_install.sh: FAILED: $*" >&2; exit 1; }

[ -f "$wheel" ] || fail "no wheel $wheel"
[ -n "${KEY4HEP_STACK:-}" ] || fail "set up the key4hep release first"

step "install $(basename "$wheel")"
venv=$work/venv
# --system-site-packages: key4hep's packages stay visible, pip adds what mcp is missing
python3 -m venv --system-site-packages "$venv"
"$venv/bin/python" -m pip install --quiet --disable-pip-version-check "$wheel"
for cmd in delphi-pam-mcp delphi-pam-index delphi-pam-summarize; do
    [ -x "$venv/bin/$cmd" ] || fail "$cmd not installed"
    "$venv/bin/$cmd" --help >/dev/null || fail "$cmd --help"
done
module=$(cd "$work" && "$venv/bin/python" -c 'import delphi_pam_mcp; print(delphi_pam_mcp.__file__)')
case "$module" in
    "$venv"/*) ;;
    *) fail "delphi_pam_mcp imported from $module, not from the venv" ;;
esac
(cd "$work" && "$venv/bin/python" -c '
from importlib import resources
assert resources.files("delphi_pam_mcp").joinpath("data/externals.csv").is_file()') \
    || fail "externals.csv not in the installed package"
echo "ok: commands and package from $venv"

step "tests against the install"
pytest_args=(-p no:cacheprovider "$repo/tests")
[ -n "$junit" ] && pytest_args+=(--junitxml "$junit")
(cd "$work" && "$venv/bin/python" -m pytest "${pytest_args[@]}")

if [ -z "${DELPHI_PAM:-}" ]; then
    echo
    echo "test_install.sh: DELPHI_PAM not set, skipping the tests on the DELPHI sources"
else
    # keep the user's (or runner's) cache and notes out of it
    export XDG_CACHE_HOME=$work/cache DELPHI_PAM_STATE=$work/state
    unset DELPHI_PAM_DB

    step "index of $DELPHI_PAM"
    "$venv/bin/delphi-pam-index"
    idx=$(ls "$XDG_CACHE_HOME"/delphi-pam/*.sqlite 2>/dev/null) || true
    [ -n "$idx" ] && [ "$(wc -w <<<"$idx")" = 1 ] && [ -s "$idx" ] \
        || fail "expected one index in $XDG_CACHE_HOME/delphi-pam, got: ${idx:-none}"
    "$venv/bin/delphi-pam-index" | grep -q "up to date" || fail "unchanged sources rebuilt the index"
    "$venv/bin/delphi-pam-index" --list | grep -qF "$(basename "$idx")" || fail "--list does not show $idx"

    step "MCP server over stdio"
    python3 "$repo/scripts/mcp_smoke.py" "$venv/bin/delphi-pam-mcp"
    grep -q "mcp_smoke test note" "$DELPHI_PAM_STATE/annotations.jsonl" \
        || fail "the note did not reach $DELPHI_PAM_STATE/annotations.jsonl"
    # the note is in the store, so a new index must carry it
    "$venv/bin/delphi-pam-index" --force -q
    python3 - "$idx" <<'EOF' || fail "the note was lost in a rebuild"
import sqlite3, sys
n = sqlite3.connect(sys.argv[1]).execute("SELECT count(*) FROM annotations WHERE text='mcp_smoke test note'").fetchone()[0]
sys.exit(n != 1)
EOF
    echo "ok: index built and reused, server answers, notes survive a rebuild"
fi

echo
echo "test_install.sh: all install tests passed"
