<div align="center">

<img src="src/sandia/static/favicon.svg" alt="Sandia logo" width="96" height="96">

# Sandia

**S**omehow, **A**nother **N**etwork **D**HCP **I**s **A**live.

A modern web console and front end for **Kea DHCPv4** and the **Unbound** DNS resolver. Sandia does not replace either server: it edits their configuration safely and shows what they are doing. See every device, every lease and every address at a glance, find out *why* a client didn't get an IP, ask a built-in AI assistant about your network, and change the config without ever taking the server down.

[![Release](https://img.shields.io/github/v/release/moralesaugusto/sandia?color=e11d48&label=release)](https://github.com/moralesaugusto/sandia/releases)
[![Python](https://img.shields.io/badge/python-3.13%2B-3776ab)](pyproject.toml)
[![FastAPI](https://img.shields.io/badge/FastAPI-htmx-059669)](https://fastapi.tiangolo.com)
[![License: MIT](https://img.shields.io/badge/license-MIT-16a34a)](LICENSE)
![No build step](https://img.shields.io/badge/frontend-no%20build%20step-334155)

<img src="screenshots/ai-assistant.png" alt="Sandia device inventory with the AI assistant answering a question about the DHCP pool" width="100%">

</div>

---

*Sandia* is Spanish for watermelon, and the logo and colors run with it. Under the rind it is a single, self-hosted Python app that reads the same data Kea does (`kea-dhcp4.conf`, the lease file, the DHCP log), so it shows the real state of your network with no agents, no extra database server and no frontend build.

## Ask your DHCP server questions

Sandia includes an **AI assistant** that you connect to your own [Ollama](https://ollama.com) server. It opens as a floating, draggable chat window on every page (the screenshot above), and answers in plain language using your live data: the service status, `kea-dhcp4.conf`, active leases, the lease records Kea still keeps and the recent DHCP log, plus, when Sandia manages Unbound, its settings, counters and the last hour of DNS queries.

> *How full is the DHCP pool, and is anything wrong with the server?*
> *Which devices have static reservations?*
> *Why might this laptop keep getting a DHCPNAK?*
> *What lease time is configured for the guest subnet?*

- **Private by design.** It talks only to the Ollama instance you choose, on your own network. Nothing is sent to a cloud service.
- **Read-only.** The assistant explains and points you to the right page; it never changes your configuration.
- **Two-minute setup.** Go to *System > AI Settings*, enter your Ollama server's IP, click *Load models* and pick one. The chat button appears for every user. Leave it unset and Sandia works exactly the same without it.
- **Context size: 16k by default.** The model reads Sandia's snapshot of your network, the conversation and its reply within one context window. Ollama's own default depends on the GPU (4k tokens below 24 GB of video memory), which is too small: the model would silently miss part of your data. So Sandia sends a context size with every question, 16k (16,384 tokens) unless you change it under *System > AI Settings*. 16k holds the snapshot of most home and small-office networks. Pick 32k or more for large networks if the Ollama host has the memory: a bigger window needs noticeably more RAM or video memory, and a model never reads more than its own maximum. Pick 8k on a small machine; the model then sees less of the data.
- **Speaks your language.** Replies follow the language setting (English, Spanish, French or Portuguese), and the conversation stays open as you move between pages.

## Highlights

<table>
<tr>
<td width="50%" valign="top">

### See your address space
Every subnet's pool drawn as an SVG grid, one cell per address, colored free / leased / reserved / denied. Right-click any cell to open the device, diagnose it, reserve it or deny it.

<img src="screenshots/subnet-map.png" alt="Subnet map with a right-click menu open on an address">

</td>
<td width="50%" valign="top">

### Know every device
One row per MAC, correlated from reservations, current leases, full lease history and DHCP activity. Search, filter, sort, bulk-select and export to CSV.

<img src="screenshots/devices.png" alt="Device inventory table">

</td>
</tr>
<tr>
<td width="50%" valign="top">

### Device 360
Identity, vendor, current network state, reservation, every IP a MAC has held, and its DHCP activity on one page, linked to the subnet map and diagnostics.

<img src="screenshots/device-detail.png" alt="Device detail page with lease history">

</td>
<td width="50%" valign="top">

### Diagnostics built on evidence
"Why didn't this client get an IP?" Sandia rebuilds the DHCP flow (subnet, reservation, pool, availability, response, lease) from real data and reports one root cause, with its evidence and confidence level. It never presents a guess as a fact.

<img src="screenshots/diagnostics.png" alt="Client diagnostics showing the DHCP flow">

</td>
</tr>
<tr>
<td width="50%" valign="top">

### Live leases
Active leases with MAC vendor lookup, state filters, sortable columns, CSV export and a right-click menu to reserve or deny a client.

<img src="screenshots/leases.png" alt="Leases table">

</td>
<td width="50%" valign="top">

### English, Spanish, French or Portuguese, dark or light
Switch language and theme from any page; the choice is saved on your account. Acronyms stay as sysadmins say them; the Spanish UI also keeps lease, subnet and pool in English.

<img src="screenshots/spanish-light.png" alt="Dashboard in Spanish with the light theme">

</td>
</tr>
</table>

## DNS with Unbound

Optional, and managed through the same stage, validate, review, apply and roll back steps as DHCP. Install it with `./install.sh --with unbound` (or `both`); until then the DNS menu says how.

<table>
<tr>
<td width="50%" valign="top">

### Statistics and health
Queries, cache hit ratio, blocked answers, encrypted queries, DNSSEC results, a 24 hour, 7 day and 30 day history, and the top domains, blocked domains and clients.

<img src="screenshots/dns-overview.png" alt="DNS overview with statistics and top lists">

</td>
<td width="50%" valign="top">

### Query log with MAC and vendor
Every query with its client, the client's MAC address and vendor, and the answer. Right-click a domain or client for actions. The log and the statistics can be cleared.

<img src="screenshots/dns-query-log.png" alt="DNS query log with MAC address and vendor columns">

</td>
</tr>
<tr>
<td width="50%" valign="top">

### AdGuard-compatible blocklists
Add lists from the AdGuard registry or any hosts file by URL. Each shows its rules and last update; edit, disable, remove, check for updates, or schedule them. Rewrites cover names, wildcards, A, AAAA and CNAME. Blocked Services switches off whole services or categories (social networks, gaming, streaming...) from AdGuard's public service list.

<img src="screenshots/dns-blocklists.png" alt="DNS blocklists with rules, last updated and schedule">

</td>
<td width="50%" valign="top">

### Private upstream and encrypted DNS
Separate fields for regular and encrypted upstream resolvers, a button to check they answer, about 35 more Unbound options, and DNS-over-TLS and DNS-over-HTTPS served with a generated P-384 certificate. Upstream queries use DNS-over-TLS, so your ISP does not see plain-text lookups.

<img src="screenshots/dns-settings.png" alt="DNS settings with upstream resolvers and encrypted DNS">

</td>
</tr>
</table>

<div align="center">
<img src="screenshots/dashboard.png" alt="Dashboard with service status, device counts and subnet utilization" width="100%">
</div>

## What you get

- **Safe config changes.** Every change is staged, validated with `kea-dhcp4 -t`, diffed, backed up, installed atomically, then Kea reloads it and is checked. If it doesn't come back up, the previous config is restored automatically. Edits change only what you changed in `kea-dhcp4.conf` - comments and settings Sandia doesn't manage are kept.
- **Right-click everywhere.** Leases, subnet map cells, reservations and devices all have context menus that offer only the actions that apply to that object.
- **Reservations and subnets** without hand-editing: pool ranges, routers, DNS, NTP, PXE boot options, interface tags, bulk delete, and a raw editor for everything else.
- **AI assistant (optional).** Plug in your own Ollama server and ask questions about your config, leases and logs from any page. See [Ask your DHCP server questions](#ask-your-dhcp-server-questions).
- **DHCP Event Log and Wall of Shame.** Browse parsed DHCP log events, and see the devices causing the most DHCPNAKs, IP changes and abandoned leases.
- **Front end for Kea and Unbound.** Kea DHCPv4 is the supported DHCP server and Unbound the supported DNS server; install either or both, and Sandia shows the pages of whatever is present.
- **Kea first.** Kea DHCPv4 is the supported DHCP server. isc-dhcp-server still works with `SANDIA_DHCP_BACKEND=isc` but is no longer supported - see [migrating](INSTRUCTIONS.md#migrating-from-isc-dhcp-server).
- **Built for admins.** Role-based access (admin / operator / viewer), an audit log of every change, login rate limiting, and HTTPS by default with an auto-generated certificate.

## Install

On a Debian 13 server, as root (installs Kea and/or Unbound, `uv`, and a `sandia` systemd service):

```bash
apt-get install -y git
git clone https://github.com/moralesaugusto/sandia.git /opt/sandia
/opt/sandia/install.sh        # asks before installing the systemd service; --service / --no-service skip the question
```

Kea (DHCP) and Unbound (DNS) are both optional: pass `--with kea`, `--with unbound` or `--with both` (it asks otherwise), and run the script again later to add the other one. It prints the URL and the generated admin password when it finishes. Assumes Debian 13, root, and internet access during install. The browser does not need internet: Sandia serves its own styles and scripts, and only the Inter font comes from Google Fonts (without it, the system font is used). Other systems and containers: see [Prerequisites](INSTRUCTIONS.md#prerequisites).

Unbound is installed from Debian's own package, which listens on localhost only. The first DNS change you save in Sandia writes its own settings, and by default those listen on all interfaces and allow all clients, so restrict them in DNS > Settings if the machine can be reached from networks you do not trust (an open resolver can be abused for amplification attacks). If `systemd-resolved` is running, it holds `127.0.0.53:53` and stops Unbound from listening on every address. The installer prints a note but does not stop it, since that changes how this machine resolves names. To let Unbound listen on port 53 of all addresses, run `systemctl disable --now systemd-resolved` yourself first.

To update an existing install, see [Updating](INSTRUCTIONS.md#updating); the `beta` branch is described under [The beta branch](INSTRUCTIONS.md#the-beta-branch).

### Kea does not answer after a reboot

Symptom: after a reboot Kea only serves once you press Apply. The cause is boot order, not Sandia: Kea starts before its network interfaces are up and, with its default of one attempt, gives up opening its sockets. The journal shows `DHCPSRV_OPEN_SOCKET_FAIL ... the interface eth0 is down` and `maximum number of open service sockets attempts: 0, has been exhausted`. Apply "fixes" it because the reload opens the sockets again.

Debian already starts Kea after `network-online.target`, and that is not enough: in a container the interfaces are still reported down at that moment. The fix is on Kea's side. `interfaces-config` gets `service-sockets-max-retries` (30) and `service-sockets-retry-wait-time` (5000 ms), so Kea keeps trying for 2.5 minutes and opens its sockets once the interfaces are up. Every configuration Sandia saves sets them, and `install.sh` adds them to an existing `/etc/kea/kea-dhcp4.conf` (the original is kept as `kea-dhcp4.conf.before-retry`). Values you already set in the file are kept. Check with `ss -lunp | grep ':67'` after a boot.

## Performance

Measured on a Debian 13 virtual machine with 2 CPUs and 1.5 GB of RAM, running Sandia, Kea and Unbound together with the AdGuard DNS filter loaded (about 202,000 blocked names, Unbound on 2 threads):

| Process | Memory |
|---|---|
| Unbound | 264 MB |
| Sandia (web app) | 105 MB |
| Kea DHCPv4 | 23 MB |
| **Total** | **about 390 MB** |

Unbound is the part that grows, with the blocklists:

| Unbound setup | Memory |
|---|---|
| No blocklists | roughly 30 to 60 MB (estimate) |
| One list of 100,000 names | about 63 MB (measured) |
| AdGuard DNS filter and AdAway lists (about 208,000 names) | about 280 MB (measured) |

As a rule of thumb, each 1,000 blocked names cost about 1 MB, on top of the resolver's own 20 to 30 MB. More threads and larger cache sizes (DNS > Settings > Advanced options) use more. While a list updates, Unbound briefly holds the old and the new version; that peak has not been measured, so leave some headroom. Applying a change to a large list takes a few seconds, during which the service shows as reloading.

Requirements:

- **Operating system:** Debian 13, as root. Other systems are not tested.
- **Memory:** 1 GB is enough for a home network with one or two large lists. 2 GB leaves room for more lists or a busy query log. With Kea only, 256 MB is plenty (Sandia and Kea together used about 130 MB).
- **CPU:** 1 core works; 2 cores are comfortable. Set the thread count in the advanced options to roughly the number of cores on a busy resolver. CPU use has not been measured.
- **Disk:** about 85 MB for Sandia and its Python environment, about 12 MB for the zone file of a 200,000-name blocklist (measured), and the system journal, which grows with query logging (8 MB on the test machine, with little traffic). Turn off "Log every query and answer" to stop that.
- **Network:** internet access during install and for blocklist downloads.
- **Query log size:** Sandia reads at most the last 60,000 lines of the journal, so memory use stays bounded on a busy network. Heavy logs have not been tested.

## Try it without installing

Needs Python 3.13+ and [uv](https://docs.astral.sh/uv/). Dummy mode works in any container or laptop.

```bash
git clone https://github.com/moralesaugusto/sandia.git
cd sandia
uv sync
uv run sandia --dummy        # try it with realistic demo data, no root needed
```

Open `https://localhost:7001` and sign in with `admin` / `admin` (dummy mode only; a real install generates a random admin password on first start, prints it, and saves it to `<data dir>/initial-admin-password`). To manage a real server by hand instead of using the installer, run it as root (and make `/etc/kea` owned by `root:_kea`, see [Prerequisites](INSTRUCTIONS.md#prerequisites)):

```bash
sudo .venv/bin/sandia
```

Setup, configuration (paths, port, HTTPS, log location), and porting to another machine are covered in [INSTRUCTIONS.md](INSTRUCTIONS.md).

## How it's built

FastAPI and Jinja2 on the server, htmx and a little vanilla JavaScript in the browser, Tailwind for styling, SQLite for users and the audit log. There is no SPA framework. The Tailwind CSS is built ahead of time into `src/sandia/static/app.css`; after adding Tailwind classes to a template, rebuild it (the script downloads the pinned standalone Tailwind CLI, no Node.js needed; a test fails if you forget):

```bash
./scripts/build-css.sh
uv run pytest
uv run ruff check .
```

## Links

- [INSTRUCTIONS.md](INSTRUCTIONS.md): setup, configuration and usage
- [CHANGELOG.md](CHANGELOG.md): release history

Screenshots are from a live installation, with MAC and IP addresses masked.

Released under the [MIT License](LICENSE).
