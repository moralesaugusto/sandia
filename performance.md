# Performance

## Summary of the gains (2026-12-11, Claude Opus 5.5)

Three changes, all in 1.6.3. "Before" and "after" were measured on the same
machine with the same data; the production box (chocolate) has not been
re-measured on the new code yet, so its column is an estimate from its own
before-numbers.

| What | Before | After | Where measured |
|---|---|---|---|
| Browser work per click (after the HTML arrives) | 137-333 ms | 27-51 ms | dummy mode, workstation |
| Opening a DNS-log page again within 15 s | 0.92-0.94 s | 0.04-0.10 s | dummy mode, 60,000-line log |
| A fast page while a DNS-log page is loading | 0.76 s | 0.24 s | dummy mode, 60,000-line log |
| DNS Health panel, config unchanged | 3.4 s | config check skipped | dev box before; tests after |

Expected on chocolate: ordinary pages from about 165-233 ms to about 75-120 ms
(server time plus the 66 ms browser time measured there without the Tailwind
CDN); dashboard, DNS overview, query log and Wall of Shame from about 1.7-1.9 s
to well under 0.5 s when another of them was opened in the last 15 s. The first
DNS-log page after 15 s still reads the log (about 1.5 s there), but no longer
holds up the other pages for the whole read.

Why each change helps:

1. **Tailwind CSS built once instead of in every page load.** The Tailwind CDN
   script read the whole page and generated its CSS on every click; that was
   most of the browser time. The CSS is now a 32 KB static file the browser
   caches, built by `scripts/build-css.sh`. htmx is served by Sandia as well, so
   the browser no longer needs internet. Computed styles matched the CDN version
   on 33 pages.
2. **One read of the DNS log shared for 15 seconds.** Four pages each ran
   `journalctl` and parsed up to 60,000 lines on every request (about 1.5 s with
   ~25,000 queries on chocolate). Now the first one reads it and the others
   reuse the result; concurrent requests wait for that single read. The cost:
   DNS numbers can be up to 15 s old.
3. **The log is read in a worker thread.** The read used to run inside the
   server's request loop, stopping every other request until it finished
   (Leases took 0.67-1.29 s instead of 15 ms on chocolate). Parsing is Python
   code and still shares the interpreter, so other requests slow down a little
   during a fresh read instead of waiting for all of it.
4. **DNS Health keeps its `unbound-checkconf` result** until a file it reads
   changes, or for 30 minutes. With ~209,000 blocked names the check took
   3.4 s on every view of the DNS overview; the first view after a change still
   runs it.

Not done: swapping only the page content on menu clicks (`hx-boost`, the
remaining full-page reload cost) and fixing the opacity classes such as
`hover:bg-slate-800/60` that have never had any effect.

## Findings before the changes

Why a click takes a moment before the page shows. Measured with curl
(server time) and a real browser (Playwright, navigation timing), median of
three loads per page.

### Dev box (192.168.1.233, Debian 13, Unbound with ~209,000 blocked names)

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

### chocolate (192.168.1.3, production, 24,604 queries in the log window)

| Page | Server | Browser after the HTML | Ready |
|---|---|---|---|
| Leases | 7 ms | 153 ms | 165 ms |
| About | 17 ms | 153 ms | 174 ms |
| Service Status | 54 ms | 131 ms | 188 ms |
| Devices | 37 ms | 193 ms | 233 ms |
| Dashboard | 1558 ms | 156 ms | 1719 ms |
| Wall of Shame | 1534 ms | 227 ms | 1766 ms |
| Query log | 1519 ms | 375 ms | 1900 ms |
| DNS overview | 1669 ms | 266 ms | 1939 ms |

- The four pages that read the Unbound journal take about 1.5 s on the server;
  the query log takes 0.73 s for the last hour and 1.47 s for 24 hours, so the
  time grows with the log window.
- `/dns/health` answered in 40 ms (its config check is fast here or was reused).
- The DHCP Event Log reads the Kea journal (429 KB page) in 45-56 ms.
- Without Tailwind the browser time drops from about 153 to 66 ms.
- A slow page holds up everyone: Leases (normally 15 ms) took 0.67-1.29 s while
  query-log pages were loading. The journal is read and parsed synchronously
  inside async request handlers, which blocks the server's event loop. The dev
  box did not show this because its log is small.

### Causes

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

### Ideas

1. **Reuse the config check while nothing changed.** Done: the verdict of
   `unbound-checkconf` is kept until a file it reads changes (Unbound's config
   tree, the blocklist zones, the checker binary) and is re-run at least every
   30 minutes. The first view after a change still runs it.
2. **Build the Tailwind CSS once.** Done: `scripts/build-css.sh` builds
   `src/sandia/static/app.css` (32 KB) with the pinned standalone Tailwind CLI
   3.4.17, the version the CDN served; htmx 2.0.4 is served from `static/` too.
   Computed styles matched the CDN version on all 33 pages checked (desktop and
   phone widths). Browser time after the HTML in dummy mode went from 137-333 ms
   to 27-51 ms.
3. **Stop re-reading the Unbound journal on every request.** Done: the four
   pages share one read of the log for 15 seconds (concurrent requests wait for
   that one read), and they read and parse it in a worker thread with
   `asyncio.to_thread`. A closed range in the past is still asked of the
   journal directly. Measured in dummy mode with a 60,000-line log: repeat
   views went from 0.92-0.94 s to 0.04-0.10 s, and a Leases request made during
   a fresh read waited 0.24 s instead of 0.76 s (parsing is Python code, so the
   worker thread still shares the interpreter with the server).
4. **Swap only the page content on menu clicks** (htmx `hx-boost`) to save the
   remaining 60-80 ms; riskier for the inline scripts and context menus.
