#!/usr/bin/env python3
"""Add-only photo sharing between two Immich servers. Each run does two things:

1. SHARE (your own Immich): photos showing SHARE_PEOPLE are added to your
   SHARE_ALBUM. You can also put photos in that album by hand.
2. PULL (other Immich -> yours): photos in REMOTE_ALBUMS (and optionally photos
   showing REMOTE_PEOPLE) are copied into your Immich, into LOCAL_ALBUM.

Never deletes anything. Everything handled is recorded in a SQLite state file,
so a photo you delete is never pulled again, and a photo you take out of the
share album is never put back. Copies carry an asset-metadata marker (key
"immich-share-sync"); marked photos are never shared or pulled back.

Uses the search API with filter + cursor (Immich 3.4.3 and 4.0.1 specs).
"""
import json
import logging
import os
import sqlite3
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone

import requests

MARKER_KEY = "immich-share-sync"
log = logging.getLogger("immich-share")


class ConfigError(Exception):
    pass


def read_config_file(path):
    """Parse KEY=VALUE lines. Returns {} if the file doesn't exist."""
    values = {}
    try:
        with open(path, encoding="utf-8-sig") as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        return values
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = (x.strip() for x in line.split("=", 1))
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        elif val.startswith("#"):
            val = ""
        else:
            val = val.split(" #", 1)[0].rstrip()
        values[key] = val
    return values


def load_config(path):
    """Settings from the config file; anything missing there comes from the environment."""
    values = {**os.environ, **read_config_file(path)}

    def text(name, default=""):
        return values.get(name) or default

    def names(name):
        return [x.strip() for x in text(name).split(",") if x.strip()]

    missing = [n for n in ("LOCAL_URL", "LOCAL_API_KEY", "REMOTE_URL", "REMOTE_API_KEY")
               if not text(n)]
    if missing:
        raise ConfigError(f"missing {', '.join(missing)}")
    dry_run = text("DRY_RUN", "true").lower()
    if dry_run not in ("1", "true", "yes", "0", "false", "no"):
        raise ConfigError("DRY_RUN must be true or false")
    try:
        interval = int(text("INTERVAL", "900"))
    except ValueError:
        raise ConfigError("INTERVAL must be a number of seconds") from None
    cfg = {
        "local_url": text("LOCAL_URL"), "local_key": text("LOCAL_API_KEY"),
        "remote_url": text("REMOTE_URL"), "remote_key": text("REMOTE_API_KEY"),
        "share_people": names("SHARE_PEOPLE"), "share_album": text("SHARE_ALBUM"),
        "albums": names("REMOTE_ALBUMS"), "people": names("REMOTE_PEOPLE"),
        "local_album": text("LOCAL_ALBUM"), "since": text("SINCE"),
        "interval": interval, "dry_run": dry_run in ("1", "true", "yes"),
        "tmp_dir": text("TMP_DIR") or None,
    }
    if not cfg["albums"] and not cfg["people"]:
        raise ConfigError("set REMOTE_ALBUMS and/or REMOTE_PEOPLE")
    return cfg


def fingerprint(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return None


def wait(seconds, path, seen, poll=5):
    """Sleep, but return early once the config file differs from `seen`."""
    end = time.monotonic() + seconds
    while (left := end - time.monotonic()) > 0:
        time.sleep(min(poll, left))
        if fingerprint(path) != seen:
            log.info("Config changed, reloading")
            return


def as_id(value):
    """The normalised ID if the setting is a UUID, else None (then it's a name)."""
    try:
        return str(uuid.UUID(value)) if len(value) == 36 else None
    except ValueError:
        return None


class Immich:
    def __init__(self, url, key, name):
        self.base = url.rstrip("/") + "/api"
        self.name = name
        self.s = requests.Session()
        self.s.headers.update({"x-api-key": key, "Accept": "application/json"})

    def _req(self, method, path, timeout=60, **kw):
        r = self.s.request(method, self.base + path, timeout=timeout, **kw)
        if not r.ok:
            raise RuntimeError(f"{self.name} {method} {path} -> {r.status_code}: {r.text[:300]}")
        return r

    def get(self, path, **kw):
        return self._req("GET", path, **kw).json()

    def post(self, path, **kw):
        return self._req("POST", path, **kw).json()

    def put(self, path, **kw):
        return self._req("PUT", path, **kw).json()

    # --- lookups -----------------------------------------------------------
    def find_album(self, name_or_id):
        """Album ID for a name or ID, or None. Refuses to guess between equal names."""
        wanted = as_id(name_or_id)
        ids = [a["id"] for a in self.get("/albums")
               if (a["id"] == wanted if wanted else a["albumName"] == name_or_id)]
        if len(ids) > 1:
            raise RuntimeError(f"{self.name}: several albums are named {name_or_id!r}, "
                               f"use an ID instead: {', '.join(ids)}")
        return ids[0] if ids else None

    def people_ids(self):
        """Maps every person name and every person ID to a list of person IDs."""
        out, page = {}, 1
        while True:
            data = self.get("/people", params={"page": page, "size": 500, "withHidden": "true"})
            for p in data.get("people", []):
                out[p["id"]] = [p["id"]]
                if p.get("name"):
                    out.setdefault(p["name"], []).append(p["id"])
            if not data.get("hasNextPage"):
                return out
            page += 1

    def search(self, search_filter):
        cursor = None
        while True:
            body = {"filter": search_filter, "size": 500}
            if cursor:
                body["cursor"] = cursor
            data = self.post("/search/metadata", json=body)["assets"]
            yield from data["items"]
            cursor = data.get("nextCursor")
            if not cursor:
                return

    def marker(self, asset_id):
        """The value our marker holds on this asset, or None if it has none."""
        for item in self.get(f"/assets/{asset_id}/metadata"):
            if item["key"] == MARKER_KEY:
                return item["value"]
        return None

    def add_to_album(self, album_id, ids):
        """Add assets to an album; returns the ids that are in it afterwards."""
        ok = set()
        for i in range(0, len(ids), 500):
            for res in self.put(f"/albums/{album_id}/assets", json={"ids": ids[i:i + 500]}):
                if res["success"] or res.get("error") == "duplicate":
                    ok.add(res["id"])
                else:
                    log.warning("%s: could not add %s to album: %s",
                                self.name, res["id"], res.get("error"))
        return ok

    # --- transfer ----------------------------------------------------------
    def download(self, asset_id, dest_path):
        with self.s.get(f"{self.base}/assets/{asset_id}/original", stream=True, timeout=600) as r:
            if not r.ok:
                raise RuntimeError(f"{self.name} download {asset_id} -> {r.status_code}")
            with open(dest_path, "wb") as f:
                for chunk in r.iter_content(1 << 20):
                    f.write(chunk)

    def upload(self, path, asset, live_video_id=None):
        # The marker goes in with the upload, so a copy can never exist without it.
        data = {
            "metadata": json.dumps([{"key": MARKER_KEY, "value": {"remoteId": asset["id"]}}]),
            "filename": asset["originalFileName"],
            "fileCreatedAt": asset["fileCreatedAt"],
            "fileModifiedAt": asset["fileModifiedAt"],
        }
        if asset.get("duration"):
            data["duration"] = asset["duration"]
        if live_video_id:
            data["livePhotoVideoId"] = live_video_id
        with open(path, "rb") as f:
            files = {"assetData": (asset["originalFileName"], f, "application/octet-stream")}
            return self.post("/assets", data=data, files=files, timeout=900)

    def ensure_album(self, name):
        existing = self.find_album(name)
        if existing:
            return existing
        if as_id(name):
            raise RuntimeError(f"{self.name}: album ID {name} not found")
        log.info("Creating album %r", name)
        return self.post("/albums", json={"albumName": name})["id"]


# --- state ---------------------------------------------------------------
def open_db(path):
    db = sqlite3.connect(path)
    db.execute(
        """CREATE TABLE IF NOT EXISTS synced (
               remote_id TEXT PRIMARY KEY,
               checksum  TEXT,
               local_id  TEXT,
               status    TEXT,
               reason    TEXT,
               synced_at TEXT,
               in_album  INTEGER)"""
    )
    db.execute("CREATE TABLE IF NOT EXISTS shared (asset_id TEXT PRIMARY KEY, status TEXT)")
    db.commit()
    return db


def is_synced(db, asset):
    # The checksum also catches a photo that was deleted and re-uploaded remotely.
    return db.execute("SELECT 1 FROM synced WHERE remote_id=? OR checksum=?",
                      (asset["id"], asset.get("checksum"))).fetchone() is not None


def mark(db, asset, local_id, status, reason):
    # in_album=0 means "still has to be added to LOCAL_ALBUM"
    db.execute(
        "INSERT OR REPLACE INTO synced VALUES (?,?,?,?,?,?,?)",
        (asset["id"], asset.get("checksum"), local_id, status, reason,
         datetime.now(timezone.utc).isoformat(), 0 if status == "created" else 1),
    )
    db.commit()


# --- sync ----------------------------------------------------------------
# Never locked/hidden, never trashed (the search returns trashed photos by default).
BASE_FILTER = {"visibility": {"in": ["timeline", "archive"]}, "trashedAt": {"eq": None}}


def search_people(server, names, since):
    """Yield (asset, name) for photos of the named people, taken since `since`."""
    if not names:
        return
    people = server.people_ids()
    for name in names:
        ids = people.get(as_id(name) or name)
        if not ids:
            log.warning("%s: person %r not found (is the face named?)", server.name, name)
            continue
        flt = {**BASE_FILTER, "personIds": {"any": ids}}
        if since:
            flt["takenAt"] = {"gte": since}
        for a in server.search(flt):
            yield a, name


def share_once(local, db, cfg):
    """Put photos of SHARE_PEOPLE into your own SHARE_ALBUM."""
    if not (cfg["share_people"] and cfg["share_album"]):
        return
    todo = {}
    for a, name in search_people(local, cfg["share_people"], cfg["since"]):
        if a["id"] in todo or db.execute(
                "SELECT 1 FROM shared WHERE asset_id=?", (a["id"],)).fetchone():
            continue
        if local.marker(a["id"]) is not None:  # we got it from the other side
            if not cfg["dry_run"]:
                db.execute("INSERT INTO shared VALUES (?,'echo')", (a["id"],))
                db.commit()
            continue
        todo[a["id"]] = a
        if cfg["dry_run"]:
            log.info("[dry-run] would share %s (person:%s)", a.get("originalFileName"), name)
    if not todo or cfg["dry_run"]:
        return
    added = local.add_to_album(local.ensure_album(cfg["share_album"]), list(todo))
    db.executemany("INSERT INTO shared VALUES (?,'added')", [(i,) for i in added])
    db.commit()
    log.info("Shared %d photos via album %r", len(added), cfg["share_album"])


def collect_candidates(remote, cfg):
    candidates = {}  # remote_id -> (asset, reason)

    if cfg["albums"]:
        for name in cfg["albums"]:
            album_id = remote.find_album(name)
            if not album_id:
                log.warning("Remote album %r not found", name)
                continue
            # No date limit here: what is in the album is meant to be shared.
            for a in remote.search({**BASE_FILTER, "albumIds": {"any": [album_id]}}):
                candidates.setdefault(a["id"], (a, f"album:{name}"))

    for a, name in search_people(remote, cfg["people"], cfg["since"]):
        candidates.setdefault(a["id"], (a, f"person:{name}"))

    return candidates


def transfer(remote, local, asset, tmp):
    live_local = None
    vid = asset.get("livePhotoVideoId")
    if vid:
        vmeta = remote.get(f"/assets/{vid}")
        vpath = os.path.join(tmp, "live_" + vid)
        remote.download(vid, vpath)
        live_local = local.upload(vpath, vmeta)["id"]
    path = os.path.join(tmp, asset["id"])
    remote.download(asset["id"], path)
    res = local.upload(path, asset, live_local)
    if res["status"] == "duplicate" and local.marker(res["id"]) == {"remoteId": asset["id"]}:
        res["status"] = "created"  # our own upload from a run that was interrupted
    return res


def flush_album(local, db, cfg):
    """Add copied photos to LOCAL_ALBUM; whatever fails is retried next run."""
    ids = [i for (i,) in db.execute("SELECT local_id FROM synced WHERE in_album=0")]
    if not ids or not cfg["local_album"] or cfg["dry_run"]:
        return
    local.add_to_album(local.ensure_album(cfg["local_album"]), ids)
    # Per-photo refusals (e.g. you already deleted it) are logged, not retried.
    db.executemany("UPDATE synced SET in_album=1 WHERE local_id=?", [(i,) for i in ids])
    db.commit()
    log.info("Added %d photos to local album %r", len(ids), cfg["local_album"])


def pull_once(remote, local, db, cfg):
    candidates = collect_candidates(remote, cfg)
    todo = [(a, r) for a, r in candidates.values() if not is_synced(db, a)]
    log.info("%d candidates on remote, %d new", len(candidates), len(todo))

    for asset, reason in todo:
        name = asset.get("originalFileName", asset["id"])
        try:
            echo = remote.marker(asset["id"]) is not None
        except Exception as e:
            log.error("check failed %s: %s", name, e)
            continue
        if echo:  # the remote got it from us; don't bounce it back
            log.info("skip %s (came from us)", name)
            if not cfg["dry_run"]:
                mark(db, asset, None, "skipped", "echo")
            continue
        if cfg["dry_run"]:
            log.info("[dry-run] would sync %s (%s)", name, reason)
            continue
        try:
            with tempfile.TemporaryDirectory(dir=cfg["tmp_dir"]) as tmp:
                res = transfer(remote, local, asset, tmp)
        except Exception as e:  # leave unrecorded -> retried next run
            log.error("failed %s: %s", name, e)
            continue
        mark(db, asset, res["id"], res.get("status"), reason)
        log.info("%s %s (%s)", res.get("status"), name, reason)

    flush_album(local, db, cfg)


def run_once(remote, local, db, cfg):
    """Both halves run independently, so one server being down can't block the other half."""
    ok = True
    for step, fn, args in (("share", share_once, (local, db, cfg)),
                           ("pull", pull_once, (remote, local, db, cfg))):
        try:
            fn(*args)
        except Exception as e:
            log.error("%s failed: %s", step, e)
            ok = False
    return ok


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    path = os.environ.get("CONFIG_FILE", "/data/config.env")
    db = open_db(os.environ.get("STATE_DB", "/data/state.db"))
    while True:
        seen = fingerprint(path)
        try:
            cfg = load_config(path)
        except (ConfigError, OSError, UnicodeDecodeError) as e:
            log.error("Config problem in %s: %s. Waiting for a change.", path, e)
            wait(900, path, seen)
            continue
        if cfg["dry_run"]:
            log.info("DRY_RUN is on: nothing will be changed")
        ok = run_once(Immich(cfg["remote_url"], cfg["remote_key"], "remote"),
                      Immich(cfg["local_url"], cfg["local_key"], "local"), db, cfg)
        if cfg["interval"] <= 0:
            sys.exit(0 if ok else 1)
        wait(cfg["interval"], path, seen)


if __name__ == "__main__":
    main()
