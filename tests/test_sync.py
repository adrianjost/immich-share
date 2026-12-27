"""End-to-end tests against two in-memory mock Immich servers.

Run: python -m unittest discover tests        (needs `requests`)
Set IMMICH_SPEC=<immich-openapi-specs.json> (needs `jsonschema`) to also check every
request body against the official spec, and API key permissions per endpoint.
"""
import base64
import hashlib
import json
import logging
import os
import re
import sys
import tempfile
import threading
import time
import unittest
import uuid
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import sync  # noqa: E402

SPEC = None
if os.environ.get("IMMICH_SPEC"):
    import jsonschema
    with open(os.environ["IMMICH_SPEC"], encoding="utf-8") as f:
        SPEC = json.load(f)

MAIN = {"asset.read", "asset.upload", "person.read", "album.read", "album.create", "albumAsset.create"}
GUEST = {"asset.read", "asset.download", "album.read"}  # viewer of one shared album


class Mock:
    def __init__(self):
        self.assets, self.files, self.meta = {}, {}, {}
        self.albums, self.people = {}, {}      # name -> set/list of asset ids
        self.album_ids, self.person_ids = {}, {}
        self.twin = None                       # name of a second album with the same name
        self.keys = {"main": MAIN, "guest": GUEST}
        self.problems, self.uploads, self.fail_upload, self.fail_album = [], 0, False, False
        mock = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_GET(self): mock.handle(self, "GET")
            def do_POST(self): mock.handle(self, "POST")
            def do_PUT(self): mock.handle(self, "PUT")

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_port}"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()

    def add(self, name, taken="2026-06-01T10:00:00.000Z", people=(), album=None, data=None, **kw):
        i, data = str(uuid.uuid4()), data or name.encode()
        self.files[i] = data
        self.meta[i] = {}
        self.assets[i] = {
            "id": i, "originalFileName": name, "fileCreatedAt": taken, "fileModifiedAt": taken,
            "checksum": base64.b64encode(hashlib.sha1(data).digest()).decode(),
            "isTrashed": False, "visibility": "timeline", "duration": None,
            "livePhotoVideoId": None, **kw}
        for p in people:
            self.person_ids.setdefault(p, str(uuid.uuid4()))
            self.people.setdefault(p, set()).add(i)
        if album:
            self.album(album).add(i)
        return i

    def album(self, name):
        self.album_ids.setdefault(name, str(uuid.uuid4()))
        return self.albums.setdefault(name, set())

    def names(self, album=None):
        ids = self.albums.get(album, set()) if album else self.assets
        return sorted(self.assets[i]["originalFileName"] for i in ids if i in self.assets)

    def remove(self, name):
        for i in [i for i, a in self.assets.items() if a["originalFileName"] == name]:
            del self.assets[i]
            for s in (*self.albums.values(), *self.people.values()):
                s.discard(i)

    def check(self, method, path, key, body):
        if not SPEC:
            return
        for tpl, ops in SPEC["paths"].items():
            if re.fullmatch(re.sub(r"\{\w+\}", "[^/]+", tpl), path) and method.lower() in ops:
                op = ops[method.lower()]
                break
        else:
            return self.problems.append(f"no endpoint {method} {path}")
        if op.get("x-immich-permission") not in self.keys[key]:
            self.problems.append(f"{key} key lacks {op.get('x-immich-permission')} for {method} {path}")
        if body is None:
            return
        schema = next(iter(op["requestBody"]["content"].values()))["schema"]
        v = jsonschema.Draft202012Validator({**nullable(SPEC), **schema})
        self.problems += [f"{method} {path}: {e.message[:200]}" for e in v.iter_errors(body)]

    def handle(self, h, method):
        u = urlparse(h.path)
        path, q = u.path.removeprefix("/api"), {k: v[0] for k, v in parse_qs(u.query).items()}
        raw = h.rfile.read(int(h.headers.get("Content-Length") or 0))
        ctype, key = h.headers.get("Content-Type", ""), h.headers["x-api-key"]
        body = file = None
        if ctype.startswith("multipart"):
            msg = BytesParser().parsebytes(b"Content-Type: " + ctype.encode() + b"\r\n\r\n" + raw)
            body = {}
            for part in msg.get_payload():
                n = part.get_param("name", header="content-disposition")
                if n == "assetData":
                    file, body[n] = part.get_payload(decode=True), "x"
                else:
                    val = part.get_payload(decode=True).decode()
                    body[n] = json.loads(val) if n in ("duration", "metadata") else val
        elif raw:
            body = json.loads(raw)
        self.check(method, path, key, body)
        code, out = self.route(method, path, q, body, file, key)
        out = out if isinstance(out, bytes) else json.dumps(out).encode()
        h.send_response(code)
        h.send_header("Content-Length", str(len(out)))
        h.end_headers()
        h.wfile.write(out)

    def route(self, method, path, q, body, file, key):
        if path == "/albums" and method == "GET":
            twins = [{"id": str(uuid.uuid4()), "albumName": self.twin}] if self.twin else []
            return 200, [{"id": i, "albumName": n} for n, i in self.album_ids.items()] + twins
        if path == "/albums":
            self.album(body["albumName"])
            return 201, {"id": self.album_ids[body["albumName"]]}
        if path == "/people":
            return 200, {"people": [{"id": i, "name": n} for n, i in self.person_ids.items()],
                         "hasNextPage": False}
        if path == "/search/metadata":
            f, hits = body["filter"], list(self.assets.values())
            if key == "guest" and "albumIds" not in f:
                hits = []
            for field, ids, sets in (("albumIds", self.album_ids, self.albums),
                                     ("personIds", self.person_ids, self.people)):
                if field in f:
                    allowed = set().union(*(sets[n] for n, i in ids.items() if i in f[field]["any"]))
                    hits = [a for a in hits if a["id"] in allowed]
            hits = [a for a in hits if a["visibility"] in f["visibility"]["in"]]
            if f.get("trashedAt") == {"eq": None}:
                hits = [a for a in hits if not a["isTrashed"]]
            if "takenAt" in f:
                hits = [a for a in hits if a["fileCreatedAt"] >= f["takenAt"]["gte"]]
            at = int(body.get("cursor", 0))  # page size 2, to exercise paging
            nxt = str(at + 2) if at + 2 < len(hits) else None
            return 200, {"assets": {"items": hits[at:at + 2], "nextCursor": nxt}}
        if path == "/assets":
            self.uploads += 1
            if self.fail_upload:
                return 500, {"message": "boom"}
            sha = base64.b64encode(hashlib.sha1(file).digest()).decode()
            for a in self.assets.values():
                if a["checksum"] == sha:
                    return 200, {"id": a["id"], "status": "duplicate"}
            live = body.get("livePhotoVideoId")
            i = self.add(body["filename"], body["fileCreatedAt"], data=file, livePhotoVideoId=live,
                         duration=body.get("duration"))
            if live:
                self.assets[live]["visibility"] = "hidden"
            self.meta[i] = {m["key"]: m["value"] for m in body.get("metadata", [])}
            return 201, {"id": i, "status": "created"}
        if m := re.fullmatch(r"/albums/([^/]+)/assets", path):
            if self.fail_album:
                return 500, {"message": "boom"}
            name = next(n for n, i in self.album_ids.items() if i == m[1])
            out = []
            for i in body["ids"]:
                err = ("no_permission" if i not in self.assets else
                       "duplicate" if i in self.albums[name] else None)
                if not err:
                    self.albums[name].add(i)
                out.append({"id": i, "success": not err, **({"error": err} if err else {})})
            return 200, out
        if m := re.fullmatch(r"/assets/([^/]+)(/\w+)?", path):
            if m[1] not in self.assets:
                return 400, {"message": "Not found or no asset.read access"}
            if m[2] == "/original":
                return 200, self.files[m[1]]
            if m[2] == "/metadata":
                return 200, [{"key": k, "value": v} for k, v in self.meta[m[1]].items()]
            return 200, self.assets[m[1]]
        return 404, {}


def nullable(o):
    """OpenAPI 3.0 `nullable: true` (used by the 3.x spec) -> JSON Schema."""
    if isinstance(o, list):
        return [nullable(x) for x in o]
    if isinstance(o, dict):
        o = {k: nullable(v) for k, v in o.items()}
        if o.get("nullable") is True and isinstance(o.get("type"), str):
            o["type"] = [o["type"], "null"]
    return o


class SyncTest(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.a, self.b = Mock(), Mock()   # Alice, Bob
        self.dba, self.dbb = sync.open_db(":memory:"), sync.open_db(":memory:")

    def tearDown(self):
        for x in (self.a, self.b):
            x.close()
            self.assertEqual(x.problems, [])
        self.dba.close()
        self.dbb.close()

    def run_side(self, me, other, db, them, i_am, **kw):
        cfg = {"albums": [f"→ {i_am}"], "people": [], "share_people": [them],
               "share_album": f"→ {them}", "local_album": f"From {them}",
               "since": "2026-01-01T00:00:00.000Z", "dry_run": False, "tmp_dir": None, **kw}
        return sync.run_once(sync.Immich(other.url, "guest", "remote"),
                             sync.Immich(me.url, "main", "local"), db, cfg)

    def alice(self, **kw): return self.run_side(self.a, self.b, self.dba, "Bob", "Alice", **kw)
    def bob(self, **kw): return self.run_side(self.b, self.a, self.dbb, "Alice", "Bob", **kw)

    def test_faces_and_manual_photos_arrive(self):
        for i in range(5):
            self.a.add(f"face{i}.jpg", people=["Bob"])
        self.a.add("oldface.jpg", "2019-01-01T00:00:00.000Z", people=["Bob"])
        self.a.add("oldmanual.jpg", "2019-01-01T00:00:00.000Z", album="→ Bob")
        self.a.add("private.jpg")
        self.a.add("locked.jpg", album="→ Bob", visibility="locked")
        self.a.add("trashed.jpg", album="→ Bob", isTrashed=True)
        self.assertTrue(self.alice())
        self.assertTrue(self.bob())
        want = sorted([f"face{i}.jpg" for i in range(5)] + ["oldmanual.jpg"])
        self.assertEqual(self.b.names("From Alice"), want)
        self.assertEqual(self.b.names(), want)

    def test_deletions_not_synced_either_way(self):
        self.a.add("x.jpg", people=["Bob"])
        self.a.add("y.jpg", people=["Bob"])
        self.alice(); self.bob()
        self.b.remove("x.jpg")            # receiver deletes: must not come back
        self.a.remove("y.jpg")            # sender deletes: receiver keeps it
        self.alice(); self.bob(); self.alice()
        self.assertEqual(self.b.names(), ["y.jpg"])
        self.assertEqual(self.a.names(), ["x.jpg"])
        self.a.remove("x.jpg")            # re-uploaded under a new id: still not pulled again
        self.a.add("x.jpg", people=["Bob"])
        self.alice(); self.bob()
        self.assertEqual(self.b.names(), ["y.jpg"])

    def test_no_echo(self):
        self.a.add("both.jpg", people=["Bob", "Alice"])
        self.alice(); self.bob()
        copy = next(iter(self.b.assets))  # his Immich recognises Alice on the copy
        self.b.person_ids["Alice"] = str(uuid.uuid4())
        self.b.people["Alice"] = {copy}
        self.b.album("→ Alice").add(copy)  # ...or he even adds it by hand
        self.a.remove("both.jpg")
        self.bob(); self.alice()
        self.assertEqual(self.a.names(), [])

    def test_removed_from_share_album_stays_out(self):
        i = self.a.add("wrongface.jpg", people=["Bob"])
        self.alice()
        self.a.album("→ Bob").discard(i)
        self.alice(); self.bob()
        self.assertEqual(self.b.names(), [])

    def test_live_photo_and_video(self):
        v = self.a.add("live.mov", visibility="hidden", duration=1500)
        self.a.add("live.heic", album="→ Bob", livePhotoVideoId=v)
        self.a.add("clip.mp4", album="→ Bob", duration=9000)
        self.bob()
        got = {x["originalFileName"]: x for x in self.b.assets.values()}
        self.assertEqual(got["live.heic"]["livePhotoVideoId"], got["live.mov"]["id"])
        self.assertEqual(got["live.mov"]["visibility"], "hidden")
        self.assertEqual(got["clip.mp4"]["duration"], 9000)
        self.assertEqual(self.b.names("From Alice"), ["clip.mp4", "live.heic"])

    def test_failures_are_retried(self):
        self.a.add("x.jpg", album="→ Bob")
        self.b.fail_upload = True
        self.bob()
        self.assertEqual(self.b.names(), [])
        self.b.fail_upload, self.b.fail_album = False, True
        self.assertFalse(self.bob())
        self.assertEqual(self.b.names("From Alice"), [])
        self.b.fail_album = False
        self.assertTrue(self.bob())
        self.assertEqual(self.b.names("From Alice"), ["x.jpg"])
        self.assertEqual(self.b.uploads, 2)

    def test_crash_between_upload_and_state(self):
        self.a.add("x.jpg", album="→ Bob")
        real, sync.mark = sync.mark, lambda *a: (_ for _ in ()).throw(KeyboardInterrupt)
        try:
            with self.assertRaises(KeyboardInterrupt):
                self.bob()
        finally:
            sync.mark = real
        self.bob()
        self.assertEqual(self.b.names("From Alice"), ["x.jpg"])

    def test_already_owned_photo_is_left_alone(self):
        self.a.add("x.jpg", album="→ Bob", data=b"same")
        self.b.add("mine.jpg", data=b"same")
        self.bob()
        self.assertEqual(self.b.names(), ["mine.jpg"])
        self.assertEqual(self.b.names("From Alice"), [])

    def test_ids_instead_of_names(self):
        self.a.add("face.jpg", people=["Bob"])
        self.a.album("→ Bob"); self.b.album("From Alice")
        share, person = self.a.album_ids["→ Bob"], self.a.person_ids["Bob"]
        self.alice(share_people=[person.upper()], share_album=share)
        self.bob(albums=[share.upper()], local_album=self.b.album_ids["From Alice"])
        self.assertEqual(self.b.names("From Alice"), ["face.jpg"])

    def test_unknown_album_id_is_an_error_not_a_new_album(self):
        self.a.add("face.jpg", people=["Bob"])
        self.assertFalse(self.alice(share_album=str(uuid.uuid4())))
        self.assertEqual(self.a.albums, {})

    def test_ambiguous_album_name_is_refused(self):
        self.a.add("x.jpg", album="→ Bob")
        self.a.twin = "→ Bob"
        self.assertFalse(self.bob())
        self.assertEqual(self.b.names(), [])

    def test_dry_run_changes_nothing(self):
        self.a.add("x.jpg", people=["Bob"])
        self.a.add("y.jpg", album="→ Bob")
        self.alice(dry_run=True); self.bob(dry_run=True)
        self.assertEqual((self.a.names("→ Bob"), self.b.names()), (["y.jpg"], []))
        self.alice(); self.bob()
        self.assertEqual(self.b.names(), ["x.jpg", "y.jpg"])

    def test_remote_down_does_not_block_sharing(self):
        self.a.add("x.jpg", people=["Bob"])
        real, self.b.url = self.b.url, "http://127.0.0.1:1"
        self.assertFalse(self.alice())
        self.b.url = real
        self.assertEqual(self.a.names("→ Bob"), ["x.jpg"])


class ConfigTest(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "config.env")

    def tearDown(self):
        self.dir.cleanup()

    def write(self, text):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(text)

    def test_example_config_is_valid(self):
        example = os.path.join(os.path.dirname(__file__), "..", "config.example.env")
        with open(example, encoding="utf-8") as f:
            text = f.read()
        self.write(text)
        with self.assertRaises(sync.ConfigError):   # keys are still empty
            sync.load_config(self.path)
        self.write(text.replace("_API_KEY=", "_API_KEY=k"))
        cfg = sync.load_config(self.path)
        self.assertEqual((cfg["share_people"], cfg["share_album"], cfg["albums"], cfg["dry_run"]),
                         (["Bob"], "→ Bob", ["→ Alice"], True))

    def test_parsing(self):
        self.write("# c\nA=x # note\nB=\"y # z\"\nC=\nD=a#b\nE= # only a note\n")
        self.assertEqual(sync.read_config_file(self.path),
                         {"A": "x", "B": "y # z", "C": "", "D": "a#b", "E": ""})

    def test_wait_ends_early_on_change(self):
        self.write("A=1")
        seen = sync.fingerprint(self.path)
        threading.Timer(0.3, self.write, ["A=2"]).start()
        start = time.monotonic()
        sync.wait(30, self.path, seen, poll=0.1)
        self.assertLess(time.monotonic() - start, 10)


if __name__ == "__main__":
    unittest.main()
