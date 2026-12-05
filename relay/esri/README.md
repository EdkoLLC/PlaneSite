# PlaneSite imagery relay

A Cloudflare Worker that gives every PlaneSite install Esri World Imagery through Edko's one
ArcGIS Location Platform account, with one shared monthly tile count capped below Esri's free
allowance (2,000,000 basemap tiles a month), so there is never a charge.

- `worker.js`: the relay. `GET /v1/block` serves up to 36 tiles per request and counts them first;
  `GET /v1/status` gives this month's count and the cap.
- `schema.sql`: the D1 table holding the monthly count.
- `wrangler.toml`: the Worker's settings. `CAP` is the monthly cap (1,900,000).

The Esri key is a Worker secret (`ESRI_KEY`), set in the Cloudflare dashboard or with
`wrangler secret put ESRI_KEY`. It is never in this repository.

PlaneSite finds the relay through `updates/services.json` (`esri_relay`), so the address can change
without a new PlaneSite release.
