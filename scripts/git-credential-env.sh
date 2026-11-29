#!/bin/sh
# git credential helper for nas-autodeploy.sh: answers github.com with GITHUB_READ_TOKEN from the repo's .env.
# Needed only when the repository is private (a public one never asks). The token never appears on a
# command line (ps); git runs this as the checkout's owner, who can read .env.
[ "$1" = get ] || exit 0
ok=
while IFS= read -r line; do
  case "$line" in host=github.com) ok=1 ;; esac
done
[ -n "$ok" ] || exit 0
T=$(sed -n 's/^GITHUB_READ_TOKEN=//p' "$(dirname "$0")/../.env" 2>/dev/null | tr -d '"\r' | head -n 1)
[ -n "$T" ] || exit 0
printf 'username=x-access-token\npassword=%s\n' "$T"
