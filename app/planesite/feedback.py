"""Send a user's suggestion to Edko through the imagery relay (POST /v1/feedback), which emails it.

Without internet the message waits in data_dir/feedback_outbox and goes the next time PlaneSite
starts with a connection, so feedback written in the field isn't lost.
"""
import glob
import json
import os
import platform
import threading
import time
import urllib.error
import urllib.request

from . import __version__

MAX_MESSAGE = 8000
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
    data = json.dumps(item).encode("utf-8")
    req = urllib.request.Request(base + "/v1/feedback", data=data, method="POST",
                                 headers=dict(esri._UA, **{"Content-Type": "application/json"}))
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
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


def send(message, name="", email="", context=""):
    """{"sent": True} or {"queued": True} (no connection: it goes later)."""
    message = (message or "").strip()
    if not message:
        raise FeedbackError("Write a message first.")
    if len(message) > MAX_MESSAGE:
        raise FeedbackError("The message is too long (at most %d characters)." % MAX_MESSAGE)
    if context:
        message += "\n\n[" + context.strip()[:300] + "]"
    item = {"message": message, "name": (name or "").strip()[:100], "email": (email or "").strip()[:200],
            "version": __version__, "os": _os_name(), "written": time.strftime("%Y-%m-%d %H:%M")}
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
