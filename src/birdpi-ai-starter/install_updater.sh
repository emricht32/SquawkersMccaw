#!/usr/bin/env bash
# Install birdpi-update and its boot units on the Pi 5. Safe to re-run; keeps an existing config.
#
#   sudo ./install_updater.sh
#   sudo ./install_updater.sh --branch deploy/polly --user pi --github-token-file ~/gh_token
set -euo pipefail
cd "$(dirname "$0")"
REPO_DIR="$(cd ../.. && pwd)"

BRANCH="deploy/polly"
APP_USER="${SUDO_USER:-}"
REMOTE_URL="https://github.com/emricht32/SquawkersMccaw.git"
TOKEN_FILE=""
PREFIX=""

usage() {
    sed -n '2,5p' "$0"
    cat <<EOF
Options:
  --branch NAME              Branch the Pi installs at boot (default $BRANCH)
  --user NAME                App user that owns the checkout + venv (default: the sudo user)
  --remote-url URL           Repo to pull from (default $REMOTE_URL)
  --github-token-file PATH   Fine-grained token (this repo, "Commit statuses: write") for ✅/❌ on commits
  --prefix DIR               Test only: install under DIR, skip systemctl
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --branch) BRANCH="$2"; shift 2 ;;
        --user) APP_USER="$2"; shift 2 ;;
        --remote-url) REMOTE_URL="$2"; shift 2 ;;
        --github-token-file) TOKEN_FILE="$2"; shift 2 ;;
        --prefix) PREFIX="$2"; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown option: $1" >&2; usage; exit 2 ;;
    esac
done

if [[ -z "$PREFIX" && "$(id -u)" -ne 0 ]]; then
    echo "ERROR: run with sudo" >&2
    exit 1
fi
if [[ -z "$APP_USER" || "$APP_USER" == "root" ]]; then
    echo "ERROR: pass --user NAME (the non-root user that owns $REPO_DIR)" >&2
    exit 2
fi

SBIN="$PREFIX/usr/local/sbin"
ETC="$PREFIX/etc/birdpi"
UNITS="$PREFIX/etc/systemd/system"
STATE="$PREFIX/var/lib/birdpi-update"
JOURNALD="$PREFIX/etc/systemd/journald.conf.d"

echo "== updater -> $SBIN/birdpi-update"
install -d -m 0755 "$SBIN" "$UNITS" "$STATE" "$JOURNALD"
install -d -m 0700 "$ETC"
install -m 0755 birdpi_update.py "$SBIN/birdpi-update"
install -m 0644 systemd/birdpi-update.service systemd/birdpi-update-verify.service "$UNITS/"

if [[ -f "$ETC/update.conf" ]]; then
    echo "== keeping existing $ETC/update.conf"
else
    echo "== writing $ETC/update.conf"
    REPO_DIR="$REPO_DIR" REMOTE_URL="$REMOTE_URL" BRANCH="$BRANCH" APP_USER="$APP_USER" \
    python3 - "$ETC/update.conf" <<'EOF'
import json, os, sys
cfg = {'repo_dir': os.environ['REPO_DIR'], 'remote_url': os.environ['REMOTE_URL'],
       'branch': os.environ['BRANCH'], 'run_as': os.environ['APP_USER']}
with open(sys.argv[1], 'w') as f:
    f.write(json.dumps(cfg, indent=2) + '\n')
EOF
    chmod 0600 "$ETC/update.conf"
fi

if [[ -n "$TOKEN_FILE" ]]; then
    echo "== GitHub token -> $ETC/github_token"
    install -m 0600 "$TOKEN_FILE" "$ETC/github_token"
fi

# Re-assert ownership/modes on every run, in case an earlier edit loosened them.
chmod 0700 "$ETC"
chmod 0600 "$ETC/update.conf"
[[ -f "$ETC/github_token" ]] && chmod 0600 "$ETC/github_token"
if [[ -z "$PREFIX" ]]; then
    chown -R root:root "$ETC"
fi

echo "== persistent journal (logs survive reboots, capped for the SD card)"
cat > "$JOURNALD/birdpi.conf" <<'EOF'
[Journal]
Storage=persistent
SystemMaxUse=100M
EOF

if [[ -n "$PREFIX" ]]; then
    echo "Installed under $PREFIX (systemctl skipped)"
    exit 0
fi

systemctl daemon-reload
systemctl enable birdpi-update.service birdpi-update-verify.service
systemctl restart systemd-journald

echo "== dry run (changes nothing)"
/usr/local/sbin/birdpi-update check || true

cat <<EOF

Done. Deploy from anywhere:  git push origin HEAD:$BRANCH   then reboot Polly.
  Status:   sudo birdpi-update status
  Logs:     journalctl -u birdpi-update -u birdpi-update-verify -b
EOF
