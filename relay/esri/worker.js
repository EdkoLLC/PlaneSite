// PlaneSite imagery relay (Cloudflare Worker)
//
// Every PlaneSite install gets Esri World Imagery through Edko's one ArcGIS Location Platform
// account without a key of its own. The key stays here as a secret (ESRI_KEY). All installs share
// one monthly tile count in D1, and the relay refuses to go past CAP, so Esri's free allowance
// (2,000,000 basemap tiles a month) is never exceeded and there's never a charge.
//
// GET /v1/block?z=..&r0=..&r1=..&c0=..&c1=..   tiles rows r0..r1, columns c0..c1 at zoom z
//     (at most 36). Counted before Esri is asked. Answer: 4-byte big-endian header length, a JSON
//     header {tiles: [{row, col, status, type, len}], used, cap, month}, then the tile bytes in order.
//     429 {"over": true, ...} when this month's cap would be passed.
// GET /v1/status   {month, used, cap}

const ESRI = "https://ibasemaps-api.arcgis.com/arcgis/rest/services/World_Imagery/MapServer/tile";
const MAX_TILES = 36;

const month = () => new Date().toISOString().slice(0, 7);          // UTC calendar month

function json(obj, status = 200) {
  return new Response(JSON.stringify(obj), {
    status, headers: { "Content-Type": "application/json", "Cache-Control": "no-store" } });
}

async function usage(env) {
  const m = month();
  const row = await env.DB.prepare("SELECT tiles FROM usage WHERE month = ?").bind(m).first();
  return { month: m, used: row ? row.tiles : 0, cap: parseInt(env.CAP || "1900000", 10) };
}

// Count n tiles against this month, atomically, only if that stays within the cap.
async function reserve(env, n) {
  const m = month();
  const cap = parseInt(env.CAP || "1900000", 10);
  await env.DB.prepare("INSERT OR IGNORE INTO usage (month, tiles) VALUES (?, 0)").bind(m).run();
  const r = await env.DB.prepare(
    "UPDATE usage SET tiles = tiles + ?1 WHERE month = ?2 AND tiles + ?1 <= ?3 RETURNING tiles")
    .bind(n, m, cap).first();
  return r ? { ok: true, used: r.tiles, cap, month: m } : { ok: false, ...(await usage(env)) };
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (request.method !== "GET") return json({ error: "GET only" }, 405);
    if (url.pathname === "/v1/status") return json(await usage(env));
    if (url.pathname !== "/v1/block") return json({ error: "not found" }, 404);
    if (!env.ESRI_KEY) return json({ error: "The relay has no Esri key yet." }, 503);

    const q = (k) => parseInt(url.searchParams.get(k), 10);
    const z = q("z"), r0 = q("r0"), r1 = q("r1"), c0 = q("c0"), c1 = q("c1");
    if ([z, r0, r1, c0, c1].some(Number.isNaN) || z < 0 || z > 19 || r1 < r0 || c1 < c0)
      return json({ error: "bad block" }, 400);
    const n = (r1 - r0 + 1) * (c1 - c0 + 1);
    const lim = 2 ** z;
    if (n > MAX_TILES || r0 < 0 || c0 < 0 || r1 >= lim || c1 >= lim) return json({ error: "bad block" }, 400);

    const res = await reserve(env, n);
    if (!res.ok) return json({ over: true, month: res.month, used: res.used, cap: res.cap }, 429);

    const base = env.ESRI_URL || ESRI;           // ESRI_URL only for local testing
    const jobs = [];
    for (let r = r0; r <= r1; r++)
      for (let c = c0; c <= c1; c++)
        jobs.push(fetch(`${base}/${z}/${r}/${c}?token=${encodeURIComponent(env.ESRI_KEY)}`,
                        { signal: AbortSignal.timeout(15000) })      // one slow tile can't hold up the block
          .then(async (resp) => ({ row: r, col: c, status: resp.status,
            type: (resp.headers.get("Content-Type") || "").split(";")[0],
            body: resp.ok ? new Uint8Array(await resp.arrayBuffer()) : new Uint8Array(0) }))
          .catch(() => ({ row: r, col: c, status: 502, type: "", body: new Uint8Array(0) })));
    const tiles = await Promise.all(jobs);
    // a rejected key: say so plainly (PlaneSite shows NAIP meanwhile)
    if (tiles.length && tiles.every((t) => [401, 403, 498, 499].includes(t.status)))
      return json({ error: "Esri didn't accept the relay's key." }, 502);
    const head = new TextEncoder().encode(JSON.stringify({
      tiles: tiles.map((t) => ({ row: t.row, col: t.col, status: t.status, type: t.type, len: t.body.length })),
      used: res.used, cap: res.cap, month: res.month }));
    const total = 4 + head.length + tiles.reduce((s, t) => s + t.body.length, 0);
    const out = new Uint8Array(total);
    new DataView(out.buffer).setUint32(0, head.length);
    out.set(head, 4);
    let o = 4 + head.length;
    for (const t of tiles) { out.set(t.body, o); o += t.body.length; }
    return new Response(out, { headers: { "Content-Type": "application/octet-stream", "Cache-Control": "no-store" } });
  },
};
