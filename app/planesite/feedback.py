"""Send a user's suggestion to Edko through the imagery relay (POST /v1/feedback), which emails it.

Without internet the message waits in data_dir/feedback_outbox and goes the next time PlaneSite
starts with a connection, so feedback written in the field isn't lost.
"""
import base64
import glob
import json
import struct
import os
import platform
import threading
import time
import urllib.error
import urllib.request

from . import __version__

MAX_MESSAGE = 8000
MAX_FILES = 8
MAX_FILE_BYTES = 12 * 1024 * 1024     # all attachments together (the relay's limit too)
_lock = threading.Lock()


def _outbox():
    from .appwindow import data_dir
    d = os.path.join(data_dir(), "feedback_outbox")
    os.makedirs(d, exist_ok=True)
    return d


def _os_name():
    try:
        if platform.system() == "Darwin":
            return "macOS " + (platform.mac_ver()[0] or "")
        return "%s %s" % (platform.system(), platform.release())
    except Exception:
        return ""


class FeedbackError(Exception):
    pass


def _post(item):
    """Send one item. Returns True, or raises FeedbackError for an answer that retrying won't fix
    and OSError (urllib's errors) when the relay can't be reached."""
    from . import esri
    base = esri.relay_url()
    if not base:
        raise OSError("relay address unknown")
    files = item.get("files") or []
    if files:
        # 4-byte length, the JSON (with each file's name, type and size), then the files' bytes
        blobs = [base64.b64decode(f["data"]) for f in files]
        meta = dict(item, files=[{"name": f["name"], "type": f.get("type") or "application/octet-stream",
                                  "len": len(d)} for f, d in zip(files, blobs)])
        head = json.dumps(meta).encode("utf-8")
        data = struct.pack(">I", len(head)) + head + b"".join(blobs)
        ctype = "application/octet-stream"
    else:
        data = json.dumps(item).encode("utf-8")
        ctype = "application/json"
    req = urllib.request.Request(base + "/v1/feedback", data=data, method="POST",
                                 headers=dict(esri._UA, **{"Content-Type": ctype}))
    try:
        with urllib.request.urlopen(req, timeout=120 if files else 20) as r:
            json.loads(r.read().decode("utf-8") or "{}")
        return True
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read().decode("utf-8")).get("error")
        except Exception:
            msg = None
        if e.code == 429 or e.code >= 500:
            raise OSError(msg or "relay busy (%d)" % e.code)
        raise FeedbackError(msg or "The feedback service refused the message (%d)." % e.code)


def send(message, name="", email="", context="", files=None):
    """files: [{"name", "type", "data": bytes}]. {"sent": True} or {"queued": True} (no connection:
    it goes later)."""
    message = (message or "").strip()
    if not message:
        raise FeedbackError("Write a message first.")
    if len(message) > MAX_MESSAGE:
        raise FeedbackError("The message is too long (at most %d characters)." % MAX_MESSAGE)
    files = list(files or [])
    if len(files) > MAX_FILES:
        raise FeedbackError("Attach at most %d files." % MAX_FILES)
    if sum(len(f["data"]) for f in files) > MAX_FILE_BYTES:
        raise FeedbackError("The attachments are too large together (12 MB at most). Leave some out "
                            "or use smaller screenshots.")
    if context:
        message += "\n\n[" + context.strip()[:300] + "]"
    item = {"message": message, "name": (name or "").strip()[:100], "email": (email or "").strip()[:200],
            "version": __version__, "os": _os_name(), "written": time.strftime("%Y-%m-%d %H:%M")}
    if files:
        item["files"] = [{"name": os.path.basename(str(f.get("name") or "attachment"))[:120],
                          "type": f.get("type") or "application/octet-stream",
                          "data": base64.b64encode(f["data"]).decode("ascii")} for f in files]
    try:
        _post(item)
        threading.Thread(target=flush, daemon=True).start()     # anything older waiting
        return {"sent": True}
    except FeedbackError:
        raise
    except Exception:
        path = os.path.join(_outbox(), "%d.json" % int(time.time() * 1000))
        with open(path, "w", encoding="utf-8") as f:
            json.dump(item, f)
        return {"queued": True}


def waiting():
    try:
        return len(glob.glob(os.path.join(_outbox(), "*.json")))
    except OSError:
        return 0


def flush():
    """Send what's waiting in the outbox (oldest first). Stops at the first connection problem."""
    if not _lock.acquire(blocking=False):
        return
    try:
        for path in sorted(glob.glob(os.path.join(_outbox(), "*.json"))):
            try:
                with open(path, encoding="utf-8") as f:
                    item = json.load(f)
            except (OSError, ValueError):
                _remove(path)
                continue
            try:
                _post(item)
            except FeedbackError:
                pass                     # refused for good (e.g. empty): don't retry forever
            except Exception:
                return
            _remove(path)
    finally:
        _lock.release()


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass
