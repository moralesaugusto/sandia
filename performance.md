# Performance findings (2026-12-11)

Why a click takes a moment before the page shows. Measured with curl
(server time) and a real browser (Playwright, navigation timing), median of
three loads per page.

## Dev box (192.168.1.233, Debian 13, Unbound with ~209,000 blocked names)

| Page | Server | Browser after the HTML | Ready |
|---|---|---|---|
| Settings | 7 ms | 141 ms | 151 ms |
| Leases | 8 ms | 123 ms | 133 ms |
| Devices | 24 ms | 157 ms | 186 ms |
| Service Status | 46 ms | 107 ms | 156 ms |
| Wall of Shame | 100 ms | 152 ms | 257 ms |
| DNS overview | 119 ms | 126 ms | 249 ms |
| Query log (293 KB) | 91 ms | 245 ms | 340 ms |
| Dashboard | 161 ms | 116 ms | 286 ms |

`/dns/health`, which fills the Health panel of the DNS overview, took 3.37 s
on every call, so that panel appeared about 4.2 s after the click.

A Leases request made while `/dns/health` or three query-log loads were
running still answered in 16-19 ms: slow requests did not hold up others at
this traffic level.

`chocolate` (192.168.1.3): the login page answers in 9-17 ms. The other pages
were not measured (no login was available).

## Causes

1. **The DNS health check re-validated the whole config on every view.**
   `unbound-checkconf` parses every blocklist; with ~209,000 names that is
   seconds of CPU per view, in every open tab.
2. **Tailwind builds its CSS in the browser on every page load.** The page
   loads `cdn.tailwindcss.com`, which scans the page and generates the styles
   each time; Tailwind warns about this in the console. Blocking it cut the
   browser time from 123 to 74 ms (Leases), 116 to 83 ms (Dashboard) and 245 to
   144 ms (Query log). In dummy mode on a workstation the saving was 100-190 ms.
3. **Every click is a full page load.** The browser parses the page header and
   reruns every script each time; that is the remaining ~60-80 ms. htmx and
   Google Fonts made no measurable difference.
4. **Journal-reading pages parse the log on every request.** Dashboard, DNS
   overview, query log and Wall of Shame run `journalctl` (up to 20,000 DHCP and
   60,000 Unbound lines) and parse the result. At the dev box's volume this is
   90-160 ms. Parsing 60,000 Unbound lines alone took about 0.8 s on a
   workstation, so a busy resolver makes these pages slower.

## Ideas

1. **Reuse the config check while nothing changed.** Done: the verdict of
   `unbound-checkconf` is kept until a file it reads changes (Unbound's config
   tree, the blocklist zones, the checker binary) and is re-run at least every
   30 minutes. The first view after a change still runs it.
2. **Build the Tailwind CSS once** with the standalone Tailwind CLI into a
   static file: saves 40-190 ms on every page, removes the console warning and
   lets Sandia work without internet.
3. **Reuse parsed logs for 10-30 seconds**, or read only new lines with
   `journalctl --cursor`, if a busy resolver makes the journal pages slow.
4. **Swap only the page content on menu clicks** (htmx `hx-boost`) to save the
   remaining 60-80 ms; riskier for the inline scripts and context menus.
