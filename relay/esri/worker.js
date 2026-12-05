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
// POST /v1/feedback {message, name, email, version, os}   a suggestion from a PlaneSite user. Kept in
//     D1 (table feedback, made on first use) and, when the MAIL binding is set up, emailed to MAIL_TO
//     from MAIL_FROM with Reply-To the user's address. {ok, emailed}. 429 when sent too often.
//     With attachments the body is binary (Content-Type application/octet-stream): 4-byte big-endian
//     length, that JSON plus files: [{name, type, len}], then the files' bytes in order (at most
//     MAX_FILES files and MAX_FILE_BYTES in all). They go with the email only (not kept in D1).

import { EmailMessage } from "cloudflare:email";

const ESRI = "https://ibasemaps-api.arcgis.com/arcgis/rest/services/World_Imagery/MapServer/tile";
const MAX_TILES = 36;
const MAX_FILES = 8;
const MAX_FILE_BYTES = 12 * 1024 * 1024;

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

// ------------------------------------------------------------------ feedback
const clean = (v, n) => String(v == null ? "" : v).replace(/\r\n?/g, "\n").slice(0, n).trim();
const oneLine = (v, n) => clean(v, n).replace(/[\x00-\x1f\x7f]+/g, " ");
const b64 = (s) => {
  const bytes = new TextEncoder().encode(s);
  let bin = "";
  for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(bin);
};
const mimeWord = (s) => /^[\x20-\x7e]*$/.test(s) ? s : "=?UTF-8?B?" + b64(s) + "?=";

// the binary form: meta JSON then the attached files (views into one buffer, nothing copied)
async function readWithFiles(request) {
  const n = parseInt(request.headers.get("Content-Length") || "0", 10);
  if (n > MAX_FILE_BYTES + 200000) return { error: "The attachments are too large (12 MB at most).", status: 413 };
  const buf = new Uint8Array(await request.arrayBuffer());
  if (buf.length < 4 || buf.length > MAX_FILE_BYTES + 200000) return { error: "bad request", status: 400 };
  const len = new DataView(buf.buffer, buf.byteOffset).getUint32(0);
  if (len > 100000 || 4 + len > buf.length) return { error: "bad request", status: 400 };
  let b;
  try { b = JSON.parse(new TextDecoder().decode(buf.subarray(4, 4 + len))); } catch { return { error: "bad request", status: 400 }; }
  const list = Array.isArray(b.files) ? b.files : [];
  if (list.length > MAX_FILES) return { error: "Too many attachments (" + MAX_FILES + " at most).", status: 400 };
  let o = 4 + len;
  const files = [];
  for (const f of list) {
    const size = parseInt(f.len, 10);
    if (!(size >= 0) || o + size > buf.length) return { error: "bad request", status: 400 };
    const name = oneLine(f.name, 120).replace(/[\\/:*?"<>|]+/g, "_") || "attachment";
    const type = /^[a-z0-9.+-]+\/[a-z0-9.+-]+$/i.test(f.type || "") ? f.type : "application/octet-stream";
    files.push({ name, type, data: buf.subarray(o, o + size) });
    o += size;
  }
  return { b, files };
}

const fmtSize = (n) => n >= 1048576 ? (n / 1048576).toFixed(1) + " MB" : Math.max(1, Math.round(n / 1024)) + " KB";

async function feedback(request, env) {
  let b, files = [];
  if ((request.headers.get("Content-Type") || "").startsWith("application/octet-stream")) {
    const r = await readWithFiles(request);
    if (r.error) return json({ error: r.error }, r.status);
    b = r.b; files = r.files;
  } else {
    try { b = await request.json(); } catch { return json({ error: "bad request" }, 400); }
  }
  const attached = files.length ? "\n\nAttached: " + files.map((f) => f.name + " (" + fmtSize(f.data.length) + ")").join(", ") : "";
  const message = clean(b.message, 8000);
  if (!message) return json({ error: "The message is empty." }, 400);
  const name = oneLine(b.name, 100), version = oneLine(b.version, 40), os = oneLine(b.os, 120);
  let email = oneLine(b.email, 200);
  if (email && !/^[^\s@<>()",;]+@[^\s@<>()",;]+\.[^\s@<>()",;]+$/.test(email)) email = "";
  const ip = request.headers.get("CF-Connecting-IP") || "";
  const now = Date.now();
  await env.DB.prepare("CREATE TABLE IF NOT EXISTS feedback (id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, " +
    "ip TEXT, version TEXT, os TEXT, name TEXT, email TEXT, message TEXT NOT NULL)").run();
  // a person can't flood it: 6 an hour from one address, 200 a day in all
  const mine = await env.DB.prepare("SELECT COUNT(*) AS n FROM feedback WHERE ip = ? AND ts > ?")
    .bind(ip, now - 3600e3).first();
  const all = await env.DB.prepare("SELECT COUNT(*) AS n FROM feedback WHERE ts > ?").bind(now - 86400e3).first();
  if ((mine && mine.n >= 6) || (all && all.n >= 200))
    return json({ error: "Too much feedback at once. Try again later." }, 429);
  await env.DB.prepare("INSERT INTO feedback (ts, ip, version, os, name, email, message) VALUES (?, ?, ?, ?, ?, ?, ?)")
    .bind(now, ip, version, os, name, email, message + attached).run();

  let emailed = false;
  if (env.MAIL && env.MAIL_TO && env.MAIL_FROM) {
    const who = name || email || "a PlaneSite user";
    const body = message + attached + "\n\n--\n" +
      "From: " + (name || "(no name)") + (email ? " <" + email + ">" : " (no email given)") + "\n" +
      "PlaneSite " + (version || "?") + (os ? " on " + os : "") + "\n" +
      "Sent " + new Date(now).toISOString().replace("T", " ").slice(0, 16) + " UTC\n";
    const headers = [
      "From: " + mimeWord("PlaneSite feedback") + " <" + env.MAIL_FROM + ">",
      "To: <" + env.MAIL_TO + ">",
      ...(email ? ["Reply-To: " + (name ? mimeWord(name) + " " : "") + "<" + email + ">"] : []),
      "Subject: " + mimeWord("PlaneSite feedback from " + who),
      "Date: " + new Date(now).toUTCString(),
      "Message-ID: <" + crypto.randomUUID() + "@" + env.MAIL_FROM.split("@")[1] + ">",
      "MIME-Version: 1.0",
      "Content-Type: text/plain; charset=utf-8",
      "Content-Transfer-Encoding: base64",
    ];
    const raw = headers.join("\r\n") + "\r\n\r\n" + b64(body).replace(/.{76}/g, "$&\r\n") + "\r\n";
    try {
      if (files.length)
        await env.MAIL.send({
          from: { email: env.MAIL_FROM, name: "PlaneSite feedback" }, to: env.MAIL_TO,
          ...(email ? { replyTo: name ? { email, name } : email } : {}),
          subject: "PlaneSite feedback from " + who, text: body,
          attachments: files.map((f) => ({ content: f.data, filename: f.name, type: f.type, disposition: "attachment" })),
        });
      else
        await env.MAIL.send(new EmailMessage(env.MAIL_FROM, env.MAIL_TO, raw));
      emailed = true;
    } catch (e) {
      console.log("feedback email failed: " + e);       // still kept in D1
      if (files.length) {                                 // at least the message, without the files
        try {
          const note = "\n\n(The attachments couldn't be sent: " + String(e).slice(0, 200) + ")";
          const raw2 = headers.join("\r\n") + "\r\n\r\n" + b64(body + note).replace(/.{76}/g, "$&\r\n") + "\r\n";
          await env.MAIL.send(new EmailMessage(env.MAIL_FROM, env.MAIL_TO, raw2));
          emailed = true;
        } catch (e2) {
          console.log("feedback email failed again: " + e2);
        }
      }
    }
  }
  return json({ ok: true, emailed });
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname === "/v1/feedback") {
      if (request.method !== "POST") return json({ error: "POST only" }, 405);
      return feedback(request, env);
    }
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
