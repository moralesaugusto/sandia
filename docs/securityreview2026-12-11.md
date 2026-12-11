# Sandia Security Review — 2026-12-11

**Reviewed by:** OpenAI GPT-5 (Codex)
**Repository state:** `beta`, commit `0df59cb` (`pyproject.toml` version `1.6.2`)

## Scope and method

This is a repository-level static security assessment of the current working
tree. It covers the controls and boundaries introduced since the previous
review, including DHCP and Unbound configuration workflows, authentication,
authorization, sessions, CSRF, browser responses, AI and other outbound HTTP
connections, SSH lease synchronization, TLS and Let's Encrypt, certificate
storage, subprocesses, file permissions, backups, logs, and DNS data handling.
The prior reviews in `docs/` were used as a baseline.

The review inspected Python source, templates, tests, configuration, lockfile
metadata, and deployment instructions. It did not include a deployed
penetration test, host/service-account or reverse-proxy review, production
secret review, dependency vulnerability database scan, or live network-egress
test.

`pytest` was not installed directly. The full suite was started with a writable
temporary `uv` cache but produced only two test dots and did not complete; it
was stopped after approximately 50 seconds. A targeted run of the security-
relevant test files also timed out after 30 seconds without a result. No test
pass/fail conclusion is claimed.

## Executive summary

The current tree has meaningful security controls: Argon2 password hashing,
centralized role checks, global CSRF validation, hardened session-cookie
settings, random real-install bootstrap credentials, argument-separated
subprocesses, per-operation configuration locking, random staging files, stale
change detection, review tokens, rollback checks, bounded blocklist and SSH
lease downloads, and validation before configuration installation.

The application is still **not ready for direct exposure to an untrusted
network**. The highest-risk boundary remains administrator-controlled Ollama
connections, which can reach arbitrary HTTP/HTTPS destinations and receive
sensitive DHCP data. The new DNS blocklist feature adds a second server-side
fetch boundary with redirect following and no destination policy. Sensitive
state-file permissions, bootstrap-password lifecycle, browser security
headers, login throttling, and AI request limits remain incomplete.

## Findings by risk

### High

#### SEC-2026-01 — Administrator-controlled Ollama URL enables SSRF and data export

**Impact:** An administrator, or an attacker who obtains an administrator
session, can configure Sandia to connect to internal services, link-local or
cloud-metadata endpoints, or attacker-controlled infrastructure. Chat requests
send DHCP configuration, lease metadata, service status, and recent DHCP logs
to the selected endpoint. Model discovery also causes a server-side request.

**Evidence:** `src/sandia/ai.py:66-81` validates only HTTP/HTTPS, hostname, and
port. `src/sandia/ai.py:84-88,156-175` performs requests without an address
policy, redirect restriction, destination revalidation, or DNS-rebinding
protection. The data snapshot is assembled in `src/sandia/ai.py:101-132`.

**Recommendation:** Prefer loopback or an explicit Ollama allowlist. Resolve
and validate every destination immediately before connecting; reject private,
loopback, link-local, multicast, and cloud-metadata ranges unless explicitly
allowed. Disable redirects or revalidate every redirect destination, protect
against DNS rebinding, bound response sizes, and disclose the data-export
boundary in the UI. Add SSRF and redirect regression tests.

#### SEC-2026-02 — DNS blocklist URLs create an additional SSRF and redirect boundary

**Impact:** An operator can configure a blocklist URL that causes Sandia to
make server-side HTTP requests to internal or attacker-controlled destinations.
Redirects are followed, so the final destination is not constrained by the
entered URL. This can probe internal services or reach metadata endpoints from
the Sandia host. The downloaded response is parsed and persisted as an RPZ
zone, so malicious content can also affect DNS behavior after the configuration
is applied.

**Evidence:** `src/sandia/dns/lists.py:130-134` accepts any syntactically valid
HTTP/HTTPS URL. `src/sandia/dns/lists.py:141-155` uses
`follow_redirects=True` and has no IP-range or redirect destination policy.
The endpoint is operator-accessible at `src/sandia/routers/dns.py:697-742` and
`:793-828`.

**Recommendation:** Apply the same outbound destination policy used for all
server-side fetches. Resolve and validate each connection and redirect, or
use an explicit source allowlist. Consider requiring HTTPS for non-local
sources, validate content before activation, and make the egress/data boundary
clear to operators.

### Medium

#### SEC-2026-03 — Security-sensitive state files rely on ambient permissions and predictable temporary names

**Impact:** Pending configurations, rollback metadata, lease-sync settings and
copied leases contain network inventory and operational state. Their effective
permissions depend partly on the process umask, and several writers use fixed
`.tmp` paths. A local user able to read the data directory can disclose this
information; a local user able to modify it can interfere with review, rollback,
or synchronization. Concurrent writers can overwrite one another.

**Evidence:** Pending changes use ordinary `write_text()` in
`src/sandia/pending_changes.py:55-78`; rollback metadata does the same in
`src/sandia/rollback_window.py:41-48`; lease-sync configuration uses
`src/sandia/dns/leasesync.py:68-70,183-190`; and blocklist state/zone writers
use fixed temporary names in `src/sandia/dns/lists.py:110-115,160-166`.

**Recommendation:** Create sensitive files with explicit restrictive modes,
exclusive creation, atomic replacement, symlink rejection, and ownership/mode
checks on parent directories. Use unique per-operation temporary files or a
lock for every writer. Apply this consistently to pending changes, rollback
records, lease-sync state, blocklist state, backups, logs, and the database.

#### SEC-2026-04 — No explicit browser security headers or Content Security Policy

**Impact:** Authenticated browser sessions have less defense in depth against
clickjacking, MIME confusion, unsafe future template changes, and compromised
third-party assets.

**Evidence:** `src/sandia/templates/base.html:8-39` loads Google Fonts,
Tailwind, and HTMX from third-party CDNs and includes inline scripts. No
application-wide implementation of CSP, frame protection, MIME-sniffing
protection, referrer policy, or permissions policy was identified.

**Recommendation:** Add deliberate response headers including CSP with
`frame-ancestors 'none'`, `X-Content-Type-Options: nosniff`, a restrictive
`Referrer-Policy`, and an appropriate `Permissions-Policy`. Self-host assets or
pin them with SRI. Replace inline scripts with nonces, hashes, or external
files as CSP is tightened. Add response-header tests.

#### SEC-2026-05 — Initial administrator password remains valid and is printed to logs

**Impact:** During bootstrap, anyone with access to service logs or the data
directory can authenticate as administrator. The generated password remains
valid until the operator changes it manually and deletes the artifact.

**Evidence:** `src/sandia/main.py:74-93` writes the password to a `0600` file,
prints it to stdout, and gives manual deletion instructions. There is no forced
first-login change or automatic invalidation after rotation. Dummy mode
intentionally retains `admin/admin` at `src/sandia/main.py:78-89`.

**Recommendation:** Mark the account as requiring a password change, force
rotation on first login, and remove or invalidate the bootstrap artifact after
successful rotation. Avoid printing the credential into long-lived logs.
Verify data-directory ownership and modes, and keep dummy mode loopback-only
or require an explicit unsafe-exposure override.

#### SEC-2026-06 — Login throttling is process-local, username-only, and lockout-prone

**Impact:** Restarting the process or using multiple workers bypasses the
limiter. Five failed attempts for a known username lock that account for five
minutes, allowing denial of access. The in-memory map has no explicit global
bound.

**Evidence:** `src/sandia/rate_limit.py:14-39` stores failures in an
unbounded process-local dictionary keyed by username. The authentication route
applies the account lock without source-IP controls.

**Recommendation:** Add bounded per-IP and per-account controls, preferably in
a shared store or reverse proxy. Use progressive backoff rather than a simple
account-wide lockout, cap memory, and alert on repeated failures while keeping
generic authentication errors.

#### SEC-2026-07 — AI request and streaming resource limits remain incomplete

**Impact:** A client can submit a large JSON request body and message list
before application-level history truncation. The server can hold an upstream
stream for up to five minutes, with no visible per-user concurrency limit or
hard streamed-response byte limit. Malformed streamed JSON can also terminate
the request unexpectedly.

**Evidence:** `src/sandia/routers/ai.py` accepts an unconstrained messages list;
`src/sandia/ai.py:135-145` truncates only after parsing; and
`src/sandia/ai.py:148-175` uses a 300-second read timeout without a response
byte/concurrency limit.

**Recommendation:** Enforce request-body, message-count, per-message, and
total-byte limits at validation time. Bound output bytes/tokens and duration,
add per-user concurrency/rate limits, cancel upstream work when the client
disconnects, and handle malformed or oversized streamed responses safely.

#### SEC-2026-08 — OUI refresh has no response-size limit

**Impact:** The background OUI refresh reads the complete remote response into
memory. A compromised or unavailable upstream can cause excessive memory use
or delay the refresh thread.

**Evidence:** `src/sandia/oui_cache.py:106-122` calls `urlopen()` and then
`response.read()` without checking `Content-Length` or enforcing a streaming
maximum.

**Recommendation:** Read incrementally with a strict maximum size, reject
oversized responses before parsing, retain the last known-good cache, and add
a regression test for an oversized response.

### Low / operational risk

#### SEC-2026-09 — Certificate and remote-state replacement is not uniformly atomic or symlink-hardened

**Impact:** Certificate installation writes the public certificate and private
key directly to their final paths, while several JSON/state writers replace
predictable paths. In a deployment with weak directory ownership, a local
attacker could cause partial updates, denial of service, or file substitution.

**Evidence:** `src/sandia/dns/certs.py:80-93` writes the certificate directly
and opens the key directly. The Let's Encrypt deployment copies certificate
trees and writes marker/config state in `src/sandia/letsencrypt.py:80-93,352-370`.

**Recommendation:** Use secure temporary files in the destination directory,
fsync where appropriate, atomic replacement, symlink checks, and ownership/mode
verification. Keep private keys at `0600` unless a narrowly required service
group needs access.

#### SEC-2026-10 — Retention and access controls for network telemetry remain under-specified

**Impact:** Audit entries, DNS query history, DHCP logs, backups, leases, AI
context, and configuration proposals may expose usernames, source IPs,
hostnames, client identities, and network policy. Unbounded or poorly
controlled retention increases disclosure and disk-exhaustion risk.

**Evidence:** Audit details are stored in `src/sandia/audit.py`; DNS statistics
and query-log retention are managed in `src/sandia/dns/stats.py` and
`src/sandia/dns/retention.py`; backups are created in
`src/sandia/dhcpd/apply.py:180-200`.

**Recommendation:** Define retention and rotation for every data class, redact
unnecessary fields, bound audit detail, enforce file/database permissions,
monitor disk space, and document that backups and AI context contain sensitive
network information.

## Positive controls and resolved prior findings

- Passwords use Argon2 hashing (`src/sandia/security.py`).
- Privileged routes use centralized role dependencies.
- Unsafe requests require a per-session CSRF token through the app-wide
  dependency; the token rotates after login.
- Session cookies have an explicit name, `SameSite=Lax`, and `Secure` when
  HTTPS is enabled.
- Real installs generate random bootstrap credentials.
- Subprocesses use argument-separated execution rather than shell
  interpolation.
- Configuration apply now uses `config_lock`, random exclusive staging files,
  directory ownership checks, and installs the exact file that was validated
  (`src/sandia/dhcpd/apply.py:50-177`).
- Review tokens are random, expire, and are bound to their creating user.
- Stale live-configuration hashes prevent applying an outdated proposal.
- Rollback checks the current installed hash and is serialized with apply.
- SSH lease synchronization bounds output to 32 MB and uses argument-separated
  SSH execution with a per-integration known-hosts file.
- Blocklist downloads bound response bodies to 64 MB.
- Jinja autoescaping is enabled and AI output is inserted with `textContent`,
  not treated as HTML.

## Prioritized remediation

### Immediate — before network exposure

- [ ] Restrict all server-side outbound destinations, including Ollama and DNS
      blocklists; block sensitive address ranges and redirects.
- [ ] Add security headers/CSP and self-host or integrity-pin browser assets.
- [ ] Secure pending, rollback, lease-sync, blocklist, backup, and certificate
      state files with explicit modes, locking, atomic writes, and symlink checks.
- [ ] Require first-login password rotation and invalidate the bootstrap secret.

### Next — before production use

- [ ] Enforce AI request/output size, timeout, concurrency, and per-user limits.
- [ ] Replace username-only login throttling with bounded per-IP/per-account
      controls.
- [ ] Bound OUI response size and add tests for all outbound fetch policies.
- [ ] Define retention, redaction, permissions, and disk monitoring for logs,
      queries, audit records, leases, backups, and AI context.

### Ongoing assurance

- [ ] Diagnose and fix the test-suite timeout, then run the complete suite to
      completion.
- [ ] Add dependency vulnerability scanning and runtime-asset integrity checks
      to CI.
- [ ] Document reverse-proxy/TLS settings, firewall exposure, service-account
      permissions, privileged helper policy, egress policy, backups, and logs.
- [ ] Perform an authenticated penetration test against a representative
      deployment.

## Overall risk rating

**High before remediation.** The apply workflow and earlier CSRF/session issues
are materially improved, but unrestricted administrator/operator-controlled
outbound requests and sensitive privileged state remain capable of significant
confidentiality, integrity, and availability impact. Deploy only behind a
trusted network boundary with least-privilege host permissions and controlled
egress until the immediate items are addressed.
