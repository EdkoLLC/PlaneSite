"""Snapshot: the orthomosaic (or the part on screen) as one JPEG or PNG picture, like Pix4Dfields'
snapshot export, optionally with the field boundaries, their names and acres, and the satellite
map behind. A world file (.jgw / .pgw) and .prj are written next to it so GIS software can place
the picture."""
import math
import os
import struct
import zlib

import cv2
import numpy as np

MAX_LONG = 25000          # longest side in pixels: up to about 3 GB of memory at this size
STRIP = 2048              # rows built at a time, so the full-size helpers never exist at once
MIN_LONG = 500
FIELD = (233, 178, 15)    # the window's area colour (RGB)
FIELD_INK = (30, 30, 20)
OBST = (210, 69, 47)
LABEL_FRAC = {"small": 0.012, "medium": 0.018, "large": 0.026}   # label height / longest side


def plan_size(extent, long_px, native_gsd):
    """Output pixel size (m) and dimensions for an extent (xmin, ymin, xmax, ymax in metres)."""
    w_m, h_m = extent[2] - extent[0], extent[3] - extent[1]
    long_m = max(w_m, h_m)
    finest = long_m / MAX_LONG
    s = max(long_m / max(int(long_px), MIN_LONG), native_gsd or 0.0, finest)
    return s, max(1, int(round(w_m / s))), max(1, int(round(h_m / s)))


def _ortho(path, extent, s, w, h):
    """RGB uint8 (h, w, 3) and mask (h, w) of the orthomosaic over the extent (UTM)."""
    import rasterio
    from rasterio.enums import Resampling
    from rasterio.windows import from_bounds
    rgb = np.zeros((h, w, 3), np.uint8)
    mask = np.zeros((h, w), np.uint8)
    with rasterio.open(path) as ds:
        b = ds.bounds
        e0, n0, e1, n1 = max(extent[0], b.left), max(extent[1], b.bottom), min(extent[2], b.right), min(extent[3], b.top)
        if e1 <= e0 or n1 <= n0:
            return rgb, mask
        # destination rectangle in the picture
        dx0, dx1 = int(round((e0 - extent[0]) / s)), int(round((e1 - extent[0]) / s))
        dy0, dy1 = int(round((extent[3] - n1) / s)), int(round((extent[3] - n0) / s))
        dw, dh = min(dx1, w) - dx0, min(dy1, h) - dy0
        if dw <= 0 or dh <= 0:
            return rgb, mask
        win = from_bounds(e0, n0, e1, n1, ds.transform)
        # rasterio picks the overview level that fits, so a small picture of a big mosaic is quick
        data = ds.read([1, 2, 3], window=win, out_shape=(3, dh, dw), resampling=Resampling.average
                       if s > 3 * ds.res[0] else Resampling.bilinear)
        m = ds.read_masks(1, window=win, out_shape=(dh, dw), resampling=Resampling.nearest)
        rgb[dy0:dy0 + dh, dx0:dx0 + dw] = np.moveaxis(data, 0, -1)
        mask[dy0:dy0 + dh, dx0:dx0 + dw] = m
    return rgb, mask


def _basemap(cache_dir, origin, r0, extent, s, w, h, max_tiles=600, source="naip"):
    """The satellite map behind the extent from the window's base-map tiles (fetched and kept with
    the project like the window does), ready for _basemap_rows. None when it can't be had."""
    from . import basemap as B
    epsg, oe, on = origin
    z = int(round(math.log2(r0 / s)))
    z = max(-4, min(8 if source == "esri" else 7, z))
    while True:
        m = B.TILE * r0 / 2.0 ** z              # metres per tile
        tx0 = int(math.floor((extent[0] - oe) / m))
        tx1 = int(math.floor((extent[2] - oe) / m))
        ty0 = int(math.floor((on - extent[3]) / m))
        ty1 = int(math.floor((on - extent[1]) / m))
        if (tx1 - tx0 + 1) * (ty1 - ty0 + 1) <= max_tiles or z <= -4:
            break
        z -= 1
    nx, ny = tx1 - tx0 + 1, ty1 - ty0 + 1
    big = np.zeros((ny * B.TILE, nx * B.TILE, 3), np.uint8)
    have = np.zeros((ny * B.TILE, nx * B.TILE), np.uint8)
    got = 0
    import time
    t_end = time.time() + 90                 # never hold the export up for long
    failed = False
    for ty in range(ty0, ty1 + 1):
        for tx in range(tx0, tx1 + 1):
            if failed or time.time() > t_end:
                res = B.cached_tile(cache_dir, z, tx, ty, origin, source)   # only what's already on disk
            else:
                res = B.tile(cache_dir, z, tx, ty, origin, r0, source)
                if res in (B.ERROR, B.OVER):
                    failed = True             # no internet / service down: don't wait on every tile
            if not res or res in (B.ERROR, B.OVER):
                continue
            img = cv2.imdecode(np.frombuffer(res[0], np.uint8), cv2.IMREAD_UNCHANGED)
            if img is None:
                continue
            oy, ox = (ty - ty0) * B.TILE, (tx - tx0) * B.TILE
            if img.ndim == 3 and img.shape[2] == 4:
                a = img[..., 3]
                big[oy:oy + B.TILE, ox:ox + B.TILE] = img[..., 2::-1][..., :3]
                have[oy:oy + B.TILE, ox:ox + B.TILE] = a
            else:
                if img.ndim == 2:
                    img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
                big[oy:oy + B.TILE, ox:ox + B.TILE] = img[..., ::-1]
                have[oy:oy + B.TILE, ox:ox + B.TILE] = 255
            got += 1
    if not got:
        return None
    # big's top-left corner is at (oe + tx0*m, on - ty0*m); one big pixel is m / TILE metres
    px = m / B.TILE
    M = np.array([[s / px, 0, (extent[0] - (oe + tx0 * m)) / px],
                  [0, s / px, ((on - ty0 * m) - extent[3]) / px]], np.float64)
    interp = cv2.INTER_AREA if s > px * 1.5 else cv2.INTER_LINEAR
    if interp == cv2.INTER_AREA:
        # INTER_AREA isn't supported by warpAffine: shrink first, then place
        f = px / s
        big = cv2.resize(big, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
        have = cv2.resize(have, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
        M = np.array([[1, 0, (extent[0] - (oe + tx0 * m)) / s], [0, 1, ((on - ty0 * m) - extent[3]) / s]], np.float64)
        interp = cv2.INTER_LINEAR
    return big, have, M, interp


def _basemap_rows(src, w, y0, y1):
    """Rows y0..y1 of the picture from _basemap's result: (RGB, mask)."""
    big, have, M, interp = src
    M2 = M.copy()
    M2[:, 2] += M[:, 1] * y0                  # the strip's first row is picture row y0
    rgb = cv2.warpAffine(big, M2, (w, y1 - y0), flags=interp | cv2.WARP_INVERSE_MAP, borderValue=0)
    msk = cv2.warpAffine(have, M2, (w, y1 - y0), flags=interp | cv2.WARP_INVERSE_MAP, borderValue=0)
    return rgb, msk


def _font(px):
    from PIL import ImageFont
    try:
        return ImageFont.load_default(size=max(8, int(px)))
    except Exception:
        return ImageFont.load_default()


def _label_spot(ring_px):
    """A point inside the polygon for its label: the centroid when it's inside, otherwise the
    middle of the widest horizontal run through the polygon's vertical middle."""
    pts = np.asarray(ring_px, np.float64)
    x, y = pts[:, 0], pts[:, 1]
    a = x[:-1] * y[1:] - x[1:] * y[:-1]
    A = a.sum() / 2
    if abs(A) > 1e-6:
        cx = ((x[:-1] + x[1:]) * a).sum() / (6 * A)
        cy = ((y[:-1] + y[1:]) * a).sum() / (6 * A)
        if cv2.pointPolygonTest(pts.astype(np.float32), (float(cx), float(cy)), False) >= 0:
            return cx, cy
    cy = (y.min() + y.max()) / 2
    xs = []
    for i in range(len(pts) - 1):
        (x0, y0), (x1, y1) = pts[i], pts[i + 1]
        if (y0 <= cy < y1) or (y1 <= cy < y0):
            xs.append(x0 + (cy - y0) * (x1 - x0) / (y1 - y0))
    xs.sort()
    best = None
    for i in range(0, len(xs) - 1, 2):
        if best is None or xs[i + 1] - xs[i] > best[1] - best[0]:
            best = (xs[i], xs[i + 1])
    if best:
        return (best[0] + best[1]) / 2, cy
    return float(x.mean()), float(y.mean())


def _draw_areas(rgb, areas, extent, s, labels, acres, label_size, alpha=None):
    """Field boundaries (and obstacles) with optional name / acre labels, drawn on rgb in place
    (and made opaque in alpha, for a PNG with a transparent surround)."""
    from PIL import Image, ImageDraw
    from .export import area_stats
    h, w = rgb.shape[:2]
    longest = max(w, h)
    lw = max(2, int(round(longest / 700)))
    shift = 4                                     # sub-pixel precision for cv2 drawing
    def to_px(r):
        p = np.asarray(r, np.float64)
        return np.c_[(p[:, 0] - extent[0]) / s, (extent[3] - p[:, 1]) / s]
    fields = [a for a in areas if a.get("role") != "obstacle"]
    obst = [a for a in areas if a.get("role") == "obstacle"]
    for a in obst:
        for r in a["rings"]:
            pts = np.round(to_px(r) * (1 << shift)).astype(np.int32)
            # tint just the obstacle's own box
            q = to_px(r)
            x0, y0 = max(0, int(q[:, 0].min()) - 2), max(0, int(q[:, 1].min()) - 2)
            x1, y1 = min(w, int(q[:, 0].max()) + 3), min(h, int(q[:, 1].max()) + 3)
            if x1 > x0 and y1 > y0:
                sub = rgb[y0:y1, x0:x1]
                over = sub.copy()
                off = np.array([x0, y0]) * (1 << shift)
                cv2.fillPoly(over, [pts - off], OBST, cv2.LINE_AA, shift)
                cv2.addWeighted(over, 0.3, sub, 0.7, 0, dst=sub)
                if alpha is not None:
                    cv2.fillPoly(alpha[y0:y1, x0:x1], [pts - off], 255, cv2.LINE_AA, shift)
            cv2.polylines(rgb, [pts], True, OBST, lw, cv2.LINE_AA, shift)
            if alpha is not None:
                cv2.polylines(alpha, [pts], True, 255, lw, cv2.LINE_AA, shift)
    for a in fields:
        for r in a["rings"]:
            pts = np.round(to_px(r) * (1 << shift)).astype(np.int32)
            cv2.polylines(rgb, [pts], True, FIELD, lw + 1, cv2.LINE_AA, shift)
            if alpha is not None:
                cv2.polylines(alpha, [pts], True, 255, lw + 1, cv2.LINE_AA, shift)
    if not labels or not fields:
        return
    th = max(12, int(round(longest * LABEL_FRAC.get(label_size, LABEL_FRAC["small"]))))
    font = _font(th)
    measure = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    for a in fields:
        ring = to_px(a["rings"][0])
        if ring[:, 0].max() < 0 or ring[:, 0].min() > w or ring[:, 1].max() < 0 or ring[:, 1].min() > h:
            continue
        cx, cy = _label_spot(ring)
        text = a["name"]
        if acres:
            ac = float(area_stats(a)["ac"])
            text += "\n%s ac" % (("%.1f" % ac) if ac < 100 else "{:,.0f}".format(ac))
        bb = measure.multiline_textbbox((0, 0), text, font=font, align="center", spacing=th // 5)
        tw, tht = bb[2] - bb[0], bb[3] - bb[1]
        pad = max(3, th // 4)
        x0, y0 = cx - tw / 2 - pad, cy - tht / 2 - pad
        # only the label's own box goes through PIL (a full-size copy would double the memory)
        bx0, by0 = max(0, int(math.floor(x0)) - 2), max(0, int(math.floor(y0)) - 2)
        bx1, by1 = min(w, int(math.ceil(x0 + tw + 2 * pad)) + 3), min(h, int(math.ceil(y0 + tht + 2 * pad)) + 3)
        if bx1 <= bx0 or by1 <= by0:
            continue
        img = Image.fromarray(rgb[by0:by1, bx0:bx1])
        d = ImageDraw.Draw(img)
        lx, ly = x0 - bx0, y0 - by0
        d.rounded_rectangle([lx, ly, lx + tw + 2 * pad, ly + tht + 2 * pad], radius=max(2, th // 6), fill=FIELD)
        d.multiline_text((lx + pad - bb[0], ly + pad - bb[1]), text, font=font, fill=FIELD_INK, align="center",
                         spacing=th // 5)
        rgb[by0:by1, bx0:bx1] = np.asarray(img)
        if alpha is not None:
            m = Image.new("L", (bx1 - bx0, by1 - by0), 0)
            ImageDraw.Draw(m).rounded_rectangle([lx, ly, lx + tw + 2 * pad, ly + tht + 2 * pad],
                                                radius=max(2, th // 6), fill=255)
            np.maximum(alpha[by0:by1, bx0:bx1], np.asarray(m), out=alpha[by0:by1, bx0:bx1])


def _credit(rgb, alpha, text):
    """Small credit line in the bottom-right corner (required for Esri imagery)."""
    from PIL import Image, ImageDraw
    h, w = rgb.shape[:2]
    px = max(10, int(round(max(w, h) * 0.009)))
    font = _font(px)
    bb = ImageDraw.Draw(Image.new("RGB", (1, 1))).textbbox((0, 0), text, font=font)
    tw, th = bb[2] - bb[0], bb[3] - bb[1]
    pad = max(3, px // 3)
    x0, y0 = w - tw - 3 * pad, h - th - 3 * pad
    cx, cy = max(0, x0), max(0, y0)               # only this corner goes through PIL
    img = Image.fromarray(rgb[cy:h, cx:w])
    d = ImageDraw.Draw(img)
    d.rectangle([x0 - cx, y0 - cy, w - pad - cx, h - pad - cy], fill=(255, 255, 255))
    d.text((x0 - cx + pad - bb[0], y0 - cy + pad - bb[1]), text, font=font, fill=(40, 40, 40))
    rgb[cy:h, cx:w] = np.asarray(img)
    if alpha is not None:
        alpha[cy:h - pad + 1, cx:w - pad + 1] = 255


def _write_png(path, rgb, alpha):
    """RGBA PNG written a strip at a time (no full-size RGBA copy in memory)."""
    h, w = rgb.shape[:2]
    def chunk(f, kind, data):
        f.write(struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff))
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n")
        chunk(f, b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
        z = zlib.compressobj(6)
        for y0 in range(0, h, 256):
            y1 = min(h, y0 + 256)
            px = np.empty((y1 - y0, w, 4), np.uint8)
            px[..., :3] = rgb[y0:y1]
            px[..., 3] = alpha[y0:y1]
            row = px.reshape(y1 - y0, w * 4)
            sub = row.copy()
            sub[:, 4:] -= row[:, :-4]             # PNG "Sub" filter: each byte minus the one a pixel left
            data = np.empty((y1 - y0, w * 4 + 1), np.uint8)
            data[:, 0] = 1
            data[:, 1:] = sub
            out = z.compress(data.tobytes())
            if out:
                chunk(f, b"IDAT", out)
        chunk(f, b"IDAT", z.flush())
        chunk(f, b"IEND", b"")


def make(path, extent, long_px, fmt="jpeg", ortho_path=None, native_gsd=None, areas=None, labels=False,
         acres=False, label_size="small", basemap=None, crs_wkt=None, jpeg_quality=90):
    """Write the snapshot to path (extension decides nothing; fmt does). extent in UTM metres.
    basemap: (cache_dir, origin, r0) to put the satellite map behind, or None.
    Returns {"path", "w", "h", "gsd", "basemap": bool}."""
    s, w, h = plan_size(extent, long_px, native_gsd)
    png = fmt == "png"
    if png:
        canvas = np.zeros((h, w, 3), np.uint8)
        alpha = np.zeros((h, w), np.uint8)
    else:
        canvas = np.full((h, w, 3), 255, np.uint8)   # white around the mosaic (prints cleanly)
        alpha = None
    base = None
    if basemap:
        try:
            base = _basemap(basemap[0], basemap[1], basemap[2], extent, s, w, h,
                            source=basemap[3] if len(basemap) > 3 else "naip")
        except Exception:
            base = None
    used_base = base is not None
    # a strip of rows at a time: satellite map, then the mosaic over it
    for y0 in range(0, h, STRIP):
        y1 = min(h, y0 + STRIP)
        sub = canvas[y0:y1]
        if base is not None:
            brgb, bmask = _basemap_rows(base, w, y0, y1)
            np.copyto(sub, brgb, where=(bmask > 127)[..., None])
            if png:
                np.maximum(alpha[y0:y1], bmask, out=alpha[y0:y1])
            del brgb, bmask
        if ortho_path:
            strip = (extent[0], extent[3] - y1 * s, extent[0] + w * s, extent[3] - y0 * s)
            orgb, omask = _ortho(ortho_path, strip, s, w, y1 - y0)
            np.copyto(sub, orgb, where=(omask > 127)[..., None])
            if png:
                np.maximum(alpha[y0:y1], omask, out=alpha[y0:y1])
            del orgb, omask
    base = None
    if used_base and len(basemap) > 3 and basemap[3] == "esri":
        _credit(canvas, alpha, "Powered by Esri | Imagery: Esri, Vantor, Earthstar Geographics, GIS User Community")
    if areas:
        _draw_areas(canvas, areas, extent, s, labels, acres, label_size, alpha)
    tmp_path = path + ".tmp"
    if png:
        _write_png(tmp_path, canvas, alpha)
    else:
        cv2.cvtColor(canvas, cv2.COLOR_RGB2BGR, dst=canvas)    # in place: no second full-size copy
        # optimized Huffman tables hold every coefficient in memory: only for pictures up to 100 Mpx
        ok, enc = cv2.imencode(".jpg", canvas, [cv2.IMWRITE_JPEG_QUALITY, int(jpeg_quality),
                                                cv2.IMWRITE_JPEG_OPTIMIZE, int(w * h <= 100e6)])
        if not ok:
            raise RuntimeError("Couldn't encode the picture.")
        del canvas
        enc.tofile(tmp_path)
        del enc
    try:
        os.replace(tmp_path, path)
    except OSError:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise
    # world file: where the picture sits on the map (pixel centres), and its coordinate system
    base, ext = os.path.splitext(path)
    wext = {".jpg": ".jgw", ".jpeg": ".jgw", ".png": ".pgw"}.get(ext.lower(), ".wld")
    with open(base + wext, "w") as f:
        f.write("%.6f\n0\n0\n%.6f\n%.4f\n%.4f\n" % (s, -s, extent[0] + s / 2, extent[3] - s / 2))
    if crs_wkt:
        with open(base + ".prj", "w") as f:
            f.write(crs_wkt)
    return {"path": path, "w": w, "h": h, "gsd": s, "basemap": used_base}
