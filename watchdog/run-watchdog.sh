#!/usr/bin/env bash
# Report-only watchdog. Provider acceptance starts suppression; detection alone does not.
set -uo pipefail

export PATH="$HOME/.local/bin:$PATH"
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BASE="$(cd "$DIR/.." && pwd)"
PROMPT_FILE="$DIR/prompts/investigate.md"
LOG_DIR="${WATCHDOG_LOG_DIR:-$DIR/logs}"
LOG="$LOG_DIR/runs.log"
CHAT_ID="7735693897"
MODEL="haiku"
CLAUDE_BIN="${WATCHDOG_CLAUDE_BIN:-$(command -v claude || echo /usr/bin/claude)}"
# A hung investigator would hold run.lock and silence every later run.
CLAUDE_TIMEOUT="${WATCHDOG_CLAUDE_TIMEOUT:-600}"
TG_SEND="${WATCHDOG_TG_SEND:-$BASE/bin/tg-send}"
ENV_FILE="${WATCHDOG_ENV_FILE:-/home/dev/projects/splash_poller/.env}"
# The investigator's Claude sign-in: the long-lived token from `claude setup-token` (Rex,
# 2026-12-15). Cron has no login session, and the interactive login expires. Read by name,
# handed only to the claude call in investigate(); never echoed.
CLAUDE_TOKEN_FILE="${WATCHDOG_CLAUDE_ENV_FILE:-$HOME/.env}"
DRY_RUN=0
[ "${1:-}" = "--dry-run" ] && DRY_RUN=1

mkdir -p "$LOG_DIR"
# One existing watchdog pass owns detection, attempt and receipt persistence together.
exec 9>"$LOG_DIR/run.lock"
flock -n 9 || exit 0
PRECHECK_ARGS=()
[ "$DRY_RUN" = 1 ] && PRECHECK_ARGS=(--dry-run)
TS="$(date -Iseconds)"
NOW_HUMAN="$(TZ=Europe/Lisbon date '+%A %Y-%m-%d %H:%M %Z')"

if [ -n "${WATCHDOG_PRECHECK_CMD:-}" ]; then
  OUT="$($WATCHDOG_PRECHECK_CMD "${PRECHECK_ARGS[@]}" 2>>"$LOG.err")"
else
  OUT="$( set -a; [ -f "$ENV_FILE" ] && . "$ENV_FILE"; set +a
          WATCHDOG_BASE="$BASE" PYTHONPATH="$BASE" python3 -m watchdog.run "${PRECHECK_ARGS[@]}" 2>>"$LOG.err" )"
fi
JSON_LINE="$(printf '%s\n' "$OUT" | grep '^WATCHDOG_JSON:' | head -1 | sed 's/^WATCHDOG_JSON://')"
ATTEMPT_ID="$(printf '%s' "$JSON_LINE" | python3 -c "import json,sys; print(json.load(sys.stdin).get('attempt_id') or '')" 2>/dev/null)"
METRICS_LINE="$(printf '%s\n' "$OUT" | grep '^WATCHDOG_METRICS:' | head -1 | sed 's/^WATCHDOG_METRICS://')"
REPORT="$(printf '%s\n' "$OUT" | grep -vE '^WATCHDOG_(JSON|METRICS):')"
[ -n "$METRICS_LINE" ] && echo "[$TS] metrics:$METRICS_LINE" >> "$LOG"

if [ -z "$JSON_LINE" ]; then
  REPORT="[CRIT] watchdog: pre-check failed to run (no result emitted). See $LOG.err."
  ESCALATE=1
else
  ESCALATE="$(printf '%s' "$JSON_LINE" | python3 -c "import json,sys
try: print('1' if json.load(sys.stdin).get('escalate') else '0')
except Exception: print('bad')" 2>/dev/null)"
  if [ "$ESCALATE" != 0 ] && [ "$ESCALATE" != 1 ]; then
    # A result nobody can read is a blind watchdog, not a healthy one.
    REPORT="[CRIT] watchdog: pre-check result unreadable (bad WATCHDOG_JSON). See $LOG.err.
$REPORT"
    JSON_LINE=""
    ESCALATE=1
  fi
fi

if [ "$ESCALATE" != 1 ]; then
  echo "[$TS] rc=0 escalate=0 :: $(printf '%s' "$REPORT" | head -1)" >> "$LOG"
  echo "ok (no escalation): $(printf '%s' "$REPORT" | head -1)"
  exit 0
fi

ALL_FILES="$(find "$BASE/bebop/logs" "$BASE/watchdog/logs" \
                  /home/dev/projects/splash_poller/logs -maxdepth 1 -type f \
                  -printf '%T@ %TY-%Tm-%Td %TH:%TM  %9s  %p\n' 2>/dev/null | sort -rn)"
FILES="$(printf '%s\n' "$ALL_FILES" | head -40 | cut -d' ' -f2-)"
N_FILES="$(printf '%s\n' "$ALL_FILES" | grep -c .)"
[ "$N_FILES" -gt 40 ] && FILES="$FILES
(+ $((N_FILES - 40)) older files omitted)"
PROMPT="$(cat "$PROMPT_FILE")"
PROMPT="${PROMPT//\{\{NOW\}\}/$NOW_HUMAN}"
PROMPT="${PROMPT//\{\{REPORT\}\}/$REPORT}"
PROMPT="${PROMPT//\{\{FILES\}\}/$FILES}"
PROMPT="${PROMPT//\{\{BASE\}\}/$BASE}"
PROMPT="${PROMPT//\{\{CHAT_ID\}\}/$CHAT_ID}"

if [ "$DRY_RUN" = 1 ]; then
  echo "[$TS] DRY-RUN escalate=1" >> "$LOG"
  echo "WOULD ESCALATE — investigator briefing:"
  printf '%s\n' "$PROMPT"
  exit 0
fi

record_delivery() {
  local status="$1" receipt="${2:-}"
  [ -n "$ATTEMPT_ID" ] || return 0
  WATCHDOG_STATE="${WATCHDOG_STATE:-$BASE/watchdog/state.json}" \
  WATCHDOG_PENDING="${WATCHDOG_PENDING:-$BASE/watchdog/delivery-pending.json}" \
  WATCHDOG_DELIVERY_LAST="${WATCHDOG_DELIVERY_LAST:-$BASE/watchdog/delivery-last.json}" \
  WATCHDOG_METRICS="${WATCHDOG_METRICS:-$BASE/watchdog/metrics-history.json}" \
  PYTHONPATH="$BASE" python3 -m watchdog.run --record-delivery "$status" "$ATTEMPT_ID" ${receipt:+"$receipt"}
}

# timeout(1) is coreutils; KILL 30 s after TERM so a TERM-ignoring child cannot
# hold run.lock. The probe runs the exact options used below, so a timeout
# that is missing, or present but without --kill-after, counts the same: no
# bounded runner, the investigator never runs, and every alert takes the
# direct path below instead.
TIMEOUT_CMD=()
KILL_AFTER="${WATCHDOG_CLAUDE_KILL_AFTER:-30}"
if command -v timeout >/dev/null 2>&1 && \
   timeout --kill-after="$KILL_AFTER" "$CLAUDE_TIMEOUT" true >/dev/null 2>&1; then
  TIMEOUT_CMD=(timeout --kill-after="$KILL_AFTER" "$CLAUDE_TIMEOUT")
fi

# tg-send bounds itself to a 30 s request budget; this outer cap is a second
# guard, so a hung sender cannot hold run.lock either. A capped send may
# already have been accepted, so it counts as uncertain (never replayed),
# like tg-send's own rc 3.
SEND_TIMEOUT="${WATCHDOG_SEND_TIMEOUT:-60}"
send_alert() {
  if [ ${#TIMEOUT_CMD[@]} -gt 0 ]; then
    TG_SEND_RECEIPT_OUTPUT=1 timeout --kill-after=5 "$SEND_TIMEOUT" \
      "$TG_SEND" "$CHAT_ID" - 9>&-
  else
    TG_SEND_RECEIPT_OUTPUT=1 "$TG_SEND" "$CHAT_ID" - 9>&-
  fi
}
send_status() {
  case "$1" in 3|124|137) echo uncertain ;; *) echo failed ;; esac
}

# Called only when TIMEOUT_CMD is set. The model process gets neither lock
# descriptor (8: narrative.lock, 9: run.lock), so nothing it leaves behind
# after a timeout kill can keep holding either lock.
investigate() {
  # The token goes on the claude command alone (an empty value means none: claude then uses
  # the stored login), never exported to the rest of the run.
  local token="${CLAUDE_CODE_OAUTH_TOKEN:-}"
  if [ -z "$token" ]; then
    # The last line wins; leading spaces and `export ` allowed; drop CR, a " # comment",
    # spaces and quotes. The same rule as alertwatch.dispatch.claude_token.
    token="$(sed -n 's/^[[:space:]]*\(export[[:space:]]\+\)\?CLAUDE_CODE_OAUTH_TOKEN=//p' "$CLAUDE_TOKEN_FILE" 2>/dev/null \
      | tail -n 1 | tr -d '\r' \
      | sed -e 's/ #.*$//' -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e "s/^[\"']//" -e "s/[\"']\$//")"
  fi
  CLAUDE_CODE_OAUTH_TOKEN="$token" "${TIMEOUT_CMD[@]}" "$CLAUDE_BIN" -p "$PROMPT" --model "$MODEL" --allowedTools Read \
    --dangerously-skip-permissions --output-format json 2>>"$LOG.err" 8>&- 9>&- \
    | python3 -c "import json,sys
try: print(json.load(sys.stdin).get('result','').strip())
except Exception as e: print('PARSE_ERROR:'+str(e))" 2>/dev/null 8>&- 9>&-
}

# --- MeetTrack: the alert itself never waits on a model --------------------
# 3-5 Oct 2026 (the Plovdiv rehearsal): every investigator run hit the weekly
# usage limit, so nothing reached Telegram all weekend. When a meets.* check
# fired, or the pre-check failed or emitted JSON that cannot be read (then the
# meet checks may be blind too: fail towards the direct path), the plain
# report goes straight to Telegram and that receipt is the delivery
# record. The investigator's narrative follows as a best-effort second message:
# its failure is logged, never retried, and never un-sends the alert.
DIRECT=0
if [ -z "$JSON_LINE" ]; then
  DIRECT=1
else
  DIRECT="$(printf '%s' "$JSON_LINE" | python3 -c "import json,sys
try: print('1' if any(str(f.get('name','')).startswith('meets.') for f in json.load(sys.stdin).get('fired') or []) else '0')
except Exception: print('1')" 2>/dev/null)"
  [ "$DIRECT" = 0 ] || DIRECT=1     # empty (python itself failed) -> direct
fi
if [ "$DIRECT" = 0 ] && [ ${#TIMEOUT_CMD[@]} -eq 0 ]; then
  # No bounded runner: an uncapped investigator could hold run.lock forever.
  # Skip it and page the plain report directly instead.
  echo "[$TS] investigator=skipped no usable timeout(1); sending direct" >> "$LOG"
  DIRECT=1
fi

if [ "$DIRECT" = 1 ]; then
  # Bookkeeping must not cost the page: if the pending record cannot be
  # updated, send anyway, unrecorded. With no accepted record there is no
  # cooldown, so the next run pages again: loud, never silent.
  RECORDED=1
  if ! record_delivery attempting 2>>"$LOG.err"; then
    RECORDED=0
    echo "[$TS] direct=1 delivery record unavailable; sending unrecorded" >> "$LOG"
  fi
  if [ ${#TIMEOUT_CMD[@]} -gt 0 ]; then
    DIRECT_NOTE="(sent without the AI investigator; a diagnosis may follow)"
  else
    DIRECT_NOTE="(sent without the AI investigator)"
  fi
  DIRECT_TEXT="Watchdog alert ($NOW_HUMAN)
$REPORT

$DIRECT_NOTE"
  RECEIPT="$(printf '%s' "$DIRECT_TEXT" | send_alert 2>>"$LOG.err")"
  SEND_RC=$?
  if [ "$SEND_RC" -ne 0 ]; then
    DELIVERY_STATUS="$(send_status "$SEND_RC")"
    [ "$RECORDED" = 1 ] && { record_delivery "$DELIVERY_STATUS" 2>>"$LOG.err" || true; }
    echo "[$TS] rc=1 escalate=1 direct=1 result=\"direct send $DELIVERY_STATUS (tg-send rc=$SEND_RC)\"" >> "$LOG"
    echo "FAILED to deliver direct watchdog alert (tg-send rc=$SEND_RC)" >&2
    exit 1
  fi
  if [ "$RECORDED" = 1 ] && ! record_delivery accepted "$RECEIPT" 2>>"$LOG.err"; then
    echo "[$TS] rc=1 escalate=1 direct=1 result=\"direct alert sent; receipt not recorded\"" >> "$LOG"
    exit 1
  fi
  echo "[$TS] rc=0 escalate=1 direct=1 result=\"SENT direct $(printf '%s' "$REPORT" | head -1 | cut -c1-60)\"" >> "$LOG"

  if [ ${#TIMEOUT_CMD[@]} -eq 0 ]; then
    # No bounded runner: skip the narrative rather than run it uncapped.
    echo "[$TS] narrative=unavailable no usable timeout(1)" >> "$LOG"
    echo "escalated + provider accepted direct notification."
    exit 0
  fi
  # The alert is sent and its delivery recorded: run.lock has nothing left to
  # protect. Release it now, so the narrative (up to CLAUDE_TIMEOUT plus the
  # kill grace) never delays the next watchdog run. The narrative takes its
  # own lock instead; if an earlier narrative still runs, this one is skipped.
  exec 9>&-
  exec 8>"$LOG_DIR/narrative.lock"
  if ! flock -n 8; then
    echo "[$TS] narrative=skipped previous narrative still running" >> "$LOG"
    echo "escalated + provider accepted direct notification."
    exit 0
  fi
  RESULT="$(investigate)"
  IRC=$?
  if [ "$IRC" -eq 0 ] && [ -n "$RESULT" ] && ! printf '%s' "$RESULT" | grep -qE '^(FAILED|PARSE_ERROR)'; then
    if printf '%s' "$RESULT" | "$TG_SEND" "$CHAT_ID" - >/dev/null 2>>"$LOG.err" 8>&-; then
      echo "[$TS] narrative=sent" >> "$LOG"
    else
      echo "[$TS] narrative=send-failed" >> "$LOG"
    fi
  else
    echo "[$TS] narrative=unavailable rc=$IRC :: $(printf '%s' "$RESULT" | tr '\n' ' ' | cut -c1-80)" >> "$LOG"
  fi
  echo "escalated + provider accepted direct notification."
  exit 0
fi

RESULT="$(investigate)"
RC=$?
RESULT_1LINE="$(printf '%s' "$RESULT" | tr '\n' ' ')"

if [ "$RC" -eq 0 ] && [ -n "$RESULT" ] && ! printf '%s' "$RESULT" | grep -q '^FAILED'; then
  # Persist possible delivery before contacting Telegram. A killed sender is never replayed.
  record_delivery attempting 2>>"$LOG.err" || exit 1
  RECEIPT="$(printf '%s' "$RESULT" | send_alert 2>>"$LOG.err")"
  SEND_RC=$?
  if [ "$SEND_RC" -eq 0 ]; then
    if record_delivery accepted "$RECEIPT" 2>>"$LOG.err"; then
      echo "[$TS] rc=0 escalate=1 result=\"SENT ${RESULT_1LINE:0:70}\"" >> "$LOG"
      echo "escalated + provider accepted notification."
      exit 0
    fi
  else
    DELIVERY_STATUS="$(send_status "$SEND_RC")"
    record_delivery "$DELIVERY_STATUS" 2>>"$LOG.err" || true
  fi
  RC=1
fi

[ "$RC" -eq 0 ] && RC=1
echo "[$TS] rc=$RC escalate=1 result=\"${RESULT_1LINE:0:80}\"" >> "$LOG"
echo "FAILED to deliver watchdog alert (rc=$RC): $RESULT" >&2
exit 1
