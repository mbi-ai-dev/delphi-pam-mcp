#!/usr/bin/env bash
# Cut a delphi-pam-mcp release: bump the version, regenerate CHANGELOG.md
# with git-cliff, commit, and create an annotated tag vX.Y.Z whose message is
# this release's notes. Pushing that tag makes the GitHub Actions tag run
# build the wheel and sdist, test the installed wheel, push the image and create
# the GitHub release with both files, using the tag message as the release
# description (see .github/workflows/ci.yml).
#
# Usage: scripts/release.sh [--dry-run] [--push] [VERSION]
#
#   VERSION    X.Y.Z (a leading "v" is fine); default: what git-cliff infers
#              from the commits since the last tag (cliff.toml's [bump])
#   --dry-run  only show the version and release notes; change nothing
#   --push     also push the release commit and tag to origin (atomically);
#              without it, the push command is printed instead
#
# Requires git-cliff, a clean working tree, and the `main` branch in sync
# with origin/main.

set -euo pipefail

branch=main
remote=origin
dry_run=false
push=false
version=""

usage() { sed -n '9,18s/^# \{0,1\}//p' "$0"; }
die() { echo "release.sh: $*" >&2; exit 1; }

while [ $# -gt 0 ]; do
    case "$1" in
        --dry-run) dry_run=true ;;
        --push) push=true ;;
        -h|--help) usage; exit 0 ;;
        -*) usage >&2; die "unknown option $1" ;;
        *) [ -z "$version" ] || die "more than one VERSION given"; version="$1" ;;
    esac
    shift
done

cd "$(git rev-parse --show-toplevel)"
# git-cliff logs INFO lines to stderr by default (Rust env_logger).
export RUST_LOG="${RUST_LOG:-warn}"
command -v git-cliff >/dev/null || die "git-cliff not found (https://git-cliff.org)"

pyproject=pyproject.toml
current=$(sed -n 's/^version *= *"\(.*\)"/\1/p' "$pyproject")
[ -n "$current" ] || die "no version found in $pyproject"

# --- checks (warnings only for --dry-run) --------------------------------------
problems=()
[ "$(git rev-parse --abbrev-ref HEAD)" = "$branch" ] || problems+=("not on branch $branch")
[ -z "$(git status --porcelain)" ] || problems+=("working tree not clean (commit or stash first)")
if git fetch --quiet "$remote" "$branch" 2>/dev/null; then
    [ "$(git rev-parse HEAD)" = "$(git rev-parse FETCH_HEAD)" ] || problems+=("$branch is not in sync with $remote/$branch")
else
    problems+=("could not fetch $remote/$branch")
fi
if [ ${#problems[@]} -gt 0 ]; then
    for p in "${problems[@]}"; do echo "release.sh: ${p}" >&2; done
    $dry_run || die "fix the above first"
    echo "(continuing anyway: --dry-run)" >&2
fi

# --- version ------------------------------------------------------------------
if [ -z "$version" ]; then
    version=$(git-cliff --bumped-version 2>/dev/null)
fi
version=${version#v}
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "not an X.Y.Z version: $version"
tag="v$version"
git rev-parse -q --verify "refs/tags/$tag" >/dev/null && die "tag $tag already exists"

last_tag=$(git describe --tags --abbrev=0 --match 'v[0-9]*.[0-9]*.[0-9]*' 2>/dev/null || true)
if [ -n "$last_tag" ] && [ "$(printf '%s\n%s\n' "${last_tag#v}" "$version" | sort -V | tail -1)" != "$version" ]; then
    die "$version is not newer than the last release $last_tag"
fi

# --- release notes --------------------------------------------------------------
notes=$(mktemp)
trap 'rm -f "$notes"' EXIT
if [ -n "$last_tag" ] && [ "$(git rev-list --count "$last_tag"..HEAD)" -eq 0 ]; then
    die "no commits since $last_tag -- nothing to release"
fi
git-cliff --unreleased --tag "$tag" --strip all > "$notes"

echo "Release $tag (${pyproject}: $current -> $version, previous release: ${last_tag:-none})"
echo
cat "$notes"
echo

if $dry_run; then
    echo "(dry run: nothing changed)"
    exit 0
fi

# --- bump, changelog, commit, tag -------------------------------------------------
if [ "$current" != "$version" ]; then
    sed -i "s/^version *= *\"$current\"/version = \"$version\"/" "$pyproject"
fi
git-cliff --tag "$tag" --output CHANGELOG.md
git add "$pyproject" CHANGELOG.md
git commit --quiet -m "chore(release): $tag"
# --cleanup=verbatim: keep the notes' markdown "#" headings, which git would
# otherwise drop as comment lines.
git tag --annotate --cleanup=verbatim --file "$notes" "$tag"
echo "Created release commit $(git rev-parse --short HEAD) and tag $tag."

push_cmd=(git push --atomic "$remote" "HEAD:$branch" "$tag")
if $push; then
    "${push_cmd[@]}"
    echo "Pushed: the tag pipeline builds and publishes the release."
else
    echo "Review it (git show $tag), then push, which triggers the release pipeline:"
    echo "  ${push_cmd[*]}"
    echo "(or undo: git tag -d $tag && git reset --hard HEAD~1)"
fi
