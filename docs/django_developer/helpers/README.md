# Helpers — Django Developer Reference

Helpers live in `mojo/helpers/`. Import directly — no registration required.

- [objict](objict.md) — Attribute-access dict used throughout the framework (`request.DATA`, metadata, etc.)
- [logit](logit.md) — Structured logging
- [dates](dates.md) — Timezone-aware datetime utilities
- [settings](settings.md) — Settings access with defaults
- [settings reference](settings_reference.md) — Framework-recognized setting keys (names only)
- [content_guard](content_guard.md) — Content moderation for usernames and text
- [crypto](crypto.md) — Encryption, hashing, signing
- [request](request.md) — Request parsing and client info
- [safe_fetch](safe_fetch.md) — SSRF-safe outbound fetch for caller-supplied URLs
- [response](response.md) — JSON response helpers
- [llm](llm.md) — Provider-neutral LLM facade and mandatory safety policy
- [location](location.md) — USPS-preferred address validation with one-way Google fallback, plus autocomplete and place details
- [redis](redis.md) — Redis client and caching
- [async_db](async_db.md) — Connection boundary for ORM work on threads and executors outside the request cycle
- [other](other.md) — stats, qrcode, filetypes, domain, geoip, sysinfo, urls
- declared_defaults — defaults an app declares in `ready()` and a reader applies when nothing is stored; see [Metrics permissions](../metrics/permissions.md#declared-defaults)
