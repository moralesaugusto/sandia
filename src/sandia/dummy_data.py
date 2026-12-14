import random
import time
from datetime import datetime, timedelta

from sqlmodel import Session, select

from .config import Settings
from .dns.config_file import render_dns_config
from .dns.lists import ListInfo, ListState, save_state
from .dns.model import Blocklist, DnsConfig, Record, Upstream
from .models import DnsStatSample, DnsUpstreamSample

DUMMY_CONF = """\
authoritative;
default-lease-time 600;
max-lease-time 7200;
option domain-name "example.test";
option domain-name-servers 8.8.8.8, 1.1.1.1;

# interface: eth0
subnet 192.168.50.0 netmask 255.255.255.0 {
    range 192.168.50.100 192.168.50.200;
    option routers 192.168.50.1;
    option broadcast-address 192.168.50.255;

    host printer {
        hardware ethernet b8:27:eb:12:34:56;
        fixed-address 192.168.50.50;
    }

    host nas {
        hardware ethernet b0:4e:26:aa:bb:cc;
        fixed-address 192.168.50.51;
    }
}

# interface: eth1
subnet 10.0.5.0 netmask 255.255.255.0 {
    range 10.0.5.50 10.0.5.150;
    option routers 10.0.5.1;
}

host workstation1 {
    hardware ethernet ac:de:48:11:22:33;
    fixed-address 192.168.50.60;
}
"""

DUMMY_INTERFACES_CONF = """\
# Defaults for isc-dhcp-server (sourced by init script / systemd unit).
# This is dummy data - editing it here has no effect on any real service.

DHCPDv4_CONF=/etc/dhcp/dhcpd.conf
DHCPDv4_PID=/run/dhcp-server/dhcpd.pid

INTERFACESv4="eth0 eth1"
INTERFACESv6=""
"""

DUMMY_LEASES = """\
lease 192.168.50.50 {
  starts 3 2026/09/02 08:00:00;
  ends 3 2026/09/02 20:00:00;
  binding state active;
  hardware ethernet b8:27:eb:12:34:56;
  client-hostname "printer";
}
lease 192.168.50.101 {
  starts 3 2026/09/02 09:15:00;
  ends 3 2026/09/02 21:15:00;
  binding state active;
  hardware ethernet ac:de:48:22:33:44;
  client-hostname "johns-laptop";
}
lease 192.168.50.102 {
  starts 3 2026/09/02 07:00:00;
  ends 3 2026/09/02 07:30:00;
  binding state free;
  hardware ethernet 22:33:44:55:66:77;
}
lease 192.168.50.103 {
  starts 3 2026/09/02 10:00:00;
  ends 3 2026/09/02 22:00:00;
  binding state active;
  hardware ethernet 18:65:71:22:33:44;
  client-hostname "guest-phone";
}
lease 10.0.5.75 {
  starts 3 2026/09/02 06:00:00;
  ends 3 2026/09/02 18:00:00;
  binding state active;
  hardware ethernet 40:b4:cd:11:22:33;
  client-hostname "iot-sensor";
}
"""

DUMMY_DHCP_LOG = """\
Sep  2 08:00:00 sandia-demo dhcpd[1234]: DHCPDISCOVER from b8:27:eb:12:34:56 via eth0
Sep  2 08:00:00 sandia-demo dhcpd[1234]: DHCPOFFER on 192.168.50.50 to b8:27:eb:12:34:56 via eth0
Sep  2 08:00:00 sandia-demo dhcpd[1234]: DHCPREQUEST for 192.168.50.50 (192.168.50.1) from b8:27:eb:12:34:56 via eth0
Sep  2 08:00:00 sandia-demo dhcpd[1234]: DHCPACK on 192.168.50.50 to b8:27:eb:12:34:56 via eth0
Sep  2 09:15:00 sandia-demo dhcpd[1234]: DHCPDISCOVER from ac:de:48:22:33:44 via eth0
Sep  2 09:15:00 sandia-demo dhcpd[1234]: DHCPOFFER on 192.168.50.101 to ac:de:48:22:33:44 via eth0
Sep  2 09:15:00 sandia-demo dhcpd[1234]: DHCPREQUEST for 192.168.50.101 (192.168.50.1) from ac:de:48:22:33:44 via eth0
Sep  2 09:15:00 sandia-demo dhcpd[1234]: DHCPACK on 192.168.50.101 to ac:de:48:22:33:44 via eth0
Sep  2 10:00:00 sandia-demo dhcpd[1234]: DHCPDISCOVER from 18:65:71:22:33:44 via eth0
Sep  2 10:00:00 sandia-demo dhcpd[1234]: DHCPOFFER on 192.168.50.103 to 18:65:71:22:33:44 via eth0
Sep  2 10:00:00 sandia-demo dhcpd[1234]: DHCPREQUEST for 192.168.50.103 (192.168.50.1) from 18:65:71:22:33:44 via eth0
Sep  2 10:00:00 sandia-demo dhcpd[1234]: DHCPACK on 192.168.50.103 to 18:65:71:22:33:44 via eth0
Sep  2 11:05:12 sandia-demo dhcpd[1234]: DHCPREQUEST for 192.168.50.220 from aa:bb:cc:00:11:22 via eth0: unknown lease 192.168.50.220
Sep  2 11:05:12 sandia-demo dhcpd[1234]: DHCPNAK on 192.168.50.220 to aa:bb:cc:00:11:22 via eth0
Sep  2 11:05:13 sandia-demo dhcpd[1234]: DHCPDISCOVER from aa:bb:cc:00:11:22 via eth0
Sep  2 12:40:07 sandia-demo dhcpd[1234]: DHCPDISCOVER from de:ad:be:ef:00:01 via eth1: no free leases
"""


# The same demo network for SANDIA_DHCP_BACKEND=kea.
DUMMY_KEA_CONF = """\
// Dummy data - editing it here has no effect on any real service.
{
"Dhcp4": {
    "interfaces-config": { "interfaces": [ "eth0", "eth1" ] },
    "lease-database": { "type": "memfile", "lfc-interval": 3600 },
    "valid-lifetime": 600,
    "max-valid-lifetime": 7200,
    "option-data": [
        { "name": "domain-name", "data": "example.test" },
        { "name": "domain-name-servers", "data": "8.8.8.8, 1.1.1.1" }
    ],
    "subnet4": [
        {
            "id": 1,
            "subnet": "192.168.50.0/24",
            "pools": [ { "pool": "192.168.50.100 - 192.168.50.200" } ],
            "option-data": [ { "name": "routers", "data": "192.168.50.1" } ],
            "reservations": [
                { "hostname": "printer", "hw-address": "b8:27:eb:12:34:56", "ip-address": "192.168.50.50" },
                { "hostname": "nas", "hw-address": "b0:4e:26:aa:bb:cc", "ip-address": "192.168.50.51" },
                { "hostname": "workstation1", "hw-address": "ac:de:48:11:22:33", "ip-address": "192.168.50.60" }
            ]
        },
        {
            "id": 2,
            "subnet": "10.0.5.0/24",
            "pools": [ { "pool": "10.0.5.50 - 10.0.5.150" } ],
            "option-data": [ { "name": "routers", "data": "10.0.5.1" } ]
        }
    ]
}
}
"""

DUMMY_KEA_LEASES = """\
address,hwaddr,client_id,valid_lifetime,expire,subnet_id,fqdn_fwd,fqdn_rev,hostname,state,user_context,pool_id
192.168.50.50,b8:27:eb:12:34:56,,43200,1788379200,1,0,0,printer,0,,0
192.168.50.101,ac:de:48:22:33:44,,43200,1788383700,1,0,0,johns-laptop,0,,0
192.168.50.102,22:33:44:55:66:77,,1800,1788334200,1,0,0,,2,,0
192.168.50.103,18:65:71:22:33:44,,43200,1788386400,1,0,0,guest-phone,0,,0
10.0.5.75,40:b4:cd:11:22:33,,43200,1788372000,2,0,0,iot-sensor,0,,0
"""

DUMMY_KEA_LOG = """\
2026-09-02 08:00:00.101 INFO  [kea-dhcp4.leases/812.140] DHCP4_LEASE_OFFER [hwtype=1 b8:27:eb:12:34:56], cid=[no info], tid=0x1a2b3c01: lease 192.168.50.50 will be offered
2026-09-02 08:00:00.212 INFO  [kea-dhcp4.leases/812.140] DHCP4_LEASE_ALLOC [hwtype=1 b8:27:eb:12:34:56], cid=[no info], tid=0x1a2b3c01: lease 192.168.50.50 has been allocated for 43200 seconds
2026-09-02 09:15:00.101 INFO  [kea-dhcp4.leases/812.140] DHCP4_LEASE_OFFER [hwtype=1 ac:de:48:22:33:44], cid=[no info], tid=0x1a2b3c02: lease 192.168.50.101 will be offered
2026-09-02 09:15:00.212 INFO  [kea-dhcp4.leases/812.140] DHCP4_LEASE_ALLOC [hwtype=1 ac:de:48:22:33:44], cid=[no info], tid=0x1a2b3c02: lease 192.168.50.101 has been allocated for 43200 seconds
2026-09-02 10:00:00.101 INFO  [kea-dhcp4.leases/812.140] DHCP4_LEASE_OFFER [hwtype=1 18:65:71:22:33:44], cid=[no info], tid=0x1a2b3c03: lease 192.168.50.103 will be offered
2026-09-02 10:00:00.212 INFO  [kea-dhcp4.leases/812.140] DHCP4_LEASE_ALLOC [hwtype=1 18:65:71:22:33:44], cid=[no info], tid=0x1a2b3c03: lease 192.168.50.103 has been allocated for 43200 seconds
2026-09-02 11:05:12.300 DEBUG [kea-dhcp4.bad-packets/812.140] DHCP4_PACKET_NAK_0004 [hwtype=1 aa:bb:cc:00:11:22], cid=[no info], tid=0x1a2b3c04: failed to grant a lease, client sent ciaddr 0.0.0.0, requested-ip-address 192.168.50.220
2026-09-02 12:40:07.400 WARN  [kea-dhcp4.alloc-engine/812.140] ALLOC_ENGINE_V4_ALLOC_FAIL_SUBNET [hwtype=1 de:ad:be:ef:00:01], cid=[no info], tid=0x1a2b3c05: failed to allocate an IPv4 lease in the subnet 10.0.5.0/24, subnet-id 2, shared network (none)
"""


def seed_dummy_data(settings: Settings) -> None:
    """Write synthetic config/leases files for exploring the UI without a
    real DHCP server. Only writes if the files don't already exist, so
    edits made through the UI in a prior run survive a restart."""
    kea = settings.dhcp_backend == "kea"
    settings.dhcpd_conf_path.parent.mkdir(parents=True, exist_ok=True)
    if not settings.dhcpd_conf_path.exists():
        settings.dhcpd_conf_path.write_text(DUMMY_KEA_CONF if kea else DUMMY_CONF)

    settings.leases_path.parent.mkdir(parents=True, exist_ok=True)
    if not settings.leases_path.exists():
        settings.leases_path.write_text(DUMMY_KEA_LEASES if kea else DUMMY_LEASES)

    if not kea:
        settings.interfaces_conf_path.parent.mkdir(parents=True, exist_ok=True)
        if not settings.interfaces_conf_path.exists():
            settings.interfaces_conf_path.write_text(DUMMY_INTERFACES_CONF)

    settings.dhcp_log_path.parent.mkdir(parents=True, exist_ok=True)
    if not settings.dhcp_log_path.exists():
        settings.dhcp_log_path.write_text(DUMMY_KEA_LOG if kea else DUMMY_DHCP_LOG)


_DUMMY_DOMAINS = [
    ("example.com", 30),
    ("debian.org", 14),
    ("github.com", 18),
    ("cdn.example.net", 12),
    ("time.example.org", 6),
    ("ads.tracker.example", 10),
    ("telemetry.vendor.example", 7),
    ("nas.lan", 9),
    ("printer.lan", 4),
    ("nonexistent.invalid", 3),
    ("www.youtube.com", 8),
]
_DUMMY_CLIENTS = [
    "192.168.50.101",
    "192.168.50.103",
    "192.168.50.50",
    "192.168.50.60",
    "10.0.5.75",
]
_BLOCKED = {"ads.tracker.example", "telemetry.vendor.example"}
_DETECTED = {"www.youtube.com": "youtube.com"}  # name -> its detected service's domain


def _dummy_dns_config() -> DnsConfig:
    return DnsConfig(
        listen=["0.0.0.0"],
        access=[
            ("127.0.0.0/8", "allow"),
            ("192.168.50.0/24", "allow"),
            ("10.0.5.0/24", "allow"),
        ],
        upstreams=[
            Upstream("1.1.1.1", "cloudflare-dns.com"),
            Upstream("9.9.9.9", "dns.quad9.net"),
        ],
        rules=[
            "||ads.tracker.example^",
            "||telemetry.vendor.example^",
            "@@||ok.tracker.example^",
            "192.168.50.51 nas.lan",
        ],
        detect={"youtube": ["youtube.com", "googlevideo.com"]},
        records=[
            Record("printer.lan", "A", "192.168.50.50", 300, True),
            Record("*.home.lan", "A", "192.168.50.10", 60),
            Record("files.lan", "CNAME", "nas.lan", 300),
        ],
        blocklists=[
            Blocklist("adguard-dns-filter.rpz.sandia", "", managed=True),
            Blocklist("adaway.rpz.sandia", "", managed=True),
            Blocklist("old-list.rpz.sandia", "", managed=True, enabled=False),
        ],
    )


def _dummy_dns_log(now: datetime) -> str:
    rng = random.Random(7)
    names = [name for name, weight in _DUMMY_DOMAINS for _ in range(weight)]
    lines = []
    moment = now - timedelta(hours=3)
    for _i in range(600):
        moment += timedelta(seconds=rng.randint(5, 30))
        name, client = rng.choice(names), rng.choice(_DUMMY_CLIENTS)
        qtype = rng.choice(["A", "A", "AAAA"])
        stamp = f"{moment:%b} {moment.day:2d} {moment:%H:%M:%S} dummy unbound[1]: [1:0]"
        lines.append(f"{stamp} query: {client} {name}. {qtype} IN")
        if name in _BLOCKED:
            lines.append(
                f"{stamp} info: {name}. always_nxdomain {client}@40000 {name}. {qtype} IN"
            )
            lines.append(
                f"{stamp} reply: {client} {name}. {qtype} IN NXDOMAIN 0.000000 1 40"
            )
        elif name in _DETECTED:
            lines.append(f"{stamp} info: {_DETECTED[name]}. inform {client}@40000 {name}. {qtype} IN")
            lines.append(f"{stamp} reply: {client} {name}. {qtype} IN NOERROR 0.021000 0 90")
        elif name == "nonexistent.invalid":
            lines.append(
                f"{stamp} reply: {client} {name}. {qtype} IN NXDOMAIN 0.0{rng.randint(10, 99)}000 0 109"
            )
        else:
            cached = rng.random() < 0.6
            lines.append(
                f"{stamp} reply: {client} {name}. {qtype} IN NOERROR {0.0 if cached else rng.uniform(0.01, 0.4):.6f} {int(cached)} 80"
            )
    return "\n".join(lines) + "\n"


_DUMMY_DNS_STATS = """\
total.num.queries=600
total.num.cachehits=360
total.num.cachemiss=240
total.num.prefetch=12
total.recursion.time.avg=0.092
time.up=10800
num.query.type.A=420
num.query.type.AAAA=180
num.query.tls=40
num.query.https=25
num.query.class.IN=600
num.answer.rcode.NOERROR=480
num.answer.rcode.NXDOMAIN=118
num.answer.rcode.SERVFAIL=2
num.answer.secure=210
num.answer.bogus=0
mem.cache.rrset=412000
mem.cache.message=205000
"""


def seed_dummy_dns(settings: Settings, engine) -> None:
    """Synthetic Unbound config, query log, counters and history, written
    once like the DHCP dummy files."""
    folder = settings.unbound_conf_path.parent
    folder.mkdir(parents=True, exist_ok=True)
    if not settings.unbound_conf_path.exists():
        settings.unbound_conf_path.write_text(render_dns_config(_dummy_dns_config()))
    if not (settings.data_dir / "dns-lists.json").exists():
        now = int(time.time())
        save_state(
            settings,
            ListState(
                "daily",
                {
                    "adguard-dns-filter": ListInfo(
                        "AdGuard DNS filter",
                        "https://adguardteam.github.io/HostlistsRegistry/assets/filter_1.txt",
                        202239,
                        2,
                        880,
                        updated=now - 5 * 3600,
                        checked=now - 600,
                    ),
                    "adaway": ListInfo(
                        "AdAway default blocklist",
                        "https://adguardteam.github.io/HostlistsRegistry/assets/filter_2.txt",
                        6540,
                        0,
                        12,
                        updated=now - 3 * 86400,
                        checked=now - 600,
                    ),
                    "old-list": ListInfo(
                        "Old list",
                        "https://example.invalid/old.txt",
                        1200,
                        0,
                        0,
                        updated=now - 20 * 86400,
                        checked=now - 20 * 86400,
                    ),
                },
            ),
        )
    if not settings.dns_log_path.exists():
        settings.dns_log_path.write_text(_dummy_dns_log(datetime.now()))
    if not settings.dns_dummy_stats_path.exists():
        settings.dns_dummy_stats_path.write_text(_DUMMY_DNS_STATS)
    with Session(engine) as session:
        if session.exec(select(DnsStatSample)).first() is None:
            rng = random.Random(11)
            now, total, hits = int(time.time()), 0, 0
            for minute in range(24 * 60, 0, -5):
                step = (
                    rng.randint(2, 30)
                    if 7 * 60 < (24 * 60 - minute) % 1440 < 23 * 60
                    else rng.randint(0, 6)
                )
                total, hits = total + step, hits + int(step * 0.6)
                session.add(
                    DnsStatSample(
                        ts=now - minute * 60,
                        up=86400 - minute * 60,
                        queries=total,
                        cachehits=hits,
                        cachemiss=total - hits,
                        noerror=int(total * 0.8),
                        nxdomain=int(total * 0.19),
                        servfail=total // 300,
                        refused=0,
                        blocked=int(total * 0.12),
                    )
                )
                for server, base in ("1.1.1.1@853", 30), ("9.9.9.9@853", 55), ("8.8.8.8@853", 95):
                    session.add(DnsUpstreamSample(ts=now - minute * 60, server=server, rtt_ms=base + rng.randint(-8, 14)))
            session.commit()
