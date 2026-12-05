"""Esri World Imagery as the satellite map, through the user's own ArcGIS Location Platform key,
with a monthly tile budget kept on this computer so the free allowance (2 million basemap tiles a
month per Esri account) is never exceeded.

Esri serves 256 px Web Mercator tiles. PlaneSite's map is in the job's UTM frame, so each block of
4 x 4 map tiles is assembled from the Esri tiles that cover it and reprojected here, the way the
USDA service reprojects NAIP imagery on its side.

The key lives in Windows Credential Manager / the macOS Keychain (credstore), never in the
project, the settings file or the source. It is sent only to Esri, and never written to a log.
"""
import json
import math
import os
import threading
import time
import urllib.error
import urllib.request

TILE_URL = "https://ibasemaps-api.arcgis.com/arcgis/rest/services/World_Imagery/MapServer/tile/%d/%d/%d"
CREDIT = "Powered by Esri · Imagery: Esri, Vantor, Earthstar Geographics, and the GIS User Community"
FREE_PER_MONTH = 2000000
DEFAULT_LIMIT = 1000000          # on this computer: leaves room for a second computer on the same account
MAX_Z = 19                       # Esri zoom used at most (about 25-30 cm per pixel in the US)
KEY_NAME = "esri-api-key"
_MERC = 20037508.342789244       # half the Web Mercator world width (m)

_lock = threading.Lock()
_state = {"key": None, "key_loaded": False, "limit": DEFAULT_LIMIT, "usage": None, "path": None,
          "last_error": None}


class OverBudget(Exception):
    pass


class NoKey(Exception):
    pass


# ------------------------------------------------------------------ key and settings
def _usage_path():
    if not _state["path"]:
        from .appwindow import data_dir
        _state["path"] = os.path.join(data_dir(), "esri_usage.json")
    return _state["path"]


def configure(limit=None, usage_path=None):
    if limit is not None:
        _state["limit"] = max(0, int(limit))
    if usage_path:
        _state["path"] = usage_path
        _state["usage"] = None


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


# ------------------------------------------------------------------ monthly budget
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
    """Count n tiles against this month before asking Esri for them; OverBudget if that would pass
    the limit. Counted whether or not the request succeeds (Esri bills requests)."""
    with _lock:
        u = _load_usage()
        if u["tiles"] + n > _state["limit"]:
            raise OverBudget()
        u["tiles"] += n
        _save_usage()


def status():
    with _lock:
        u = _load_usage()
        used, limit = u["tiles"], _state["limit"]
    return {"configured": bool(key()), "used": used, "limit": limit, "month": u["month"],
            "over": used >= limit, "free": FREE_PER_MONTH, "error": _state["last_error"]}


def available():
    s = status()
    return s["configured"] and not s["over"]


# ------------------------------------------------------------------ tiles
def _get_tile(z, row, col):
    """One Esri tile as a BGR image, None where Esri has no imagery. Raises on network trouble."""
    import cv2
    import numpy as np
    k = key()
    if not k:
        raise NoKey()
    _reserve(1)
    url = TILE_URL % (z, row, col) + "?token=" + urllib.request.quote(k, safe="")
    req = urllib.request.Request(url, headers={"User-Agent": "PlaneSite/2.0 (drone mapping desktop app)"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            data = r.read()
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 498, 499):
            _state["last_error"] = "Esri didn't accept the key (%d). Check it in Esri imagery settings." % e.code
            raise NoKey()
        if e.code == 404:
            return None
        raise
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        # an error answer in JSON (an expired or wrong key comes back like this, with status 200)
        try:
            err = json.loads(data.decode("utf-8", "replace")).get("error") or {}
            if err.get("code") in (401, 403, 498, 499):
                _state["last_error"] = "Esri didn't accept the key. Check it in Esri imagery settings."
                raise NoKey()
        except NoKey:
            raise
        except Exception:
            pass
        return None
    _state["last_error"] = None
    # "Map data not yet available" is a flat grey picture: treat it as no imagery
    if float(img.std()) < 2.0:
        return None
    return img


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


def block_rgba(xmin, ymin, xmax, ymax, n, epsg, get_tile=None):
    """RGBA uint8 (n, n, 4) of Esri imagery over a UTM square, or None if Esri has none there.
    get_tile(z, row, col) -> BGR image or None (for tests); defaults to the Esri service."""
    import cv2
    import numpy as np
    get_tile = get_tile or _get_tile
    px = (xmax - xmin) / n
    # UTM -> lon/lat on a coarse grid (every 16 px), interpolated for the rest: smooth over a block
    g = 16
    # grid points at the centres of output pixels 0, g, 2g, ... (n/g + 1 of them, the last one just
    # past the block so every pixel lies between two grid points)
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
    big = np.zeros(((r1 - r0 + 1) * 256, (c1 - c0 + 1) * 256, 3), np.uint8)
    have = np.zeros(big.shape[:2], np.uint8)
    got = 0
    for r in range(r0, r1 + 1):
        for c in range(c0, c1 + 1):
            t = get_tile(z, r, c)
            if t is None:
                continue
            if t.shape[:2] != (256, 256):
                t = cv2.resize(t, (256, 256), interpolation=cv2.INTER_AREA)
            big[(r - r0) * 256:(r - r0 + 1) * 256, (c - c0) * 256:(c - c0 + 1) * 256] = t[..., :3]
            have[(r - r0) * 256:(r - r0 + 1) * 256, (c - c0) * 256:(c - c0 + 1) * 256] = 255
            got += 1
    if not got:
        return None
    mapx = (mx - c0 * 256 - 0.5).reshape(GE.shape).astype(np.float32)
    mapy = (my - r0 * 256 - 0.5).reshape(GE.shape).astype(np.float32)
    # coarse grid -> every output pixel (exact at grid points, linear between: fine within 16 px)
    mapx = _upsample(mapx, g, n)
    mapy = _upsample(mapy, g, n)
    rgb = cv2.remap(big, mapx, mapy, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=0)
    a = cv2.remap(have, mapx, mapy, cv2.INTER_NEAREST, borderMode=cv2.BORDER_CONSTANT, borderValue=0)
    out = np.dstack([rgb[..., ::-1], a])          # RGB + alpha
    return out


def _upsample(coarse, g, n):
    """Values on a grid every g pixels (pixel centres 0, g, 2g, ...) to every pixel 0..n-1."""
    import cv2
    import numpy as np
    M = np.array([[1.0 / g, 0, 0], [0, 1.0 / g, 0]], np.float64)
    return cv2.warpAffine(coarse, M, (n, n), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP,
                          borderMode=cv2.BORDER_REPLICATE)
