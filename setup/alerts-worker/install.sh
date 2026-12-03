#!/bin/sh
# Install the VM side of bebop-alerts (backs up the crontab first):
#   bebop-alerts-pull       every minute: fetch queued alerts from the Worker, post them
#                           to T3 (tailnet only), confirm the ones T3 took
#   bebop-alerts-supabase   every 5 minutes: Supabase health and row growth -> /ingest
#   setup/alerts-worker/install.sh          install or update
#   setup/alerts-worker/install.sh --undo   remove both cron lines and scripts
# Deploying the Worker itself: see README.md.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
state="$HOME/.local/state/bebop-alerts"
sb_bin="$HOME/.local/bin/bebop-alerts-supabase"
pull_bin="$HOME/.local/bin/bebop-alerts-pull"
sb_line="*/5 * * * *  /usr/bin/python3 -I $sb_bin >> $state/supabase.log 2>&1"
pull_line="* * * * *  /usr/bin/flock -n $state/pull.lock /usr/bin/python3 -I $pull_bin >> $state/pull.log 2>&1"

without_ours() { crontab -l 2>/dev/null | grep -vF "$sb_bin" | grep -vF "$pull_bin" || true; }

if [ "${1:-}" = "--undo" ]; then
  without_ours | crontab -
  rm -f "$sb_bin" "$pull_bin"
  echo "bebop-alerts VM jobs removed (the Worker is still deployed)"
  exit 0
fi

for f in ingest-secret t3-url; do
  [ -s "$HOME/.config/bebop-alerts/$f" ] || { echo "no ~/.config/bebop-alerts/$f; see README.md" >&2; exit 1; }
done
mkdir -p "$HOME/.local/bin"
mkdir -p -m 700 "$state"
install -m 755 "$here/supabase_check.py" "$sb_bin"
install -m 755 "$here/pull.py" "$pull_bin"
crontab -l > "$state/crontab.bak-$(date +%Y%m%d-%H%M%S)" 2>/dev/null || true
{ without_ours; echo "$sb_line"; echo "$pull_line"; } | crontab -
"$sb_bin"
/usr/bin/flock -n "$state/pull.lock" "$pull_bin" || echo "first pull did not finish; cron tries every minute" >&2
echo "installed: pull every minute, Supabase check every 5 min; logs in $state/"
