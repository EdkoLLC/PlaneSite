# PlaneSite imagery relay

A Cloudflare Worker that gives every PlaneSite install Esri World Imagery through Edko's one
ArcGIS Location Platform account, with one shared monthly tile count capped below Esri's free
allowance (2,000,000 basemap tiles a month), so there is never a charge.

- `worker.js`: the relay. `GET /v1/block` serves up to 36 tiles per request and counts them first;
  `GET /v1/status` gives this month's count and the cap.
- `POST /v1/feedback`: suggestions from PlaneSite's **Feedback** button, with up to 8 attached files (12 MB in all; screenshots, the project's diagnostics). Each message is kept in the D1
  table `feedback` (made on first use) and emailed through the `MAIL` binding when it is set up.
  At most 6 an hour from one address and 200 a day in all.
- `schema.sql`: the D1 tables (monthly count, feedback).
- `wrangler.toml`: the Worker's settings. `CAP` is the monthly cap (1,900,000).

The Esri key is a Worker secret (`ESRI_KEY`), set in the Cloudflare dashboard or with
`wrangler secret put ESRI_KEY`. It is never in this repository.

PlaneSite finds the relay through `updates/services.json` (`esri_relay`), so the address can change
without a new PlaneSite release.

## Feedback email (set up 2026-12-05)

- **Email Routing** is on for `himmeluav.com` (Cloudflare added its MX, SPF and DKIM records), and
  the destination address is verified under **Email Routing → Destination addresses**.
- Worker variables (dashboard): `MAIL_FROM` = `feedback@himmeluav.com`, `MAIL_TO` = the destination
  (kept out of this public repository).
- Worker binding: **Email Service**, name `MAIL`.
- To send feedback somewhere else: add and verify the new address under Destination addresses, then
  change `MAIL_TO`.

Every message is also kept in D1 (`SELECT * FROM feedback ORDER BY ts DESC` in the D1 console).
