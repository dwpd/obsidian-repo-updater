#!/usr/bin/env bash
# Install and schedule the Obsidian .deb mirror.
#
#   ./install.sh                         # sync now + daily cron job at 04:17
#   ./install.sh --mode systemd          # use a systemd user timer instead
#   ./install.sh --mode none             # sync now, do not schedule
#   ./install.sh --dest DIR --keep 2 --time 05:30
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT="$SCRIPT_DIR/mirror.py"
PYTHON="$(command -v python3)"
DEST="${OBSIDIAN_REPO_DIR:-$HOME/domains/obsidian-repo}"
KEEP=1
MODE=cron
TIME=04:17

usage() {
  sed -n '2,9p' "$0" | sed 's/^# \{0,1\}//'
  exit "${1:-0}"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dest) DEST="${2:?--dest needs a value}"; shift 2 ;;
    --keep) KEEP="${2:?--keep needs a value}"; shift 2 ;;
    --mode) MODE="${2:?--mode needs a value}"; shift 2 ;;
    --time) TIME="${2:?--time needs a value}"; shift 2 ;;
    -h|--help) usage 0 ;;
    *) echo "unknown argument: $1" >&2; usage 1 ;;
  esac
done

case "$MODE" in cron|systemd|none) ;; *) echo "--mode must be cron, systemd or none" >&2; exit 1 ;; esac
[[ "$KEEP" =~ ^[1-9][0-9]*$ ]] || { echo "--keep must be a positive integer" >&2; exit 1; }
[[ "$TIME" =~ ^([01][0-9]|2[0-3]):[0-5][0-9]$ ]] || { echo "--time must be HH:MM (24-hour)" >&2; exit 1; }

HOUR="${TIME%%:*}"
MINUTE="${TIME##*:}"
MINUTE=$((10#$MINUTE))
HOUR=$((10#$HOUR))
DEST="${DEST/#\~/$HOME}"

echo "==> Syncing $DEST (keep $KEEP version(s))"
"$PYTHON" "$SCRIPT" --dest "$DEST" --keep "$KEEP"

if [[ "$MODE" == none ]]; then
  echo "==> Skipping scheduler (--mode none)"
  exit 0
fi

if [[ "$MODE" == cron ]]; then
  LOG_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/obsidian-deb-mirror"
  mkdir -p "$LOG_DIR"
  CRON_LINE="$MINUTE $HOUR * * * $PYTHON \"$SCRIPT\" --dest \"$DEST\" --keep $KEEP >> \"$LOG_DIR/cron.log\" 2>&1 # managed: obsidian-deb-mirror"
  TMP="$(mktemp)"
  trap 'rm -f "$TMP"' EXIT
  crontab -l 2>/dev/null | grep -vF '# managed: obsidian-deb-mirror' > "$TMP" || true
  printf '%s\n' "$CRON_LINE" >> "$TMP"
  crontab "$TMP"
  echo "==> Installed crontab entry: daily at $TIME"
  echo "    Logs: $LOG_DIR/cron.log"
  echo "    Verify: crontab -l | grep obsidian-deb-mirror"
else
  UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
  mkdir -p "$UNIT_DIR"
  cat > "$UNIT_DIR/obsidian-deb-mirror.service" <<EOF
[Unit]
Description=Mirror Obsidian .deb releases into a flat apt repository
Documentation=file://$SCRIPT_DIR/README.md
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=$PYTHON "$SCRIPT" --dest "$DEST" --keep $KEEP
Nice=10
IOSchedulingClass=idle
EOF
  cat > "$UNIT_DIR/obsidian-deb-mirror.timer" <<EOF
[Unit]
Description=Daily refresh of the Obsidian .deb mirror

[Timer]
OnCalendar=*-*-* $HOUR:$MINUTE:00
RandomizedDelaySec=30m
Persistent=true
Unit=obsidian-deb-mirror.service

[Install]
WantedBy=timers.target
EOF
  systemctl --user daemon-reload
  systemctl --user enable --now obsidian-deb-mirror.timer
  echo "==> Enabled systemd user timer: daily at $TIME (+ up to 30m jitter)"
  echo "    Logs: journalctl --user -u obsidian-deb-mirror.service"
  if [[ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null || true)" != yes ]]; then
    echo "    NOTE: user timers stop when you log out. To run while logged out:"
    echo "          sudo loginctl enable-linger $USER"
  fi
fi

cat <<EOF

Done. Repository files are in:
  $DEST

If the directory is a Git repository, the sync also committed and pushed any
changed index files (large .deb archives stay local and are served through the
generated Cloudflare _redirects).

Use it locally with:
  echo "deb [trusted=yes] file://$DEST ./" | sudo tee /etc/apt/sources.list.d/obsidian.list

Or, once deployed to Cloudflare Workers/Pages:
  echo "deb [trusted=yes] https://obsidian-repo.peterborough.dev/ ./" | sudo tee /etc/apt/sources.list.d/obsidian.list
EOF
