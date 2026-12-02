#!/bin/sh
# Install the Books That Made Me monthly catalogue job: the wrapper and its systemd
# user units. Safe to run again.
#   setup/btmm-catalogue/install.sh
# The units it replaces are saved to ~/.local/state/btmm-catalogue/ first.
set -eu

here=$(cd "$(dirname "$0")" && pwd)
state="$HOME/.local/state/btmm-catalogue"
units="$HOME/.config/systemd/user"
stamp=$(date -u +%Y%m%dT%H%M%SZ)

umask 077
mkdir -p "$state" "$units" "$HOME/.local/bin"

install -m 755 "$here/run.sh" "$HOME/.local/bin/btmm-catalogue-run"
if [ ! -f "$state/last-run.json" ]; then
    printf '{"status": "installed", "started": %s, "finished": null, "detail": "installed"}\n' "$(date +%s)" \
        > "$state/last-run.json"
fi
for unit in btmm-catalogue.service btmm-catalogue.timer; do
    if [ -f "$units/$unit" ] && ! cmp -s "$here/$unit" "$units/$unit"; then
        cp -p "$units/$unit" "$state/$unit.$stamp"
    fi
    install -m 644 "$here/$unit" "$units/$unit"
done

systemctl --user daemon-reload
systemctl --user enable --now btmm-catalogue.timer >/dev/null
systemctl --user is-enabled btmm-catalogue.timer | grep -qx enabled \
    || { echo "btmm-catalogue: timer not enabled" >&2; exit 1; }
cmp -s "$here/run.sh" "$HOME/.local/bin/btmm-catalogue-run" \
    || { echo "btmm-catalogue: wrapper copy differs" >&2; exit 1; }
echo "btmm-catalogue installed; next run:"
systemctl --user list-timers btmm-catalogue.timer --no-pager | sed -n 2p
echo "check the clone without building: ~/.local/bin/btmm-catalogue-run --check"
