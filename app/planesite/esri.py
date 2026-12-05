"""Esri World Imagery as the satellite map.

Every PlaneSite install gets it through Edko's imagery relay (relay/esri, a Cloudflare Worker),
which holds Edko's ArcGIS Location Platform key and keeps one monthly tile count for all installs,
capped below Esri's free allowance (2,000,000 basemap tiles a month): no key or setup on any
computer, and never a charge. The relay's address comes from updates/services.json, so it can move
without a PlaneSite release. Someone can instead enter their own Esri key (Esri settings); it is
then used directly, with a monthly limit counted on this computer.

Esri imagery is kept only in a short-term cache in PlaneSite's own data folder (not in projects),
deleted after CACHE_DAYS, and never downloaded ahead of time: Esri's terms allow caching for
performance but not bulk export.

Esri serves 256 px Web Mercator tiles. PlaneSite's map is in the job's UTM frame, so each block of
4 x 4 map tiles is assembled from the Esri tiles that cover it and reprojected here (about 4 cm
accuracy). Raw Esri tiles are cached one by one, so a block that came back incomplete only asks
for the missing tiles again and nothing is counted twice.

An own key lives in Windows Credential Manager / the macOS Keychain (credstore), never in the
project, the settings file or the source, and is never written to a log.
"""
import json
import math
import os
import struct
import threading
import time
import urllib.error
import urllib.request

TILE_URL = "https://ibasemaps-api.arcgis.com/arcgis/rest/services/World_Imagery/MapServer/tile/%d/%d/%d"
SERVICES_URL = "https://raw.githubusercontent.com/EdkoLLC/PlaneSite/main/updates/services.json"
CREDIT = "Powered by Esri · Imagery: Esri, Vantor, Earthstar Geographics, and the GIS User Community"
FREE_PER_MONTH = 2000000
DEFAULT_LIMIT = 1000000          # own key: limit on this computer
MAX_Z = 19                       # Esri zoom used at most (about 25-30 cm per pixel in the US)
KEY_NAME = "esri-api-key"
CACHE_DAYS = 30                  # Esri imagery is kept this long, then fetched again if needed
CACHE_MAX_BYTES = 3 * 1024 ** 3
_MERC = 20037508.342789244       # half the Web Mercator world width (m)
_UA = {"User-Agent": "PlaneSite/2.0 (drone mapping desktop app)", "X-PlaneSite": "1"}

_lock = threading.Lock()
_state = {"key": None, "key_loaded": False, "limit": DEFAULT_LIMIT, "usage": None, "path": None,
          "last_error": None, "relay": None, "relay_checked": 0.0, "relay_use": None,
          "relay_over_until": 0.0, "cache_dir": None, "cleaned": 0.0}


class OverBudget(Exception):
    pass


class NoKey(Exception):
    pass


class Unavailable(Exception):
    """The relay or Esri couldn't be reached or didn't deliver; try again later."""


# ------------------------------------------------------------------ places
def _data_dir():
    from .appwindow import data_dir
    return data_dir()


def cache_dir():
    if not _state["cache_dir"]:
        _state["cache_dir"] = os.path.join(_data_dir(), "esri_cache")
    return _state["cache_dir"]


def map_cache_dir():
    """Where the reprojected map tiles are kept (basemap.py uses it in place of the project's)."""
    return os.path.join(cache_dir(), "map")


def _usage_path():
    if not _state["path"]:
        _state["path"] = os.path.join(_data_dir(), "esri_usage.json")
    return _state["path"]


def configure(limit=None, usage_path=None, relay=None, cache=None):
    if limit is not None:
        _state["limit"] = max(0, int(limit))
    if usage_path:
        _state["path"] = usage_path
        _state["usage"] = None
    if relay is not None:
        with _relay_lock:
            _state["relay"] = relay or None
            _state["relay_checked"] = time.time()
    if cache:
        _state["cache_dir"] = cache


# ------------------------------------------------------------------ own key (optional)
def key():
    if not _state["key_loaded"]:
        try:
            from . import credstore
            _state["key"] = credstore.load(KEY_NAME)
        except Exception:
            _state["key"] = None
        _state["key_loaded"] = True
    return _state["key"]


def set_key(k):
    from . import credstore
    k = (k or "").strip()
    credstore.save(KEY_NAME, k, "PlaneSite: Esri ArcGIS Location Platform key")
    _state["key"] = k or None
    _state["key_loaded"] = True
    _state["last_error"] = None


# ------------------------------------------------------------------ relay
_relay_lock = threading.Lock()


def relay_url():
    """The imagery relay's address from services.json (checked at most hourly, remembered)."""
    with _relay_lock:
        return _relay_url()


def _relay_url():
    now = time.time()
    if _state["relay"] is not None and now - _state["relay_checked"] < 3600:
        return _state["relay"]
    if now - _state["relay_checked"] < 60:            # don't hammer GitHub when offline
        return _state["relay"]
    _state["relay_checked"] = now
    try:
        req = urllib.request.Request(SERVICES_URL + "?t=%d" % int(now // 3600), headers=_UA)
        with urllib.request.urlopen(req, timeout=10) as r:
            svc = json.loads(r.read().decode("utf-8"))
        url = (svc.get("esri_relay") or "").rstrip("/") or None
        _state["relay"] = url
        _remember_relay(url)
    except Exception:
        if _state["relay"] is None:
            _state["relay"] = _remembered_relay()
    return _state["relay"]


def _svc_path():
    return os.path.join(_data_dir(), "services.json")


def _remember_relay(url):
    try:
        with open(_svc_path(), "w", encoding="utf-8") as f:
            json.dump({"esri_relay": url}, f)
    except OSError:
        pass


def _remembered_relay():
    try:
        with open(_svc_path(), "r", encoding="utf-8") as f:
            return json.load(f).get("esri_relay") or None
    except Exception:
        return None


def _relay_status_refresh():
    """This month's count for all installs, from the relay (every few minutes, in the background)."""
    u = relay_url()
    if not u:
        return
    try:
        req = urllib.request.Request(u + "/v1/status", headers=_UA)
        with urllib.request.urlopen(req, timeout=10) as r:
            st = json.loads(r.read().decode("utf-8"))
        _state["relay_use"] = {"used": int(st["used"]), "cap": int(st["cap"]), "month": st["month"],
                               "at": time.time()}
    except Exception:
        pass


def _relay_fetch(z, row, c0, c1):
    """Tiles (row, c0..c1) through the relay: {(row, col): bytes or None (no imagery)}; tiles the
    relay couldn't get are left out. Raises OverBudget / Unavailable."""
    u = relay_url()
    if not u:
        raise Unavailable("no relay")
    q = "%s/v1/block?z=%d&r0=%d&r1=%d&c0=%d&c1=%d" % (u, z, row, row, c0, c1)
    try:
        with urllib.request.urlopen(urllib.request.Request(q, headers=_UA), timeout=40) as r:
            data = r.read()
    except urllib.error.HTTPError as e:
        if e.code == 429:
            try:
                st = json.loads(e.read().decode("utf-8"))
                _state["relay_use"] = {"used": int(st["used"]), "cap": int(st["cap"]), "month": st["month"],
                                       "at": time.time()}
            except Exception:
                pass
            _state["relay_over_until"] = time.time() + 1800     # look again in half an hour
            raise OverBudget()
        raise Unavailable("relay %d" % e.code)
    except Exception as e:
        raise Unavailable(type(e).__name__)
    n = struct.unpack(">I", data[:4])[0]
    head = json.loads(data[4:4 + n].decode("utf-8"))
    _state["relay_use"] = {"used": int(head["used"]), "cap": int(head["cap"]), "month": head["month"],
                           "at": time.time()}
    out = {}
    o = 4 + n
    for t in head["tiles"]:
        body = data[o:o + t["len"]]
        o += t["len"]
        if t["status"] == 200 and body:
            out[(t["row"], t["col"])] = body
        elif t["status"] == 404:
            out[(t["row"], t["col"])] = None
    return out


# ------------------------------------------------------------------ own-key budget
def _month():
    return time.strftime("%Y-%m", time.gmtime())      # Esri counts by calendar month (UTC)


def _load_usage():
    u = _state["usage"]
    if u is None:
        try:
            with open(_usage_path(), "r", encoding="utf-8") as f:
                u = json.load(f)
        except Exception:
            u = {}
        _state["usage"] = u
    if u.get("month") != _month():
        u.clear()
        u.update({"month": _month(), "tiles": 0})
    return u


def _save_usage():
    p = _usage_path()
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_state["usage"], f)
        os.replace(tmp, p)
    except OSError:
        pass


def _reserve(n):
    """Own key: count n tiles against this month before asking Esri for them; OverBudget if that
    would pass the limit. Counted whether or not the request succeeds (Esri bills requests)."""
    with _lock:
        u = _load_usage()
        if u["tiles"] + n > _state["limit"]:
            raise OverBudget()
        u["tiles"] += n
        _save_usage()


def _own_fetch(z, row, col):
    """One tile with the own key: bytes, or None where Esri has no imagery."""
    k = key()
    if not k:
        raise NoKey()
    _reserve(1)
    url = TILE_URL % (z, row, col) + "?token=" + urllib.request.quote(k, safe="")
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=_UA), timeout=20) as r:
            data = r.read()
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 498, 499):
            _state["last_error"] = "Esri didn't accept the key (%d). Check it in Esri settings." % e.code
            raise NoKey()
        if e.code == 404:
            return None
        raise Unavailable("esri %d" % e.code)
    except Exception as e:
        raise Unavailable(type(e).__name__)
    if data[:1] == b"{":
        try:
            err = json.loads(data.decode("utf-8", "replace")).get("error") or {}
            if err.get("code") in (401, 403, 498, 499):
                _state["last_error"] = "Esri didn't accept the key. Check it in Esri settings."
                raise NoKey()
        except NoKey:
            raise
        except Exception:
            pass
        return None
    _state["last_error"] = None
    return data


# ------------------------------------------------------------------ which way, and status
def mode():
    """'own' with an own key, 'relay' when the relay is known, else None."""
    if key():
        return "own"
    if relay_url():
        return "relay"
    return None


def status():
    m = mode()
    with _lock:
        u = _load_usage()
        own = {"used": u["tiles"], "limit": _state["limit"], "month": u["month"]}
    out = {"mode": m, "configured": m is not None, "own_key": bool(key()), "free": FREE_PER_MONTH,
           "error": _state["last_error"], "month": own["month"], "own_limit": own["limit"]}
    if m == "own":
        out.update({"used": own["used"], "limit": own["limit"], "over": own["used"] >= own["limit"]})
    elif m == "relay":
        ru = _state["relay_use"]
        if not ru or time.time() - ru["at"] > 300:
            threading.Thread(target=_relay_status_refresh, daemon=True).start()
        ru = ru or {"used": 0, "cap": 0, "month": _month()}
        out.update({"used": ru["used"], "limit": ru["cap"], "month": ru["month"],
                    "over": time.time() < _state["relay_over_until"] or (ru["cap"] and ru["used"] >= ru["cap"])})
    else:
        out.update({"used": 0, "limit": 0, "over": False})
    return out


def available():
    s = status()
    return s["configured"] and not s["over"]


# ------------------------------------------------------------------ short-term cache
def _raw_path(z, row, col):
    return os.path.join(cache_dir(), "raw", str(z), "%d_%d" % (row, col))


def _raw_get(z, row, col):
    """Cached raw tile: bytes, None (no imagery there) or False (not cached / expired)."""
    p = _raw_path(z, row, col)
    for ext, val in ((".jpg", True), (".none", None)):
        f = p + ext
        try:
            st = os.stat(f)
        except OSError:
            continue
        if time.time() - st.st_mtime > CACHE_DAYS * 86400:
            return False
        if val is None:
            return None
        with open(f, "rb") as fh:
            return fh.read()
    return False


def _raw_put(z, row, col, data):
    p = _raw_path(z, row, col)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    if data is None:
        open(p + ".none", "wb").close()
        return
    with open(p + ".jpg.part", "wb") as f:
        f.write(data)
    os.replace(p + ".jpg.part", p + ".jpg")


def clean_cache(force=False):
    """Delete Esri imagery older than CACHE_DAYS, and the oldest beyond CACHE_MAX_BYTES (daily)."""
    now = time.time()
    if not force and now - _state["cleaned"] < 86400:
        return
    _state["cleaned"] = now
    root = cache_dir()
    if not os.path.isdir(root):
        return
    files = []
    for dp, _, fs in os.walk(root):
        for f in fs:
            p = os.path.join(dp, f)
            try:
                st = os.stat(p)
            except OSError:
                continue
            if now - st.st_mtime > CACHE_DAYS * 86400:
                try:
                    os.remove(p)
                except OSError:
                    pass
            else:
                files.append((st.st_mtime, st.st_size, p))
    total = sum(s for _, s, _ in files)
    for mt, s, p in sorted(files):
        if total <= CACHE_MAX_BYTES:
            break
        try:
            os.remove(p)
            total -= s
        except OSError:
            pass


def get_tiles(z, wanted):
    """{(row, col): BGR image or None} for the wanted tiles at zoom z, from the cache or fetched
    (relay or own key). Raises OverBudget / NoKey / Unavailable when some can't be had now; what
    did arrive stays cached, so asking again only fetches the rest."""
    import cv2
    import numpy as np
    out, missing = {}, []
    for rc in wanted:
        hit = _raw_get(z, *rc)
        if hit is False:
            missing.append(rc)
        else:
            out[rc] = hit
    if missing:
        m = mode()
        if m is None:
            raise NoKey()
        if m == "own":
            for rc in missing:
                data = _own_fetch(z, *rc)
                _raw_put(z, rc[0], rc[1], data)
                out[rc] = data
        else:
            if time.time() < _state["relay_over_until"]:
                raise OverBudget()
            rows = {}
            for r, c in missing:
                rows.setdefault(r, []).append(c)
            for r, cols in sorted(rows.items()):
                cols.sort()
                # runs of neighbouring columns: one request each, only for what's missing
                runs, start = [], cols[0]
                for a, b in zip(cols, cols[1:] + [None]):
                    if b != a + 1:
                        runs.append((start, a))
                        start = b
                for c0, c1 in runs:
                    got = _relay_fetch(z, r, c0, c1)
                    for rc, data in got.items():
                        _raw_put(z, rc[0], rc[1], data)
                        out[rc] = data
            if any(rc not in out for rc in missing):
                raise Unavailable("incomplete")
    imgs = {}
    for rc, data in out.items():
        if data is None:
            imgs[rc] = None
            continue
        img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        # "Map data not yet available" is a flat grey picture: treat it as no imagery
        imgs[rc] = None if img is None or float(img.std()) < 2.0 else img
    return imgs


# ------------------------------------------------------------------ reprojection
def _lonlat(epsg, E, N):
    from pyproj import Transformer
    tr = _transformers.get(epsg)
    if tr is None:
        tr = Transformer.from_crs(int(epsg), 4326, always_xy=True)
        _transformers[epsg] = tr
    return tr.transform(E, N)


_transformers = {}


def merc_px(lon, lat, z):
    """Web Mercator pixel coordinates (256 px tiles) of lon/lat at zoom z."""
    import numpy as np
    n = 256.0 * 2 ** z
    x = (np.asarray(lon) + 180.0) / 360.0 * n
    lat_r = np.radians(np.clip(lat, -85.05, 85.05))
    y = (1.0 - np.log(np.tan(lat_r) + 1.0 / np.cos(lat_r)) / math.pi) / 2.0 * n
    return x, y


def zoom_for(px_m, lat):
    """Esri zoom whose pixels are at least as fine as px_m metres at this latitude (max MAX_Z)."""
    res0 = 2 * _MERC / 256.0 * math.cos(math.radians(lat))      # m per pixel at zoom 0
    return int(max(0, min(MAX_Z, math.ceil(math.log2(res0 / max(px_m, 1e-3)) - 1e-9))))


def block_rgba(xmin, ymin, xmax, ymax, n, epsg, get=None):
    """RGBA uint8 (n, n, 4) of Esri imagery over a UTM square, or None if Esri has none there.
    get(z, [(row, col)]) -> {(row, col): BGR image or None}; defaults to get_tiles (cache, relay or
    own key). Raises what get raises."""
    import cv2
    import numpy as np
    get = get or get_tiles
    px = (xmax - xmin) / n
    # UTM -> lon/lat on a coarse grid every g pixels (at output pixel centres 0, g, 2g, ...; the
    # last one just past the block), interpolated for the rest: smooth over a block
    g = 16
    gx = xmin + px / 2 + np.arange(n // g + 1) * g * px
    gy = ymax - px / 2 - np.arange(n // g + 1) * g * px
    GE, GN = np.meshgrid(gx, gy)
    lon, lat = _lonlat(epsg, GE.ravel(), GN.ravel())
    lat_c = float(np.mean(lat))
    z = zoom_for(px, lat_c)
    while True:
        mx, my = merc_px(lon, lat, z)
        c0, c1 = int(math.floor(mx.min() / 256)), int(math.floor(mx.max() / 256))
        r0, r1 = int(math.floor(my.min() / 256)), int(math.floor(my.max() / 256))
        if (c1 - c0 + 1) * (r1 - r0 + 1) <= 36 or z == 0:
            break
        z -= 1
    tiles = get(z, [(r, c) for r in range(r0, r1 + 1) for c in range(c0, c1 + 1)])
    big = np.zeros(((r1 - r0 + 1) * 256, (c1 - c0 + 1) * 256, 3), np.uint8)
    have = np.zeros(big.shape[:2], np.uint8)
    got = 0
    for (r, c), t in tiles.items():
        if t is None:
            continue
        if t.shape[:2] != (256, 256):
            t = cv2.resize(t, (256, 256), interpolation=cv2.INTER_AREA)
        big[(r - r0) * 256:(r - r0 + 1) * 256, (c - c0) * 256:(c - c0 + 1) * 256] = t[..., :3]
        have[(r - r0) * 256:(r - r0 + 1) * 256, (c - c0) * 256:(c - c0 + 1) * 256] = 255
        got += 1
    if not got:
        return None
    mapx = _upsample((mx - c0 * 256 - 0.5).reshape(GE.shape).astype(np.float32), g, n)
    mapy = _upsample((my - r0 * 256 - 0.5).reshape(GE.shape).astype(np.float32), g, n)
    rgb = cv2.remap(big, mapx, mapy, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=0)
    a = cv2.remap(have, mapx, mapy, cv2.INTER_NEAREST, borderMode=cv2.BORDER_CONSTANT, borderValue=0)
    return np.dstack([rgb[..., ::-1], a])          # RGB + alpha


def _upsample(coarse, g, n):
    """Values on a grid every g pixels (pixel centres 0, g, 2g, ...) to every pixel 0..n-1."""
    import cv2
    import numpy as np
    M = np.array([[1.0 / g, 0, 0], [0, 1.0 / g, 0]], np.float64)
    return cv2.warpAffine(coarse, M, (n, n), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP,
                          borderMode=cv2.BORDER_REPLICATE)
