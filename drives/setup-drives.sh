#!/bin/bash
# Sets up drive health checks on this machine:  sudo bash setup-drives.sh
# Take them off again:                          sudo bash setup-drives.sh --remove
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "Run this with sudo."; exit 1; }
here=$(cd "$(dirname "$0")" && pwd)
prog=/usr/local/sbin/drive-health; rule=/etc/sudoers.d/drive-health
if [ "${1:-}" = --remove ]; then rm -f "$rule" "$prog" /run/drive-health.json; echo "Removed. smartmontools is still installed."; exit 0; fi
who=${SUDO_USER:-}
[ -n "$who" ] && [ "$who" != root ] && [[ $who =~ ^[a-z_][a-z0-9_-]*$ ]] || { echo "Run this with sudo from your own account."; exit 1; }

if ! PATH=$PATH:/usr/sbin:/sbin command -v smartctl >/dev/null; then
  echo "Installing smartmontools..."
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq || true
  apt-get install -y -qq --no-install-recommends smartmontools >/dev/null
fi
install -o root -g root -m 755 "$here/drive-health" "$prog"

tmp=$(mktemp); trap 'rm -f "$tmp"' EXIT
{ echo "# Lets the fleet's watchers read drive health, and nothing else."
  echo "$who ALL=(root) NOPASSWD: $prog"; } > "$tmp"
visudo -cf "$tmp" >/dev/null || { echo "The permission rule didn't pass sudo's own check, so nothing was changed."; exit 1; }
install -o root -g root -m 440 "$tmp" "$rule"
rm -f /run/drive-health.json

echo "Drives on $(hostname):"
runuser -u "$who" -- sudo -n "$prog" | sed 's/^/  /'
