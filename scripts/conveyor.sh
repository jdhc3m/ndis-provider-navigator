#!/bin/bash
# NDIS conveyor: start the next ticket when the previous PR merges.
# Loaded by launchd (ai.opencode.ndis-conveyor) every 15 minutes; also safe to
# run by hand. Contract lives in docs/harness/STATE.md ("Decision 2026-12-14").
# Pause the whole conveyor with:  touch ~/NDIS/conveyor.pause   (rm to resume).
set -u
export GH_HOST=github.com
export PATH="/Users/jackson/.nvm/versions/node/v24.18.0/bin:/Users/jackson/.local/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH"
REPO="$HOME/ndis-provider-navigator"
NDIS_HOME="$HOME/NDIS"
LOG="$NDIS_HOME/conveyor.log"
PAUSE="$NDIS_HOME/conveyor.pause"
LOCK="$NDIS_HOME/.conveyor.lock"
CONFIG="$NDIS_HOME/conveyor.config.json"

log() { echo "$(date '+%Y-%m-%d %H:%M:%S') $*" >> "$LOG"; }

DRY=0
[ "${1:-}" = "--dry-run" ] && DRY=1

if [ -e "$PAUSE" ]; then
  [ $DRY = 1 ] && echo "paused ($PAUSE present)"
  exit 0
fi

# One cycle at a time; a lock older than 4h is stale and gets cleared.
if ! mkdir "$LOCK" 2>/dev/null; then
  if [ -n "$(find "$LOCK" -maxdepth 0 -mmin +240 2>/dev/null)" ]; then
    rmdir "$LOCK" 2>/dev/null || true
  fi
  exit 0
fi
trap 'rmdir "$LOCK" 2>/dev/null' EXIT

cd "$REPO" || { log "error: repo missing at $REPO"; exit 1; }
command -v opencode >/dev/null 2>&1 || { log "error: opencode not on PATH"; exit 1; }
command -v gh >/dev/null 2>&1 || { log "error: gh not on PATH"; exit 1; }

# An open PR means a cycle is in flight or awaiting CI/merge — idle.
open_prs=$(gh pr list --state open --limit 1 --json number -q 'length' 2>/dev/null)
[ "$open_prs" != "0" ] && { [ $DRY = 1 ] && echo "idle: open PR exists"; exit 0; }

# Lowest-numbered open ticket issue without the blocked label. The Postgres
# migration epic (label postgres-migration) is queued ahead of the LangGraph
# phase per STATE.md; fall back to any open ticket once the epic is done.
issue=$(gh issue list --label ticket --label postgres-migration --state open \
  --limit 100 --json number,labels \
  -q '[.[] | select((.labels | map(.name)) | index("blocked") | not) | .number] | min // 0')
if [ "$issue" = "0" ] || [ -z "$issue" ]; then
  issue=$(gh issue list --label ticket --state open --limit 100 --json number,labels \
    -q '[.[] | select((.labels | map(.name)) | index("blocked") | not) | .number] | min // 0')
fi
[ "$issue" = "0" ] && { [ $DRY = 1 ] && echo "idle: no eligible ticket issue"; exit 0; }

# A ticket that failed a cycle is retried only after 12h.
fail_file="$NDIS_HOME/.conveyor.fail.$issue"
if [ -f "$fail_file" ] && [ -z "$(find "$fail_file" -maxdepth 0 -mmin +720 2>/dev/null)" ]; then
  [ $DRY = 1 ] && echo "idle: issue #$issue failed recently; cooling down"
  exit 0
fi
[ -f "$fail_file" ] && rm -f "$fail_file"

if [ $DRY = 1 ]; then echo "would start issue #$issue"; exit 0; fi

log "starting issue #$issue"
git fetch origin main -q && git checkout main -q && git pull -q --ff-only || {
  log "error: main sync failed"; touch "$fail_file"; exit 1
}

# The unattended prompt: quoted heredoc, then substitute the ticket number.
PROMPT_FILE="$NDIS_HOME/.conveyor.prompt"
cat > "$PROMPT_FILE" <<'EOF'
You are the foreman for jdhc3m/ndis-provider-navigator (this repository).
Implement the open ticket issue TICKET_REF end-to-end, unattended.
Start by reading AGENTS.md and docs/harness/STATE.md, then the issue itself
(GH_HOST=github.com gh issue view TICKET_REF).
Contract: one branch ticket/NN-slug; never commit uv.lock or anything under
data/private/; run the full gate chain before pushing
(uv run ruff check . && uv run ruff format --check . && uv run mypy &&
uv run lint-imports && uv run pytest), plus the slow eval gate once before
push when the issue requires it; push, open the PR with gh (Conventional
Commits title, body must contain "Closes #TICKET_REF"), then merge
autonomously: gh pr merge --auto --squash, using gh pr update-branch if
protection requires the branch up to date. Keep bash output small (tail, -q)
and follow the token-discipline rules in AGENTS.md.
Do not ask questions; decide and proceed. If you genuinely cannot complete
the ticket, comment on the issue with the blocker and stop without opening
or merging anything.
EOF
sed -i '' "s/TICKET_REF/$issue/g" "$PROMPT_FILE"

OPENCODE_CONFIG="$CONFIG" opencode run --dir "$REPO" \
  --title "conveyor ticket $issue" "$(cat "$PROMPT_FILE")" >> "$LOG" 2>&1
status=$?
rm -f "$PROMPT_FILE"

if [ "$status" -ne 0 ]; then
  log "ticket cycle for issue #$issue failed (exit $status)"
  touch "$fail_file"
else
  log "ticket cycle for issue #$issue finished"
fi
