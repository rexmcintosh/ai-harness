#!/usr/bin/env bash
# Source: ~/projects/ai-harness/setup/btmm-catalogue/run.sh (install.sh copies it to
# ~/.local/bin/btmm-catalogue-run). Edit it there.
#
# Run the Books That Made Me monthly catalogue from the job's own clone, so open
# branch work in ~/projects/my-9-books can never block it (it did on 2026-11-05).
# The catalogue script only uploads from a clean `main` whose HEAD matches a freshly
# fetched origin/main; this clone is reset to exactly that before each run.
#
#   btmm-catalogue-run --upload    the monthly production run (systemd timer)
#   btmm-catalogue-run --check     prepare the clone and run the script's checkout
#                                  guard only; no build, no upload
#
# It writes ~/.local/state/btmm-catalogue/last-run.json at the start and the end;
# the watchdog reads it (watchdog/triage.py check_btmm_catalogue).
set -uo pipefail

STATE="$HOME/.local/state/btmm-catalogue"
CLONE="$STATE/repo"
URL="https://github.com/rexmcintosh/books-that-made-me.git"
LOG="$STATE/last-run.log"
started=$(date +%s)
mode=${1:---upload}

umask 077
mkdir -p "$STATE"

write_state() {  # status finished detail
    python3 -I - "$STATE/last-run.json" "$1" "$started" "$2" "$3" <<'PY'
import json, os, sys
path, status, started, finished, detail = sys.argv[1:6]
data = {"status": status, "started": float(started),
        "finished": float(finished) if finished else None, "detail": detail}
tmp = path + ".part"
with open(tmp, "w") as f:
    json.dump(data, f)
os.replace(tmp, path)
PY
}

fail() {
    detail=$(grep -v '^[[:space:]]*$' "$LOG" | tail -1 | cut -c1-300)
    if [ "$mode" = --upload ]; then write_state failed "$(date +%s)" "$1${detail:+: $detail}"; fi
    finished=1
    echo "btmm-catalogue-run: $1 (log: $LOG)" >&2
    exit 1
}

step() {  # name command...
    local name=$1; shift
    echo "== $name" >> "$LOG"
    "$@" >> "$LOG" 2>&1 || fail "$name failed"
}

case "$mode" in --upload|--check) ;; *) echo "usage: $0 [--upload|--check]" >&2; exit 2 ;; esac

# One run at a time: a manual --check must never reset the clone under an upload.
exec 9> "$STATE/run.lock"
wait_s=0; [ "$mode" = --upload ] && wait_s=1800
if ! flock -w "$wait_s" 9; then
    echo "btmm-catalogue-run: another run holds $STATE/run.lock" >&2
    if [ "$mode" = --upload ] && ! grep -q '"status": "running"' "$STATE/last-run.json" 2>/dev/null; then
        write_state failed "$(date +%s)" "could not get the run lock in 30 min"
    fi
    exit 75
fi
: > "$LOG"

finished=0
on_exit() {  # a run killed or crashed after it started is recorded as failed at once
    rc=$?
    if [ "$mode" = --upload ] && [ "$finished" = 0 ]; then
        write_state failed "$(date +%s)" "interrupted (exit $rc)"
    fi
}
trap on_exit EXIT
trap 'exit 143' TERM INT HUP
if [ "$mode" = --upload ] && ! write_state running "" ""; then
    finished=1
    echo "btmm-catalogue-run: cannot write $STATE/last-run.json; not starting" >&2
    exit 1
fi

command -v pnpm > /dev/null || fail "pnpm is not on PATH (after a Node upgrade, update PATH in btmm-catalogue.service)"

if [ ! -d "$CLONE/.git" ]; then
    rm -rf -- "$STATE/repo"   # a clone killed half-way leaves a folder without .git
    step "clone" git clone --quiet --branch main "$URL" "$CLONE"
fi
cd "$CLONE" || fail "cannot enter $CLONE"
step "fetch" git fetch --quiet origin main
step "switch to main" git switch --quiet --force-create main origin/main
step "reset" git reset --quiet --hard origin/main
step "clean" git clean -fdq
step "install packages" pnpm install --frozen-lockfile --reporter=silent

if [ "$mode" = --check ]; then
    step "checkout guard" python3 -I -c 'import importlib.util as u, pathlib as p
s = u.spec_from_file_location("m", "scripts/monthly-catalogue.py"); m = u.module_from_spec(s); s.loader.exec_module(m)
m.guard_checkout(p.Path.cwd()); print("guard ok")'
    echo "btmm-catalogue-run: clone ready at $(git rev-parse --short HEAD); guard ok"
    exit 0
fi

step "catalogue" python3 scripts/monthly-catalogue.py --upload
write_state ok "$(date +%s)" "$(grep -v '^[[:space:]]*$' "$LOG" | tail -1 | cut -c1-300)" && finished=1
