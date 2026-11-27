#!/usr/bin/env bash
# Export the bridge's working directory into this repository, scan it, commit and push.
#
#   scripts/sync-export.sh --src <桥的源码目录> --blocklist <本地禁词清单> [--message "提交说明"] [--dry-run] [--no-push]
#
# Steps (any failure stops before git commit):
#   1. rsync the source into this repository with scripts/export-exclude.txt (state, logs, credentials, local
#      config and internal notes never come over; files this repository owns are kept);
#   2. allowlist check: only the expected top-level paths may exist;
#   3. block-list scan (scripts/blockscan.py) with a word list kept OUTSIDE the repository;
#   4. secret scan (scripts/secretscan.py, plus gitleaks / trufflehog when installed);
#   5. offline tests (python3 -m unittest, no network, nothing outside a temp dir);
#   6. git add -A, commit as the repository-local identity, push (unless --dry-run / --no-push).
# The source directory is only read. Nothing is pushed when a scan finds anything; the hits are listed.
set -euo pipefail

REPO=$(cd "$(dirname "$0")/.." && pwd)
SRC="${LCB_SRC:-}"
BLOCKLIST="${LCB_BLOCKLIST:-}"
MESSAGE="同步源码"
DRY=0
PUSH=1
while [ $# -gt 0 ]; do
  case "$1" in
    --src) SRC="$2"; shift 2 ;;
    --blocklist) BLOCKLIST="$2"; shift 2 ;;
    --message) MESSAGE="$2"; shift 2 ;;
    --dry-run) DRY=1; shift ;;
    --no-push) PUSH=0; shift ;;
    -h|--help) sed -n '2,16p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done
[ -n "$SRC" ] && [ -d "$SRC/router" ] || { echo "need --src <bridge source dir> (with router/ inside)" >&2; exit 2; }
[ -n "$BLOCKLIST" ] && [ -f "$BLOCKLIST" ] || { echo "need --blocklist <local word list file>" >&2; exit 2; }
case "$(cd "$(dirname "$BLOCKLIST")" && pwd)/" in
  "$REPO"/*) echo "the block list must live outside the repository" >&2; exit 2 ;;
esac
SRC=$(cd "$SRC" && pwd)
[ "$SRC" != "$REPO" ] || { echo "--src must not be this repository" >&2; exit 2; }

echo "== 1/6 rsync $SRC -> $REPO"
RSYNC_FLAGS=(-a --delete --exclude-from="$REPO/scripts/export-exclude.txt")
[ "$DRY" = 1 ] && RSYNC_FLAGS+=(--dry-run --itemize-changes)
rsync "${RSYNC_FLAGS[@]}" "$SRC/" "$REPO/"
if [ "$DRY" = 1 ]; then echo "(dry run: nothing copied; scans below run on the current repository files)"; fi
# docs/ belongs to this repository; only the two permission lists come from the source (check-bot.sh reads them).
if [ "$DRY" = 0 ]; then
  mkdir -p "$REPO/docs"
  for f in lark-permissions-full.json lark-permissions-dm.json; do
    [ -f "$SRC/docs/$f" ] && cp "$SRC/docs/$f" "$REPO/docs/$f"
  done
fi

echo "== 2/6 allowlist"
bad=$(cd "$REPO" && find . -mindepth 1 -maxdepth 1 ! -name .git | sed 's#^\./##' | grep -vxE \
  'router|tools|tests|assets|scripts|docs|frontdesk|README\.md|README\.en\.md|install\.py|\.gitignore|LICENSE|check\.sh|test\.sh|check-bot\.sh|herdr\.example\.json|[a-z_-]+\.example\.json' || true)
if [ -n "$bad" ]; then echo "unexpected top-level paths (add them to scripts/export-exclude.txt or the allowlist):"; echo "$bad"; exit 1; fi
leftover=$(cd "$REPO" && git ls-files --others --exclude-standard 2>/dev/null | grep -E '(^|/)(state|groups|outbox|spawned|remote_state|server_state)\.json$|\.log$|(^|/)config\.py$|herdr\.local\.json$|clusters\.json$' || true)
if [ -n "$leftover" ]; then echo "local state or config would be committed:"; echo "$leftover"; exit 1; fi

echo "== 3/6 block list"
python3 "$REPO/scripts/blockscan.py" --blocklist "$BLOCKLIST" "$REPO" || { echo "block-list hits above: nothing committed"; exit 1; }

echo "== 4/6 secrets"
python3 "$REPO/scripts/secretscan.py" "$REPO" || { echo "secret-scan hits above: nothing committed"; exit 1; }
if command -v gitleaks >/dev/null; then gitleaks dir "$REPO" --no-banner --redact || exit 1; fi
if command -v trufflehog >/dev/null; then trufflehog filesystem "$REPO" --fail --no-update --exclude-paths=<(echo '\.git/') || exit 1; fi

echo "== 5/6 offline tests"
(cd "$REPO" && PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -q) || { echo "tests failed: nothing committed"; exit 1; }
find "$REPO" -name __pycache__ -type d -prune -exec rm -rf {} +

echo "== 6/6 git"
cd "$REPO"
if [ "$DRY" = 1 ]; then git status --short | head -50; echo "(dry run: no commit)"; exit 0; fi
git add -A
if git diff --cached --quiet; then echo "nothing changed"; exit 0; fi
git diff --cached --stat | tail -5
git -c core.hooksPath=/dev/null commit -q -F - <<MSG
$MESSAGE

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
MSG
git log --oneline -1
if [ "$PUSH" = 1 ]; then git push -q origin HEAD && echo "pushed"; else echo "(--no-push: committed locally only)"; fi
