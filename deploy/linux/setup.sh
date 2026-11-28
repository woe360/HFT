#!/usr/bin/env bash
# Flamingo server setup for Ubuntu 24.04. Run as root from the repo checkout:
#   sudo bash deploy/linux/setup.sh
# It creates a "flamingo" system user, a Python venv, /etc/flamingo for secrets, and the
# four systemd services. It opens no ports and does not touch the firewall: the dashboard
# listens on 127.0.0.1 unless you set [dashboard] host to the Tailscale IP in config/local.toml.
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
APP_USER="${FLAMINGO_USER:-flamingo}"

if [[ $EUID -ne 0 ]]; then echo "Run with sudo." >&2; exit 1; fi
if ! grep -q 'VERSION_ID="24.04"' /etc/os-release 2>/dev/null; then
  echo "Note: written for Ubuntu 24.04; continuing anyway."
fi

echo "==> Packages"
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip git ca-certificates >/dev/null

echo "==> User $APP_USER"
if ! id "$APP_USER" >/dev/null 2>&1; then
  useradd --system --home-dir "$APP_DIR" --no-create-home --shell /usr/sbin/nologin "$APP_USER"
fi

echo "==> Code and data under $APP_DIR"
mkdir -p "$APP_DIR/data"
chown -R "$APP_USER:$APP_USER" "$APP_DIR"
chmod 750 "$APP_DIR/data"

echo "==> Python environment"
sudo -u "$APP_USER" python3 -m venv "$APP_DIR/.venv"
sudo -u "$APP_USER" "$APP_DIR/.venv/bin/pip" install -q --upgrade pip
sudo -u "$APP_USER" "$APP_DIR/.venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"

echo "==> Secrets directory /etc/flamingo (root:$APP_USER, 750)"
install -d -m 750 -o root -g "$APP_USER" /etc/flamingo
if [[ ! -f /etc/flamingo/anthropic_key ]]; then
  echo "    (optional) put your Anthropic key in /etc/flamingo/anthropic_key, owned by $APP_USER, mode 600"
fi

echo "==> Tests"
sudo -u "$APP_USER" bash -c "cd '$APP_DIR' && .venv/bin/python -m pytest -q" || {
  echo "Tests failed; not installing services." >&2; exit 1; }

echo "==> Services"
cd "$APP_DIR"
FLAMINGO_USER="$APP_USER" "$APP_DIR/.venv/bin/python" -m hlcarry services install

echo
echo "Done. Next:"
echo "  1. tailscale ip -4      # this server's Tailscale address"
echo "  2. put [dashboard] host = \"<that IP>\" and"
echo "     [auth] trusted_networks = [\"127.0.0.1/32\", \"::1/128\", \"100.64.0.0/10\"]"
echo "     in $APP_DIR/config/local.toml, then: sudo systemctl restart flamingo-dashboard"
echo "  3. open http://<that IP>:8787 from a device on your tailnet"
