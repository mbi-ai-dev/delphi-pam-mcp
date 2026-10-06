# Source this file: sets up Key4hep and the project venv (created with uv on first use).
#   source setup.sh            then: delphi-pam-index / delphi-pam-summarize / delphi-pam-mcp
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# KEY4HEP_RELEASE (e.g. 2026-04-08) pins the Key4hep stack; default is the latest release.
source "${KEY4HEP_SETUP:-/cvmfs/sw.hsf.org/key4hep/setup.sh}" ${KEY4HEP_RELEASE:+-r "$KEY4HEP_RELEASE"}
if [ ! -x "$HERE/.venv/bin/python" ]; then
    uv venv --system-site-packages --python "$(command -v python3)" "$HERE/.venv"
    VIRTUAL_ENV="$HERE/.venv" uv pip install -e "$HERE"
fi
source "$HERE/.venv/bin/activate"
