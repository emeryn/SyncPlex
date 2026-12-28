"""Subscriptions: keep downloading what matches, from every server shared with the owner.

- series: one show on one server. Each run queues the episodes that are not on disk yet.
- regex: a pattern matched against movie and show titles on every shared server. A matching
  movie is queued; a matching show queues all its episodes.

Each item is queued once per subscription: if you delete a file afterwards, it is not fetched again.
Items already on disk are marked the same way, so deleting a file later never brings it back.
"""
import logging
import re
import threading
import time
import uuid

import config
import download_manager as dl
import file_manager as fm
import plex_service as plex
from jsonfile import RecordStore

log = logging.getLogger("syncplex.subscriptions")

MAX_PATTERN_LENGTH = 200
FIRST_RUN_DELAY = 60  # seconds after startup before the first check


class SubscriptionStore(RecordStore):
    @staticmethod
    def public(rec: dict) -> dict:
        return {k: v for k, v in rec.items() if k not in ("token", "seen")}

    def list_for(self, user_id):
        with self.lock:
            return [self.public(r) for r in self.records.values() if r["user_id"] == user_id]

    def snapshot(self):
        with self.lock:
            return [dict(r, seen=list(r["seen"])) for r in self.records.values()]

    def delete(self, sub_id, user_id) -> bool:
        with self.lock:
            rec = self.records.get(sub_id)
            if not rec or rec["user_id"] != user_id:
                return False
            del self.records[sub_id]
            self.save()
            return True


store = SubscriptionStore(config.DATA_DIR / "subscriptions.json")
_run_lock = threading.Lock()


def create(user: dict, kind: str, *, server_id: str = "", key: str = "", pattern: str = ""):
    """`user` is a dict with user_id, username and token. Raises ValueError for invalid input."""
    if kind == "series":
        item = plex.metadata(user["token"], server_id, key)
        if item.get("type") != "show":
            raise ValueError("Only TV shows can be followed as a series")
        title, extra = item.get("title", "Unknown"), {"server_id": server_id, "show_key": str(key), "pattern": ""}
    elif kind == "regex":
        pattern = pattern.strip()
        if not pattern or len(pattern) > MAX_PATTERN_LENGTH:
            raise ValueError(f"The pattern must be between 1 and {MAX_PATTERN_LENGTH} characters")
        try:
            re.compile(pattern, re.IGNORECASE)
        except re.error as e:
            raise ValueError(f"Invalid regular expression: {e}")
        title, extra = pattern, {"server_id": "", "show_key": "", "pattern": pattern}
    else:
        raise ValueError("Unknown subscription type")

    rec = {
        "id": uuid.uuid4().hex[:12],
        "kind": kind,
        "title": title,
        **extra,
        "user_id": user["user_id"],
        "username": user["username"],
        "token": user["token"],
        "enabled": True,
        "created": time.time(),
        "last_run": 0,
        "last_queued": 0,
        "last_error": "",
        "seen": [],  # "server_id:media_key" of every item this subscription has examined (queued or already on disk)
    }
    with store.lock:
        store.records[rec["id"]] = rec
        store.save()
    return store.public(rec)


# ---------------------------------------------------------------- matching

def _queue_missing(sub, token, pairs):
    """Queues the items of (server_id, raw metadata) pairs that this subscription has not examined yet and that are not on disk."""
    seen = set(sub["seen"])
    queued = 0
    for server_id, m in pairs:
        if m.get("type") not in ("movie", "episode"):
            continue
        if not m.get("Media"):
            m = plex.metadata(token, server_id, m["ratingKey"])
        marker = f"{server_id}:{m['ratingKey']}"
        if marker in seen:
            continue
        seen.add(marker)
        sub["seen"].append(marker)
        folder, stem, _ = plex.media_location(m)
        if fm.has_media(folder, stem):
            continue
        if dl.manager.enqueue(server_id, str(m["ratingKey"]), sub["username"], token):
            queued += 1
    return queued


def _expand(token, pairs):
    """Replaces every show with its episodes; movies and episodes are kept as they are."""
    for server_id, m in pairs:
        if m.get("type") == "show":
            for leaf in plex.show_leaves(token, server_id, m["ratingKey"]):
                yield server_id, leaf
        else:
            yield server_id, m


def _record(sub, queued=0, error=""):
    """Writes the outcome of a run back to the stored record (`sub` is a snapshot copy)."""
    with store.lock:
        rec = store.records.get(sub["id"])
        if rec is None:  # deleted while the run was in progress
            return
        rec.update(
            last_run=time.time(),
            last_queued=queued,
            last_error=error[:200],
            seen=list(sub["seen"]),
        )
        store.save()


def _run_series(sub):
    try:
        leaves = plex.show_leaves(sub["token"], sub["server_id"], sub["show_key"])
        queued = _queue_missing(sub, sub["token"], [(sub["server_id"], m) for m in leaves])
        _record(sub, queued)
    except Exception as e:
        log.warning("Subscription %s failed: %s", sub["title"], e)
        _record(sub, error=str(e))


def _run_regex_group(token, subs):
    """Reads each shared library once, and matches every regex subscription of this token against it."""
    compiled = [(sub, re.compile(sub["pattern"], re.IGNORECASE)) for sub in subs]
    matches = {sub["id"]: [] for sub in subs}
    try:
        for server in plex.list_servers(token):
            server_id = server["id"]
            try:
                for lib in plex.list_libraries(token, server_id)["libraries"]:
                    for raw in plex.iter_library(token, server_id, lib["id"]):
                        title = raw.get("title", "")
                        for sub, rx in compiled:
                            if rx.search(title):
                                matches[sub["id"]].append((server_id, raw))
            except plex.PlexError as e:
                log.warning("Skipping server %s: %s", server.get("name"), e)
    except Exception as e:
        log.warning("Could not read the servers of a subscription owner: %s", e)
        for sub in subs:
            _record(sub, error=str(e))
        return

    for sub in subs:
        try:
            queued = _queue_missing(sub, token, _expand(token, matches[sub["id"]]))
            _record(sub, queued)
        except Exception as e:
            log.warning("Subscription %s failed: %s", sub["title"], e)
            _record(sub, error=str(e))


def run_all():
    """Checks every enabled subscription once. Returns how many items were queued."""
    with _run_lock:
        enabled = [s for s in store.snapshot() if s["enabled"]]
        for sub in (s for s in enabled if s["kind"] == "series"):
            _run_series(sub)
        by_token = {}
        for sub in (s for s in enabled if s["kind"] == "regex"):
            by_token.setdefault(sub["token"], []).append(sub)
        for token, subs in by_token.items():
            _run_regex_group(token, subs)
        return sum(s["last_queued"] for s in store.snapshot() if s["enabled"])


def _loop():
    time.sleep(FIRST_RUN_DELAY)
    while True:
        try:
            run_all()
        except Exception:
            log.exception("Subscription run failed")
        time.sleep(config.SUBSCRIPTION_INTERVAL_MINUTES * 60)


def start():
    threading.Thread(target=_loop, daemon=True, name="subscriptions").start()
