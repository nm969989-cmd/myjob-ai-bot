#!/usr/bin/env bash
# Push the current branch to GitHub using a token from the environment.
#
# Usage:
#   GH_TOKEN=ghp_xxx scripts/push_to_github.sh [branch]
#
# The token needs `repo` (or fine-grained Contents: read/write, plus Workflows:
# read/write if .github/workflows changed). It is passed to git only for this
# command via an ephemeral askpass helper — never written to .git/config or
# ~/.git-credentials.
set -euo pipefail

BRANCH="${1:-$(git rev-parse --abbrev-ref HEAD)}"
TOKEN="${GH_TOKEN:-${GITHUB_TOKEN:-}}"

if [ -z "$TOKEN" ]; then
  echo "ERROR: GH_TOKEN (or GITHUB_TOKEN) is not set." >&2
  echo "Create one at https://github.com/settings/tokens and re-run:" >&2
  echo "  GH_TOKEN=<token> scripts/push_to_github.sh $BRANCH" >&2
  exit 1
fi

if ! git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  echo "ERROR: run this from inside the repository." >&2
  exit 1
fi

if [ -n "$(git status --porcelain)" ]; then
  echo "ERROR: working tree has uncommitted changes; commit first." >&2
  exit 1
fi

REMOTE_URL="$(git remote get-url origin)"
# Strip any embedded credentials before reporting.
SAFE_URL="$(printf '%s' "$REMOTE_URL" | sed -E 's#://[^/@]+@#://#')"
echo "Pushing $BRANCH to $SAFE_URL ..."

ASKPASS="$(mktemp)"
trap 'rm -f "$ASKPASS"' EXIT
cat >"$ASKPASS" <<'EOS'
#!/usr/bin/env sh
case "$1" in
  Username*) printf '%s\n' "x-access-token" ;;
  Password*) printf '%s\n' "$GH_TOKEN" ;;
esac
EOS
chmod 700 "$ASKPASS"

GIT_ASKPASS="$ASKPASS" GH_TOKEN="$TOKEN" git push origin "HEAD:refs/heads/$BRANCH"
echo "Pushed. Remote CI workflows should now run on $BRANCH."
