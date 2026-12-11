#!/usr/bin/env bash
# Installs Sandia and Kea DHCPv4 on Debian 13, and optionally runs Sandia as
# a systemd service that starts at boot. Run as root from a checkout, e.g.
# /opt/sandia. Safe to re-run.
#
#   ./install.sh               ask whether to install the service
#   ./install.sh --service     install the service without asking
#   ./install.sh --no-service  do not install the service
set -euo pipefail

service=ask
case "${1:-}" in
    --service) service=yes ;;
    --no-service) service=no ;;
    "") ;;
    *) echo "Usage: $0 [--service|--no-service]" >&2; exit 2 ;;
esac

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

if [ "$service" = ask ]; then
    if [ -r /dev/tty ]; then
        read -r -p "Install Sandia as a systemd service that starts at boot? [Y/n] " answer </dev/tty || answer=
        case "$answer" in [Nn]*) service=no ;; *) service=yes ;; esac
    else
        echo "No terminal to ask on; installing the service (use --no-service to skip)."
        service=yes
    fi
fi

if [ "$service" = no ]; then
    cat <<MSG

Sandia is installed but not running as a service. Run it with:
  $dir/.venv/bin/sandia
It stops when you close that shell. To start it at boot later, run as root:
  $dir/.venv/bin/sandia --install-service
The admin password is printed on first start and saved in
/var/lib/sandia/initial-admin-password. Kea listens on no interface and serves
a sample 192.0.2.0/24 subnet until you configure it (Interfaces, Subnets).
MSG
    exit 0
fi

step "Installing and starting the sandia systemd service"
# Something other than our own service already on the port would make the new
# service crash-loop, and the health check below would wrongly pass against it.
mainpid=$(systemctl show -p MainPID --value sandia 2>/dev/null || echo 0)
other=$(ss -ltnpH 'sport = :7001' | grep -v "pid=$mainpid," || true)
if [ -n "$other" ]; then
    echo "Port 7001 is already in use by another process (an earlier Sandia run?):" >&2
    echo "$other" >&2
    echo "Stop it (kill the pid above), then run this script again." >&2
    exit 1
fi
"$dir/.venv/bin/sandia" --install-service
systemctl restart sandia

for _ in $(seq 20); do
    curl -ksf -o /dev/null https://127.0.0.1:7001/login && break
    sleep 1
done
sleep 2
systemctl is-active --quiet sandia && curl -ksf -o /dev/null https://127.0.0.1:7001/login || { journalctl -u sandia -n 20 --no-pager >&2; echo "Sandia did not start." >&2; exit 1; }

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
