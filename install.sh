#!/usr/bin/env bash
# Installs Sandia plus Kea DHCPv4, the Unbound DNS resolver, or both, on Debian 13,
# and optionally runs Sandia as a systemd service that starts at boot. Run as
# root from a checkout, e.g. /opt/sandia. Safe to re-run: run it again later
# with a different choice to add the other server. Sandia shows the pages for
# whichever servers are installed.
#
#   ./install.sh                 ask what to install and whether to install the service
#   ./install.sh --with both     install Kea and Unbound (also: kea, unbound)
#   ./install.sh --service       install the service without asking
#   ./install.sh --no-service    do not install the service
#   ./install.sh --letsencrypt   also install certbot, for the optional Let's Encrypt page
set -euo pipefail

service=ask
with=ask
letsencrypt=no
usage() { echo "Usage: $0 [--with kea|unbound|both] [--service|--no-service] [--letsencrypt]" >&2; exit 2; }
while [ $# -gt 0 ]; do
    case "$1" in
        --service) service=yes ;;
        --no-service) service=no ;;
        --letsencrypt) letsencrypt=yes ;;
        --with) shift; [ $# -gt 0 ] || usage; with=$1 ;;
        --with=*) with=${1#--with=} ;;
        *) usage ;;
    esac
    shift
done
case "$with" in ask|kea|unbound|both) ;; *) usage ;; esac

[ "$(id -u)" -eq 0 ] || { echo "Run as root." >&2; exit 1; }
. /etc/os-release
[ "${ID:-}" = debian ] && [ "${VERSION_ID:-}" = 13 ] || echo "Warning: only Debian 13 is tested (this is ${PRETTY_NAME:-unknown})." >&2

dir=$(cd "$(dirname "$0")" && pwd)
step() { printf '\n==> %s\n' "$*"; }

have() { dpkg -s "$1" 2>/dev/null | grep -q '^Status: install ok installed'; }
have kea-dhcp4-server && have_kea=yes || have_kea=no
have unbound && have_unbound=yes || have_unbound=no

if [ "$with" = ask ]; then
    if [ "$have_kea" = yes ] && [ "$have_unbound" = yes ]; then
        with=both
    elif [ -r /dev/tty ]; then
        echo "Sandia manages Kea (DHCP) and Unbound (DNS). Already installed: kea=$have_kea unbound=$have_unbound"
        read -r -p "Install both? [Y/n] " answer </dev/tty || answer=
        case "$answer" in
            [Nn]*)
                read -r -p "Install which one? [kea/unbound] " answer </dev/tty || answer=
                case "$answer" in kea|unbound) with=$answer ;; *) echo "Expected kea or unbound." >&2; exit 2 ;; esac ;;
            *) with=both ;;
        esac
    elif [ "$have_kea" = yes ] || [ "$have_unbound" = yes ]; then
        echo "No terminal to ask on; keeping what is installed and adding nothing (use --with kea|unbound|both to add)."
        with=none
    else
        echo "No terminal to ask on; installing both (use --with kea|unbound to choose)."
        with=both
    fi
fi
want_kea=no; want_unbound=no
case "$with" in kea|both) want_kea=yes ;; esac
case "$with" in unbound|both) want_unbound=yes ;; esac
# Anything already installed stays managed; this run only adds.
[ "$have_kea" = yes ] && want_kea=yes
[ "$have_unbound" = yes ] && want_unbound=yes

packages="curl ca-certificates openssh-client"
[ "$want_kea" = yes ] && packages="$packages kea-dhcp4-server"
[ "$want_unbound" = yes ] && packages="$packages unbound"
[ "$letsencrypt" = yes ] && packages="$packages certbot python3-certbot-dns-cloudflare python3-certbot-dns-rfc2136"
step "Installing packages ($packages)"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
# shellcheck disable=SC2086
apt-get install -y -qq $packages

step "Installing uv"
if ! command -v uv >/dev/null; then
    curl -LsSf https://astral.sh/uv/install.sh | UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh
fi

step "Installing Sandia from $dir"
(cd "$dir" && uv sync --frozen --no-dev)

# Sandia refuses to write a config directory that is owned by anyone but
# root; Debian's kea package makes /etc/kea owned by _kea. Kea keeps read
# access through the group.
if [ "$want_kea" = yes ]; then
    step "Fixing /etc/kea ownership (root:_kea, 750)"
    chown root:_kea /etc/kea
    chmod 750 /etc/kea

    # Why: by default Kea tries to open its sockets once, at start. On a
    # container or a slow link the interfaces are still down at that moment
    # (journal: DHCPSRV_OPEN_SOCKET_FAIL ... the interface eth0 is down, then
    # DHCP4_OPEN_SOCKETS_FAILED ... attempts: 0 exhausted), so after a reboot
    # Kea runs but listens on nothing until someone reloads it, e.g. by
    # pressing Apply. Ordering it After=network-online.target does not help:
    # Debian's unit already does that and the interfaces are still reported
    # down. Kea's own retry does (service-sockets-max-retries and
    # service-sockets-retry-wait-time in Dhcp4.interfaces-config): it keeps
    # trying for 30 x 5 s and opens the sockets once the interfaces are up.
    # Sandia writes these on every config it saves; this adds them to a config
    # written before that, keeping a copy of the original. Values already in
    # the file are left alone.
    conf=/etc/kea/kea-dhcp4.conf
    if [ -f "$conf" ] && ! grep -q service-sockets-max-retries "$conf"; then
        step "Setting Kea's socket retry in $conf (copy: $conf.before-retry)"
        cp -p "$conf" "$conf.before-retry"
        "$dir/.venv/bin/python" -c 'import sys; from sandia.dhcpd.kea import with_socket_retry; p = sys.argv[1]; new = with_socket_retry(open(p).read()); open(p, "w").write(new)' "$conf" \
            || { echo "Could not set the socket retry; $conf is unchanged." >&2; cp -p "$conf.before-retry" "$conf"; }
    fi
fi

# Unbound listens on localhost only until you change it in Sandia (DNS >
# Settings). Debian's systemd-resolved stub holds 127.0.0.53:53, which blocks
# Unbound from listening on all addresses.
if [ "$want_unbound" = yes ] && systemctl is-active --quiet systemd-resolved 2>/dev/null; then
    echo "Note: systemd-resolved is running. To let Unbound listen on port 53 of every address, stop it first:" >&2
    echo "  systemctl disable --now systemd-resolved" >&2
fi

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
/var/lib/sandia/initial-admin-password.
MSG
    [ "$want_kea" = yes ] && echo "Kea listens on no interface and serves a sample 192.0.2.0/24 subnet until you configure it (Interfaces, Subnets)."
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

Logs: journalctl -u sandia
MSG
if [ "$want_kea" = yes ]; then
    echo "Kea listens on no interface and serves a sample 192.0.2.0/24 subnet until you"
    echo "configure it. In Sandia: Interfaces (pick the interface to serve), Subnets"
    echo "(replace the sample subnet). Nothing is handed out to your network before that."
fi
[ "$want_unbound" = yes ] && echo "Unbound listens on localhost only until you change it in Sandia (DNS > Settings)."
[ "$want_kea" = yes ] && [ "$want_unbound" = yes ] || echo "To add the other server later, run this script again with --with both."
exit 0
