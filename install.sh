#!/usr/bin/env bash
# Installs Sandia and Kea DHCPv4 on Debian 13 and runs Sandia as a systemd
# service. Run as root from a checkout, e.g. /opt/sandia. Safe to re-run.
set -euo pipefail

[ "$(id -u)" -eq 0 ] || { echo "Run as root." >&2; exit 1; }
. /etc/os-release
[ "${ID:-}" = debian ] && [ "${VERSION_ID:-}" = 13 ] || echo "Warning: only Debian 13 is tested (this is ${PRETTY_NAME:-unknown})." >&2

dir=$(cd "$(dirname "$0")" && pwd)
step() { printf '\n==> %s\n' "$*"; }

step "Installing packages (curl, kea-dhcp4-server)"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq curl ca-certificates kea-dhcp4-server

step "Installing uv"
if ! command -v uv >/dev/null; then
    curl -LsSf https://astral.sh/uv/install.sh | UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh
fi

step "Installing Sandia from $dir"
(cd "$dir" && uv sync --frozen --no-dev)

# Sandia refuses to write a config directory that is owned by anyone but
# root; Debian's kea package makes /etc/kea owned by _kea. Kea keeps read
# access through the group.
step "Fixing /etc/kea ownership (root:_kea, 750)"
chown root:_kea /etc/kea
chmod 750 /etc/kea

step "Installing and starting the sandia systemd service"
"$dir/.venv/bin/sandia" --install-service
systemctl restart sandia

for _ in $(seq 20); do
    curl -ksf -o /dev/null https://127.0.0.1:7001/login && break
    sleep 1
done
curl -ksf -o /dev/null https://127.0.0.1:7001/login || { journalctl -u sandia -n 20 --no-pager >&2; echo "Sandia did not start." >&2; exit 1; }

ip=$(hostname -I | awk '{print $1}')
cat <<MSG

Sandia is running: https://${ip:-localhost}:7001   (self-signed certificate)
Log in as admin with: $(cat /var/lib/sandia/initial-admin-password 2>/dev/null || echo "(admin password already changed)")
Change it after logging in, then delete /var/lib/sandia/initial-admin-password.

Kea listens on no interface and serves a sample 192.0.2.0/24 subnet until you
configure it. In Sandia: Interfaces (pick the interface to serve), Subnets
(replace the sample subnet). Nothing is handed out to your network before that.
Logs: journalctl -u sandia
MSG
