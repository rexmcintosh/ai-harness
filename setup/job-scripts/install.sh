#!/bin/sh
# Install the small cron job scripts that live in this folder into ~/.local/bin.
#   setup/job-scripts/install.sh    install or update (safe to run again)
# It only copies files. The cron lines that call them are already in the crontab
# and are not changed here (see docs/contracts/ads-pull.md and delegate-hook-off.md).
# The copy it replaces is saved to ~/.local/state/job-scripts/ first.
set -eu

here=$(cd "$(dirname "$0")" && pwd)
bin="$HOME/.local/bin"
state="$HOME/.local/state/job-scripts"
stamp=$(date -u +%Y%m%dT%H%M%SZ)

umask 077
mkdir -p "$bin" "$state"

for name in ads-pull-daily delegate-hook-off; do
    target="$bin/$name"
    if [ -f "$target" ] && ! cmp -s "$here/$name" "$target"; then
        cp -p "$target" "$state/$name.$stamp"
    fi
    install -m 755 "$here/$name" "$target"
    cmp -s "$here/$name" "$target" || { echo "job-scripts: $name copy differs" >&2; exit 1; }
    echo "job-scripts: installed $target"
done
