#!/bin/bash
# Install the nightly benchmark and model-band refresh (scripts/band_refresh.py) on THIS machine as a LaunchAgent, 03:17
# every night at background priority. Run it from the checkout the provider runs from (docs/runbooks/BAND-REFRESH.md).
#
#   scripts/install_band_refresh.sh [--dry-run] [--uninstall]
#
#   --dry-run     print what would be written and run; change nothing
#   --uninstall   unload the job and remove its plist; the tables and their previous set stay as they are
#
# Writes ~/Library/LaunchAgents/com.cortados.band-refresh.plist (no secret in it). Log: ~/.cortados/band-refresh.out.
# Test seams: CORTADOS_LAUNCHCTL (the launchctl binary), HOME.
set -euo pipefail

LABEL="com.cortados.band-refresh"
REPO="$(cd "$(dirname "$0")/.." && pwd)"
LAUNCHCTL="${CORTADOS_LAUNCHCTL:-/bin/launchctl}"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
DOMAIN="gui/$(id -u)"
die() { echo "install_band_refresh: $*" >&2; exit 2; }

DRY=0; REMOVE=0
for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY=1 ;;
    --uninstall) REMOVE=1 ;;
    *) die "usage: $0 [--dry-run] [--uninstall]" ;;
  esac
done

if [ "$REMOVE" = 1 ]; then
  if [ "$DRY" = 1 ]; then echo "# would run: $LAUNCHCTL bootout $DOMAIN/$LABEL; rm -f $PLIST"; exit 0; fi
  "$LAUNCHCTL" bootout "$DOMAIN/$LABEL" >/dev/null 2>&1 || true
  rm -f "$PLIST"
  echo "install_band_refresh: removed $LABEL"
  exit 0
fi

# plistlib, so a path holding &, < or any other XML special is written as it is
PLIST_XML="$(LABEL="$LABEL" REPO="$REPO" LOG="$HOME/.cortados/band-refresh.out" /usr/bin/python3 -I -c '
import os, plistlib
e = os.environ
print(plistlib.dumps({
    "Label": e["LABEL"], "ProgramArguments": ["/usr/bin/python3", "-B", e["REPO"] + "/scripts/band_refresh.py", "run"],
    "WorkingDirectory": e["REPO"], "EnvironmentVariables": {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"},
    "StartCalendarInterval": {"Hour": 3, "Minute": 17}, "RunAtLoad": False,
    "ProcessType": "Background", "LowPriorityIO": True, "Nice": 15,
    "StandardOutPath": e["LOG"], "StandardErrorPath": e["LOG"]}, sort_keys=False).decode(), end="")')"

if [ "$DRY" = 1 ]; then
  echo "# $PLIST"; echo "$PLIST_XML"
  echo "# then: $LAUNCHCTL bootout $DOMAIN/$LABEL; $LAUNCHCTL bootstrap $DOMAIN $PLIST"
  exit 0
fi
[ -d "$REPO/.git" ] || die "$REPO is a temporary worktree, not a checkout: install from the checkout the provider runs from"
mkdir -p "$HOME/Library/LaunchAgents" "$HOME/.cortados"
printf '%s\n' "$PLIST_XML" > "$PLIST.tmp" && mv "$PLIST.tmp" "$PLIST"
chmod 644 "$PLIST"
"$LAUNCHCTL" bootout "$DOMAIN/$LABEL" >/dev/null 2>&1 || true
"$LAUNCHCTL" bootstrap "$DOMAIN" "$PLIST"
echo "install_band_refresh: loaded $LABEL (nightly at 03:17; log: ~/.cortados/band-refresh.out)"
