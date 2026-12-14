# Changelog

All notable changes to this project are documented here.

## 1.7.3

### Changed
- DNS Settings: the log file rotation size can be any whole number of MB from 1 to 2048 (2 GB), 50 MB by default; the former sizes are offered as suggestions.

### Added
- DNS Query Log: a Service column naming the blocked or detected service that matched a query and its category, and a category filter.
- DNS Overview: Top services and Top categories, counting the queries blocked or detected services matched in the selected range.
- DNS: exclude client addresses or networks from filtering, on the Rules tab or by right-clicking a client. Custom rules, blocked services and blocklists do not apply to them; local records and detection still do. Applied with a reload, using Unbound's access-control and zone tags.

## 1.7.2

### Added
- Blocked Services: each service is Off, Detect or Block. Detect answers as usual and marks the service's queries in the Query Log (filter "Detected services") and on the DNS Overview, using Unbound's `inform` zones. A name that is also blocked stays blocked.
- DNS Settings: rotate Unbound's log file at 10, 50, 100 or 500 MB, see how many queries are stored and how large the database and log file are, and clear the query database.

### Changed
- The DNS query log is stored in SQLite. Unbound writes it to its own file, /var/lib/unbound/unbound.log, instead of the system journal, which dropped lines on a busy resolver (above about 330 a second); Sandia reads it in every few seconds and keeps queries for the chosen period. Existing installs are offered the move on the Query Log page. Clearing the query log now deletes the stored queries.

## 1.7.1

### Changed
- DNS: Rules, Blocked Services and Blocklists are now tabs of one sidebar entry, Filtering. Their addresses are unchanged.

## 1.7.0

### Added
- Blocked Services can update the service list automatically (every 6 or 12 hours, daily or weekly) and apply the new domains of the blocked services, logged in the Audit Log. It waits while a change can still be rolled back.

### Fixed
- Switching blocked services on or off restarted Unbound, emptying its cache, although a reload is enough; it now reloads and keeps the cache, as custom rules do. Checked on a real Unbound 1.26.2.
- A malformed service list download (wrong shape, or a service with no rule list) failed with a server error; it is now refused with a message and the old list is kept.
- The rule tester and the query log menu failed for a name blocked by a service when the saved service list could not be read; they now name the service by its id.
- The AI snapshot left out the Unbound line of a custom rule when a blocked service covers the same name.

### Changed
- DNS Overview: the range now applies to the Queries, Cache hit ratio, Blocked and Answer time tiles and to the top lists, not only to the graph; the range buttons sit above the tiles. Before, those tiles counted since Unbound started or over the whole log whatever range was selected.
- Blocked Services says when the service list has changed since the blocked services were applied, so their new domains can be applied.

## 1.6.5

### Added
- The AI assistant now sees DNS too, when Sandia manages Unbound: the service status, Sandia's Unbound settings, the counters since Unbound started, and the last hour of the query log (totals, most asked and most blocked names, busiest clients, SERVFAIL names and the last 100 queries). It also gets the lease records the DHCP server still keeps, so it can say who held an address and when.
- AI assistant context size: Sandia now tells Ollama how large a context window to use, 16k tokens by default, adjustable under System > AI Settings (4k to 128k). Ollama's own default is 4k on machines with less than 24 GB of video memory, too small for the snapshot, so the model silently missed part of the data. The README explains the trade-off.
- DNS > Blocked Services: AdGuard Home style switches to block whole services (TikTok, Steam, Netflix and about 140 more) or a whole category at once (social networks, messengers, streaming, gaming, AI, shopping, dating, gambling and others). The list is AdGuard's public services list, downloaded on request. Unbound blocks whole names only, so each service shows how many of its rules (wildcards, patterns) were skipped. Changes go through Review like every DNS change, and the rule tester names the service that blocks a name.

### Fixed
- The AI assistant got lease times in UTC next to log lines in local time, with nothing saying which was which; it now gets them in local time and is told so. Its instructions also named a page that no longer exists (Advanced Settings > Raw Config).

## 1.6.4

### Added
- Address history: "View address history" on any address in the subnet map and in the Leases context menu (and the IP links on Device 360) opens who held that address and when, from the lease records and the DHCP log, with a lookup for a given date and time. Each source says how far back it reaches; when no record covers the moment, the page says so instead of guessing.
- Phones and small screens: below 768 px wide the sidebar becomes a drawer opened from a menu button, the page padding shrinks, and every page fits the screen width (wide tables scroll inside their own box). A long press opens the context menus on touch screens, including iPhones, which never send a right-click. The desktop layout is unchanged.

### Fixed
- Lease times are now shown in the server's local time, like the logs, on Device 360, Leases and reservation details (they were shown as stored, in UTC). On servers not set to UTC, the device status ("lease expires in", "last DHCP activity ... ago") and the Wall of Shame time windows were also off by the timezone offset; they now compare like with like.
- Context menus opened on a scrolled page appeared where the click would have been on the unscrolled page, often far off screen; they now open at the pointer and are kept inside the window.
- The stylesheet link now changes whenever the stylesheet does, so after an update (including a `git pull` on beta, which keeps the version number) browsers load the new CSS instead of a cached one.

## 1.6.3

### Added
- Portuguese (Brazilian): the whole interface is available in Portuguese (EN | ES | FR | PT switch), and the AI assistant replies in Portuguese when it is selected.
- French: the whole interface is available in French (EN | ES | FR switch), and the AI assistant replies in French when it is selected.
- Pending review: changes you prepared but neither applied nor cancelled are listed, with a count in the menu, so they can be finished or discarded.

### Changed
- The menu is grouped by what things are for: DHCP (Reservations, Leases, Interfaces, Global Settings, Raw Config), DNS (now with its Raw Config), Diagnostics, and System (Service Status, Backups, Certificates, Advanced options, AI Settings, Users, Audit Log, About). "Advanced Settings" is gone.
- Certificates has its own page again (System > Certificates); the DHCP global settings page holds only DHCP settings.
- Menu groups you open stay open on the next page, and `/` jumps to the sidebar search.
- The DNS overview's Health panel no longer re-validates the whole Unbound configuration on every view. With large blocklists that took seconds (3.4 s with ~209,000 blocked names); the result is now reused until a file Unbound reads changes, and re-checked at least every 30 minutes. Measurements are in `performance.md`.
- The dashboard, DNS overview, query log and Wall of Shame share one read of Unbound's query log for 15 seconds and read it in the background, so moving between them is fast and they no longer hold up other pages. With ~25,000 queries in the log each of these pages took about 1.5 s. Measurements are in `performance.md`.
- Pages appear faster: the Tailwind CSS is built once (`scripts/build-css.sh`) and served by Sandia instead of being generated in the browser on every page, and htmx is served by Sandia too. The browser no longer needs internet access; only the Inter font still comes from Google Fonts.
- Version bumped to 1.6.3.

### Fixed
- Kea serving nothing after a reboot until Apply was clicked: it started before its network interfaces were up and gave up opening sockets. Saving the configuration from Sandia now sets Kea's socket retry (30 tries, 5 seconds apart) unless the file already sets it, and `install.sh` adds it to an existing Kea config.
- The "Kea DHCP server is not installed" notice no longer appears on Service Status and Certificates when Unbound is installed, since those pages are not only about DHCP.

## 1.6.2

### Added
- Advanced Settings > Advanced options (admin): turn the rollback banner off or choose how long it is offered (5, 10, 30 or 60 minutes); keep only the newest N backups per service; choose how much of the DHCP and DNS logs are read, how often the DNS statistics are sampled, the query log page size, and how long a login lasts. The defaults are what Sandia did before.
- Advanced Settings > General, Certificates section: optional Let's Encrypt certificates for the web interface and for Unbound's DNS-over-TLS and DNS-over-HTTPS, with a web check or a Cloudflare or RFC 2136 DNS check, a test run first, automatic renewal, and a way back: a certificate that does not load or answer is replaced by the previous one, Unbound's files are restored if it rejects them, and a button goes back by hand. It needs `certbot` (`./install.sh --letsencrypt`) and does nothing until it is set up.

### Changed
- Version bumped to 1.6.2.

## 1.6.1

### Added
- The DNS query log and overview show the MAC address and vendor of clients that have a DHCP reservation, even without a lease on record.
- DNS overview: the "Queries over time" bars are split by colour into allowed, cached, NXDOMAIN, blocked and failed, with a legend and totals, and there is a new last hour (1h) range counted minute by minute from the query log. For longer ranges "blocked" counts blocklist answers only (Unbound keeps no counter for custom rules).
- DNS overview: an Upstream speed card shows each upstream resolver's round-trip time as Unbound measures it (`unbound-control dump_infra`), refreshed every 10 seconds, with the average over the selected range from one reading per minute; and an Answer time tile (average, p95, cached and not cached) from the query log.
- Dashboard: DNS tiles next to the DHCP ones (service, queries, blocked in the last hour, cache hit ratio, answer time, fastest upstream) and a Memory section with the resident memory of Sandia, Kea and Unbound, the machine's free memory and how many blocked names Unbound holds. Every tile links to the page with the detail.
- DNS query log: filter by date and time (From and To, in server time, or a quick period of 15 minutes, an hour, 24 hours or 7 days; the journal is asked only for that part) and page through the results, 250 rows per page by default (50, 100 or 500 can be chosen), with Previous and Next and the filters kept across pages.
- Dashboard: coloured sections (DHCP green, DNS pink, Memory in the brand colours), icon badges on the DNS tiles, a bar of how the last hour's answers were split (allowed, cached, NXDOMAIN, blocked, failed) with a link to each, a bar of how the machine's memory is split between Sandia, Kea, Unbound, everything else and what is free, a Normal, High or Critical label on each subnet bar, and a coloured dot on each recent activity entry (failures red, removals and resets amber).
- Wall of Shame: a DNS part below the abandoned leases with the most blocked clients, the chattiest clients, the same name asked again and again by one client, and the clients with the most failed lookups (NXDOMAIN, SERVFAIL, REFUSED). Plain counts from the query log for the same 24 hours, 7 days or all available, each count linking to the matching queries.
- Sidebar: Reservations, Leases and Interfaces are grouped under a new DHCP menu. Advanced Settings gains DNS Raw Config; the existing Raw Config entry is now called DHCP Raw Config.
- The Dashboard says it is a front end for Kea DHCPv4 and the Unbound resolver; the backend badge beside the logo in the sidebar is gone.
- The About page has an Unbound DNS section: the version Unbound reports, the service, the managed config file, the control socket, where the DNS queries are read from and how many log lines, how long history is kept, and the certificate and blocklist folders.

### Changed
- The sidebar search box now searches pages and settings (for example "raw", "lease time" or "doh") instead of leases, reservations and subnets, which have their own search on their pages. It only lists what the signed-in role can open.
- The About page and `sandia --version` read the version from `pyproject.toml` in a source checkout, so it follows `git pull` without waiting for `uv sync`. Restart the service to load the pulled code.
- Advanced Settings has one Service Status page for the DHCP and DNS services (status, restart, enable at boot) in place of the separate DHCP Service and DNS Service pages.
- DNS overview: the panels, the stat tiles and Health have icons, coloured like the Dashboard (sky for queries, pink for blocked, emerald for healthy).
- Version bumped to 1.6.1.

## 1.6.0

### Added
- DNS query log: the search also matches the vendor, and dropdowns for client and vendor (built from what the log holds, with query counts) and for NOERROR and REFUSED answers narrow it quickly.
- Experimental DNS > Integrations > Kea lease sync (admin only): copies Kea's lease file from the machine that runs Kea over SSH, on a schedule or on demand, so the DNS query log shows MAC addresses and vendors when Sandia runs elsewhere. Sandia generates an Ed25519 key and shows the public line for `authorized_keys` limited with `restrict,command="cat <path>"`; the host key is remembered on first use.
- A locally administered (randomized) MAC address, such as a phone's private Wi-Fi address, shows as "Private (randomized MAC)" instead of an empty vendor.
- DNS settings: Cloudflare, Quad9 and Google as one-click encrypted (DNS-over-TLS) upstream toggles, and a choice between spreading queries over all upstreams or preferring the fastest (`fast-server-permil`). Unbound sends each query to one upstream and cannot query several in parallel.
- Statistics history and the queries shown can be kept for 24 hours, 7, 30 or 90 days, and a button wipes all statistics and hides all logged queries.
- Vendors in the DNS query log, overview top clients, Leases and Devices come from the IEEE registry, which is now downloaded once in the background when missing (About > Update OUI database refreshes it).
- Fresh DNS configurations listen on all interfaces and allow all clients, and offer the AdGuard DNS filter and AdAway default lists switched off; existing DNS configurations are offered them too, and a list you remove is not offered again. Blocklists have an on/off switch (switching a never-downloaded list on downloads it first).
- Unbound DNS management, next to Kea (`/dns`, shown when `unbound` is installed or `SANDIA_DNS=1`): an overview with live counters, a history graph, top domains, blocked domains and clients, and a health check; a filterable query log with right-click block, allow, flush and device links; custom rules in AdGuard syntax (block, allow, rewrite, hosts-style); local DNS records with reverse records; RPZ blocklists that Unbound downloads itself, with their loaded state; settings for listeners, allowed clients, upstream resolvers (plain or DNS-over-TLS), DNS-over-TLS and DNS-over-HTTPS with a generated or uploaded certificate, caching and logging; a Raw DNS config page. Changes go through the same review, apply, automatic rollback and Keep/Roll back banner as DHCP changes, and DNS backups appear on the Backups page. `install.sh` now installs Unbound.
- `install.sh --with kea|unbound|both` chooses what to install (it asks if you do not say, and does not add anything without a terminal when a server is already installed). Running it again later adds the other server. All menus stay visible; a page whose server is missing says to run the installer, and the DHCP pages show a notice when Kea is missing. Which server is present is looked up for every request, so installing one later needs no Sandia restart.
- Blocklists can be disabled and enabled again. A disabled list is kept but not given to Unbound or updated.
- DNS blocklists in AdGuard filter and hosts format (for example the lists of the AdGuard hostlists registry): Sandia downloads and converts them to an RPZ zone Unbound loads from disk. The Blocklists page shows each list's name, address, rule count, last update and status, with add, edit, remove, check for updates (one or all) and an automatic update schedule (6 hours to weekly). Supports `||domain^`, `@@||domain^` exceptions and hosts lines; other lines are skipped and counted.
- DNS rewrites: a name or a wildcard (`*.example.lan`) answered with an address (A or AAAA, detected automatically) or a CNAME.
- Upstream resolvers have two fields, regular DNS and encrypted DNS. An `https://host/dns-query` or `tls://host` address is used as DNS-over-TLS to that host (Unbound cannot forward over DNS-over-HTTPS), and the addresses are checked with a TLS handshake before saving. A "Check servers" button tests each upstream from this machine without saving.
- The DNS query log shows each client's MAC address and vendor (from the leases) and can be searched by MAC. "Clear query log" and "Reset statistics" buttons.
- About 35 more Unbound options on the DNS Settings page (threads, serve-expired, DNSSEC hardening, rate limits, private address ranges, IPv4/IPv6/UDP/TCP and more); only values that differ from Unbound's defaults are written.
- A button generates a self-signed ECDSA P-384 certificate for DNS-over-TLS/HTTPS, optionally with extra names, and shows the certificate and (to administrators) the private key.
- Applying a change waits for a service that is still loading (a resolver with hundreds of thousands of blocklist rules stays "reloading" for several seconds) instead of reporting a failure.
- The apply pipeline works on a `ConfigTarget` (DHCP or DNS); DHCP behavior is unchanged.
- Plain HTTP on port 7000 (`SANDIA_HTTP_REDIRECT_PORT`, `0` disables) is redirected with a 308 to the same path on HTTPS port 7001. Port 7001 itself still speaks HTTPS only. Only used when HTTPS is on.

### Changed
- Version bumped to 1.6.0.

## 1.5.1

### Changed
- `install.sh` now asks before installing the systemd service (default yes). `--service` and `--no-service` skip the question. Declining leaves Sandia installed and explains how to run it and how to add the service later.
- `sandia --install-service` keeps a different existing `sandia.service` as `sandia.service.bak` instead of silently overwriting it, and says to re-add `Environment=` lines with `systemctl edit sandia`.
- `install.sh` stops with a message if another process already holds port 7001, and its health check now also requires the service to be active, so a leftover Sandia process can no longer make a failed install look successful.
- Version bumped to 1.5.1.

## 1.5.0

### Added
- `install.sh`: one-command install on Debian 13 (Kea, `uv`, Sandia, `/etc/kea` ownership fix and a systemd service). Safe to re-run.
- `sandia --install-service` installs, enables and starts a `sandia.service` systemd unit so Sandia starts at boot and restarts on failure.
- Startup warnings when `/etc/kea` ownership would make every config apply fail, and when Python's OpenSSL is older than 3.5 (no post-quantum key exchange).

### Changed
- The "refusing to write in /etc/kea" error now says what is wrong and shows the `chown root:_kea` / `chmod 750` fix.
- TLS 1.3 only. With OpenSSL 3.5+ browsers negotiate the hybrid post-quantum key exchange X25519MLKEM768. TLS 1.2 is no longer accepted.
- New self-signed certificates are ECDSA P-384 with SHA-384. Existing certificates are kept; delete `tls/cert.pem` and `key.pem` to regenerate.
- The generated admin password is flushed to the console so it is visible when output is redirected.
- README and INSTRUCTIONS: install section, prerequisites, first-run checklist, and notes on pasting a config from an older Kea (Kea 2.6 option and reservation differences).
- Version bumped to 1.5.0.

## 1.4.7

### Security
- Fixed SEC-2026-02: config apply, restore and rollback now run one at a time, and each validation uses its own randomly named staging file that is removed afterwards (the Review page no longer overwrites a shared staging file). The validated file itself is installed, backups are created without following symlinks, and Sandia refuses to write into a config or backup directory that is writable by group or others.
- Version bumped to 1.4.7.

## 1.4.6

### Added
- Review before apply: every configuration change (subnets, reservations, global settings, Deny client, Kea interfaces, Raw Config, backup restore) opens a Review page first. It shows the validation result, a risk level with its reasons, a plain-language summary of the effective DHCP behavior, what changes (subnets, pools and capacity, options, reservations, interfaces), the active leases that would be lost, moved or denied, pool-capacity warnings, anomalies and the diff. Nothing is written until you press Apply; a change made against a config that has since changed is refused.
- Anomaly scanner: overlapping pools, duplicate reservation IPs or MACs (now including global reservations), invalid reservations and malformed ranges across the whole configuration, each marked as introduced by the change or already present. Observations from lease data (pool exhaustion, abandoned addresses, a reserved address leased to another device) are labeled as runtime observations needing investigation. Also available on its own at Diagnostics > Configuration anomalies.
- Rollback window: for 10 minutes after an apply, operators see a banner to keep the change or roll it back to the backup taken just before it. Nothing is reverted automatically.
- AI review: "Review with AI" on the Review page and "Explain with AI" beside each anomaly (and on diagnostics findings) ask the assistant to explain and prioritize the deterministic findings. The assistant cannot add, dismiss or change findings, treats config, hostnames, leases and logs as untrusted data, and has bounded input and output.
- Version bumped to 1.4.6.

### Changed
- The Raw Config "Apply" button and backup "Restore" now lead to the Review page.
- Range checks in diagnostics cover every pool of a subnet, not only the first.
- A Deny entry no longer counts as a duplicate of the same client's reservation.

## 1.4.5

**From now on, only Kea DHCPv4 is supported.** Kea is the default backend. isc-dhcp-server still works with `SANDIA_DHCP_BACKEND=isc` so existing installs can migrate on their own schedule, but it is no longer supported and gets no new features or fixes. Where a change can't serve both, Kea's behavior wins. Migration steps are in INSTRUCTIONS.md ("Migrating from isc-dhcp-server").

### Added
- Kea DHCPv4 backend with full feature parity: subnet map, dashboard, leases, devices, reservations, search, Event Log, Wall of Shame, diagnostics, AI assistant, service control, backups and Raw Config all work against `kea-dhcp4.conf`, `kea-leases4.csv` and the Kea log.
- Every editor writes `kea-dhcp4.conf`: subnets (pools, routers/DNS/NTP and other options, lease times, PXE, interface), reservations, global settings (authoritative, lease times, domain, DNS, NTP), Deny client and Interfaces. Only the values you changed are rewritten - comments, formatting and every setting Sandia doesn't manage are kept - and each change is validated with `kea-dhcp4 -t`, backed up, applied and verified, with automatic rollback.
- Deny client uses a Kea `DROP` client class (`pkt4.mac == 0x...`); a hand-written DROP class is never touched.
- Kea control socket (`SANDIA_KEA_CONTROL_SOCKET`, default `/run/kea/kea4-ctrl-socket`): config changes are applied with `config-reload` instead of a restart, and "Delete lease record" removes the lease from Kea with `lease4-del` (needs the lease_cmds hook).
- `SANDIA_DHCP_LOG_PATH=journal` reads the service's systemd journal; it is the default for Kea, whose Debian package logs to stdout.
- `<?include?>` in `kea-dhcp4.conf` is followed by every read view.
- Subnets with several pools: every pool is drawn on the subnet map and counted in utilization and diagnostics (ISC subnets with several `range` statements too).
- Backend badge in the sidebar and on the About page.
- Version bumped to 1.4.5.

### Changed
- Default paths are now Debian's Kea ones: `/etc/kea/kea-dhcp4.conf`, `/var/lib/kea/kea-leases4.csv`, the `kea-dhcp4-server` unit and its journal. **Upgrading an ISC install: set `SANDIA_DHCP_BACKEND=isc`** (or migrate to Kea) before restarting Sandia.
- `sandia --dummy` seeds Kea demo data (`SANDIA_DHCP_BACKEND=isc sandia --dummy` for the old ISC demo).
- Diagnostics, flash messages and the AI prompt name the DHCP server generically or by backend instead of always saying "dhcpd" / "isc-dhcp-server". Client diagnostics explain that Kea logs DISCOVER, REQUEST and NAK only with debug logging.
- "Clean leases" is offered only for ISC; Kea compacts its own lease file.

## 1.4.1

### Security
- SEC-01: a real install no longer creates `admin` / `admin`. The first start generates a random admin password, prints it, and saves it to `<data dir>/initial-admin-password` (mode 0600). Dummy mode keeps `admin` / `admin`.
- SEC-02: CSRF protection. Every state-changing request must carry the per-session token, as the `csrf_token` form field or the `X-CSRF-Token` header (htmx and the AI chat send the header). The token is replaced on login.
- SEC-03: the session cookie is now `sandia_session`, HttpOnly, SameSite=Lax, and Secure whenever HTTPS is on. With `SANDIA_HTTPS=0` the default bind address is `127.0.0.1`, and binding plain HTTP to another address prints a warning.
- Version bumped to 1.4.1.

## 1.4.0

### Added
- English/Spanish language selector (EN | ES) in the top-right corner of every page, including the login page. English is the default. The choice is saved in the session immediately and, once logged in, on the account, so it follows the user to other browsers, the same as the light/dark theme.
- Full Spanish translation of the web UI: pages, menus, context menus, confirmation dialogs, flash and error messages, and the diagnostic findings. Acronyms (DHCP, IP, MAC, DNS, NTP, PXE, OUI...), config keywords, file paths and the networking terms lease, subnet, pool, host and gateway stay in English. The AI assistant replies in the selected language.
- Version bumped to 1.4.0.

## 1.3.2

### Added
- About page: a "Where the data comes from" section listing each data source, and explaining that DHCP events are parsed from the tail of the log on every request rather than stored, so their history is limited by that window and log rotation.
- The "Somehow, Another Network DHCP Is Alive." tagline on the Dashboard and under the logo in the sidebar.
- Version bumped to 1.3.2.

### Changed
- The About page now uses the full window width instead of a narrow column.

## 1.3.1

### Added
- AI assistant: a floating, draggable chat window that answers questions about the DHCP config, leases and logs using a local Ollama server. Read-only - it answers from a server-built snapshot (service status, `dhcpd.conf`, active leases, DHCP log tail) and never changes anything. Configured under Advanced Settings > AI Settings (admin only): Ollama server address and model, with a "Load models" lookup. The conversation survives page navigation.
- DHCP Event Log (`/diagnostics/events`, a Diagnostics submenu): every parsed dhcpd log line, newest first, filterable by event type and searchable by IP/MAC/hostname/message, with the Devices context menu on right-click.
- Ruff linting (`uv run ruff check .`).
- Version bumped to 1.3.1.

### Changed
- Applying any config change now restarts `isc-dhcp-server` and checks it is running. If it doesn't come back up, the previous config is restored automatically and the service restarted on it; the error says what happened. Previously every change ended with "Restart isc-dhcp-server to take effect."
- The new config is installed atomically (copied alongside, then renamed over the live file), preserving the file's permissions, so a crash mid-write can no longer leave a truncated `dhcpd.conf`.

## 1.3.0

### Added
- Light/dark mode toggle (sun/moon button in the sidebar, and on the login page before signing in). The whole app is written with literal Tailwind slate/status utility classes rather than `dark:` variants, so this is implemented by remapping those color tokens to CSS variables that swap value with an `<html class="light">` flag - no template needed a second set of classes. The choice is saved: immediately in the session (works pre-login), and for a logged-in user also on their account (`User.theme`), so it follows them to a new browser or device on next login rather than resetting to dark.
- Version bumped to 1.3.0.

## 1.2.0

### Added
- Wall of Shame (`/diagnostics/wall-of-shame`), a submenu under Diagnostics: the top 10 devices by DHCPNAK count, the top 10 by real IP-address changes (renewals of the same address don't count), and the top 10 abandoned-lease addresses (grouped by MAC only when dhcpd actually recorded one for that abandonment - otherwise shown as the bare IP, never a guessed device). Three time ranges (last 24 hours, last 7 days, all available), defaulting to 24 hours. Pure aggregation over existing leases/DHCP-log data - no scoring, no new event store. Right-click reuses the existing Devices context menu; device/IP names link into the existing Device 360 and subnet map views.
- Version bumped to 1.2.0.

### Changed
- "Diagnostics" in the sidebar is now a collapsible submenu (Overview, Wall of Shame), matching the pattern already used for Advanced Settings.

## 1.1.2

### Changed
- "Global Settings" renamed to "Advanced Settings" in the sidebar, and now groups Raw Config, Service, and Backups underneath it as a collapsible submenu (auto-expanded when one of those pages is active). No route/URL changes.
- Version bumped to 1.1.2.

## 1.1.1

### Added
- Sortable Leases and Devices tables: click a column header to sort by it (ascending, then descending, then back to the default), with an arrow indicating the active column and direction. Respected by CSV export. Numeric columns (IP address) sort numerically, not lexically.

### Changed
- Page content now scales to the actual browser window width instead of being capped at a fixed 1024px, so wide tables (Devices, Leases, Audit) get the room they need instead of squeezing into a narrow column.
- The version number shown under the logo in the sidebar was removed (redundant with the About page, which already shows it plus uptime and runtime versions).
- Version bumped to 1.1.1.

## 1.1.0

### Added
- Devices (`/devices`): a device-centric workspace correlating reservations, current leases, historical lease records, and DHCP log activity into one row per MAC address - the primary identity for a device, not its current IP. Search, filter (status/reservation/lease/subnet/vendor), sort, CSV export, bulk-select, and a right-click context menu, reusing the existing search/filter/context-menu patterns rather than parallel implementations.
- Device 360 (`/devices/<mac>`): identity, current network state, reservation, full lease history (every IP a MAC has held, oldest to newest), DHCP activity timeline (from the same DHCP log diagnostics already reads), an embedded diagnostics summary linking to the full report, and related-object links (subnet map, leases, reservations) - no dead ends between SVG, device, IP, lease, subnet, pool, and diagnostics.
- "Lease IP": a device-scoped pre-action page showing the device's context, the target subnet's pool utilization, and a deterministically-suggested next free address (lowest free address in the pool) before handing off to the existing reservation form - never silently overwrites an existing reservation or a conflicting lease.
- "Delete lease record" / bulk "Delete lease records for selected": removes Sandia's copy of a device's current lease block(s) from the leases file, backed up first - the same safe file-surgery pattern as "Clean leases". This does not live-revoke a lease (there is no OMAPI/protocol channel to dhcpd in this app); if the device is still active, dhcpd will write a new record on its next renewal, and the confirmation dialog says so.
- "Open device"/"Diagnose device" wired into every existing context menu that identifies a MAC (leases, subnet map cells, reservations), the Dashboard (device count and device-problem count tiles), and global search (a "Search devices" shortcut).
- Version bumped to 1.1.0.

### Changed
- Right-click menu wording standardized to "Diagnose device" everywhere a client/lease/IP can be diagnosed (previously "Diagnose client" in some menus), matching the device-centric model.

## 1.0.9

### Added
- Diagnostics: deterministic, evidence-based health checks for the server, a subnet/pool, and a client (`/diagnostics`, `/diagnostics/server`, `/diagnostics/client`, `/subnets/<key>/diagnose`). Every result reports status (Healthy/Warning/Critical/Unknown), problem, root cause, confidence (Confirmed/Strong/Possible/Unknown), evidence, impact, and navigable next actions - never a guess presented as fact.
- Client diagnostics ("why didn't this client get an IP?") reconstructs the DHCP flow (Client -> DHCP activity -> Subnet -> Reservation -> Pool -> Address availability -> DHCP response -> Lease) from parsed config/leases and, where available, the DHCP log (`SANDIA_DHCP_LOG_PATH`, default `/var/log/syslog`) - correlating pool exhaustion, DHCPNAK/DHCPDECLINE, reservation/IP conflicts, and interface-tag mismatches into a single root cause rather than listing every symptom separately.
- Subnet/pool diagnostics detect exhaustion, high utilization, abandoned leases, duplicate/invalid reservations, overlapping or malformed pool ranges, and interface-tag mismatches.
- "Diagnose" actions added to the existing right-click context menus (leases, subnet map cells, and a new one on the Reservations list) and as buttons on the Subnets list, subnet map, and Service pages - reusing the same context-menu mechanism throughout, not a second implementation. Launching from a menu always carries the object's MAC/IP/hostname along, so the admin never re-enters it.
- Version bumped to 1.0.9.

## 1.0.8

### Added
- Subnet map (`/subnets/<key>/map`): an SVG grid, one cell per address in the subnet's pool range, color-coded free/leased/reserved/reserved+leased/denied, with a right-click context menu per address (reserve, edit reservation, deny/undeny, copy IP/MAC) and a client-side search box that highlights matching cells. Linked from the Subnets list and the Dashboard. Pools over 1024 addresses fall back to the existing utilization bar instead of rendering individually (see `docs/DECISIONS.md`).
- Reservations whose fixed address falls outside their subnet's pool range are now listed on that subnet's map page.
- Version bumped to 1.0.8.

### Changed
- The floating right-click context-menu mechanism (previously Leases-page-only) is now shared (`base.html`) so other pages can use it; the Leases page continues to work exactly as before.

## 1.0.7

### Added
- Leases page: a state filter (Active/Free/Expired/Released/Abandoned/Backup/Reset/All), defaulting to **Active** since the leases file accumulates stale history dhcpd never removes. Combines with the existing search box; respected by CSV export.
- Reservations page: a subnet filter (All subnets/Global/a specific subnet). Respected by CSV export.
- Version bumped to 1.0.7.

## 1.0.6

### Fixed
- Config validation failed with a permission error even when running as root. Root cause: the `dhcpd -t` staging file lived under `SANDIA_DATA_DIR`, outside the AppArmor profile Debian/Ubuntu ship for `dhcpd` (`/etc/apparmor.d/usr.sbin.dhcpd`), which only allows reading `/etc/dhcp/**`. AppArmor is MAC, independent of Unix permissions - root doesn't bypass it. Fix: `staging_path` is now always a sibling of `dhcpd_conf_path`, inside `/etc/dhcp/`.

### Changed
- Error toasts (e.g. failed validation) now stay open until dismissed, render wider in monospace, and have a Copy button. Success toasts unchanged.
- "About" is now a sidebar nav entry, not just the version-number link.
- Version bumped to 1.0.6.

## 1.0.5

### Added
- Optional local cache of the full IEEE OUI (MAC vendor) registry, refreshed on demand from the About page. Runs in a background thread (never blocks), falls back to the built-in list on failure. Shows fetched-at timestamp and entry count as its "version".
- Version bumped to 1.0.5.

## 1.0.4

### Added
- Subnet interface tagging (`# interface: eth2` comment, organizational only - dhcpd has no real per-subnet interface directive).
- "Clean leases" bulk action: compacts superseded lease history, backs up first.
- Reservation "Details" panel: vendor, device type, OS guess, active lease status.
- Interfaces page (`/interfaces`) to manage the real `INTERFACESv4` setting in `/etc/default/isc-dhcp-server`, with a mismatch check against subnet interface tags.
- Version bumped to 1.0.4.

### Changed
- **Security-relevant:** bootstrap admin is now always `admin`/`admin` in real mode too (previously random). Change it before exposing the app beyond localhost.

## 1.0.3

### Added
- Toast notifications for config-change results, replacing inline banners.
- Extended per-client/per-subnet DHCP options (hostname, PXE boot, lease-time overrides, free-form extra options).
- Auto-assigned device icons on reservations (printer, phone, laptop, etc.), inferred from hostname/MAC vendor.
- Bulk reservation delete.
- Global search (IP/MAC/hostname) across reservations, leases, and subnets.
- "Edit reservation" link directly from an already-reserved lease's context menu.
- Default port changed to `7001` (was `8443`).
- Modern visual redesign: logo, gradient accents, Inter typeface, hand-authored SVG icon set.
- Watermelon branding (pink/green palette, watermelon-slice logo).
- MAC vendor (OUI) lookup for leases/reservations, 40+ vendors, offline.
- CSV export for Leases and Reservations.
- Reservations page search (name/MAC/IP).
- Config diff preview before applying raw config edits.
- Color-coded subnet utilization bars and a dashboard "at risk" count.
- Login rate-limiting: 5 failed attempts locks a username out for 5 minutes.
- About page (`/about`): version, uptime, runtime versions, key config paths.
- Dummy mode bootstraps a fixed `admin`/`admin` login instead of a random password.
- Self-service password change (`/account/password`), any role.
- `sandia --set-password USERNAME` CLI flag.

### Removed
- Sudoers grant, privileged apply helper, service account, systemd unit (`deploy/`) - standalone script now; run with `sudo` when real access is needed.

### Changed
- Renamed project/app from "dhcpweb" to **Sandia** (`SANDIA_*` env vars, `/var/lib/sandia` paths).
- Dummy mode also available as `sandia --dummy`.
- Added `sandia --version`.

### Fixed
- Raw `PermissionError` traceback on startup replaced with a clear message and fix options (`--dummy`, custom `SANDIA_DATA_DIR`, or `sudo`).
- Dummy mode now defaults its own data directory to `~/.local/share/sandia-dummy` instead of still requiring `SANDIA_DATA_DIR`.
- That fallback now applies regardless of how dummy mode was enabled (CLI flag, env var, or direct `Settings(dummy_data=True)`).
- A missing binary (`dhcpd`, `systemctl`) no longer raises an unhandled `FileNotFoundError` ("Internal Server Error"); reported as a normal command failure instead.

## 0.1.0 - initial release

### Added
- `dhcpd.conf` parser/serializer: ordering-preserving, understands `subnet`/`host`/`group`/top-level parameters, round-trips everything else untouched.
- `dhcpd.leases` parser (later blocks supersede earlier ones for the same IP).
- Web UI (FastAPI + Jinja2 + HTMX + Tailwind): dashboard, global settings, subnet CRUD, reservation CRUD, lease browser with reserve/deny from a lease, raw config editor with validation, service control, timestamped backups with restore, RBAC user management, audit log.
- Config-apply pipeline: stage -> validate (`dhcpd -t`) -> backup -> install, via a sudoers-scoped root helper.
- Self-signed HTTPS by default (EC P-256 cert), disable with `SANDIA_HTTPS=0`.
- Binds to `0.0.0.0` by default.
- Dummy-data mode: synthetic config/leases, fully sandboxed, no root needed.
- `deploy/` systemd install artifacts (sudoers file, helper script, unit, README).
- Test suite covering parser round-trip, leases parser, apply pipeline, TLS, dummy mode, and the full HTTP route layer.
