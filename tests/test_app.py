"""Offline tests: every AI Builder Space call is replaced. Run: .venv/bin/python -B -m unittest discover -s tests"""
import io
import json
import math
from pathlib import Path
import struct
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid
import wave

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from fastapi.testclient import TestClient
import app as server
import cleanup
import speech

KEY = "secret-test-key"


def wav(seconds=1, loud=True):
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setparams((1, 2, 8000, 0, "NONE", None))
        w.writeframes(b"".join(struct.pack("<h", int(9000 * math.sin(i / 5)) if loud else 0) for i in range(8000 * seconds)))
    return out.getvalue()


def reply(text, tokens=50):
    return {"choices": [{"message": {"content": text}}], "usage": {"completion_tokens": tokens}}


class Tests(unittest.TestCase):
    def setUp(self):
        self.web = TestClient(server.app)
        self.heard = "嗯，李雷雷说打开Excel"
        self.sent = {}
        self.before = self.files()

        def engine(path, token, language, terms):
            self.sent.update(token=token, terms=terms)
            return self.heard, 0
        self.model = lambda *a, **k: reply("李雷雷说打开 Excel\n=== EDIT LOG ===\n嗯，\t\tfiller")
        self.enterContext(patch.dict("os.environ", {"AI_BUILDER_TOKEN": KEY}))
        self.enterContext(patch.object(server, "limiter", server.Limiter()))
        self.enterContext(patch.dict(speech.ENGINES, {k: engine for k in speech.ORDER}))
        self.enterContext(patch.object(speech, "api_post", side_effect=lambda *a, **k: self.model(*a, **k)))

    def files(self):
        return set(Path(tempfile.gettempdir()).glob("note-*"))

    def post(self, audio=None, name="a.wav", names=()):
        return self.web.post("/api/notes", files={"audio": (name, wav() if audio is None else audio)},
                             data={"names": json.dumps(names)})

    def test_note_uses_names_and_skill(self):
        r = self.post(names=[["李雷雷", "李蕾蕾"]])
        self.assertEqual(r.json(), {"transcript": "嗯，李蕾蕾说打开Excel", "output": "李蕾蕾说打开 Excel", "warning": ""})
        self.assertEqual(self.sent["terms"], ["李蕾蕾"])
        body = json.loads(speech.api_post.call_args.args[1])
        self.assertIn(cleanup.SKILL, body["messages"][0]["content"])
        self.assertIn("| 李雷雷 | 李蕾蕾 |", body["messages"][0]["content"])

    def test_key_never_reaches_the_browser(self):
        self.assertEqual(self.post().status_code, 200)
        self.assertEqual(self.sent["token"], KEY)
        pages = [self.web.get(p) for p in ("/", "/settings", "/app.js", "/store.js", "/settings.js", "/health")]
        self.model = lambda *a, **k: (_ for _ in ()).throw(RuntimeError(f"HTTP 401: {KEY}"))
        for r in pages + [self.post()]:
            self.assertEqual(r.status_code, 200)
            self.assertNotIn(KEY, r.text + str(r.headers))
            self.assertNotIn("AI_BUILDER_TOKEN", r.text)

    def test_failed_or_cut_off_cleanup_falls_back_to_transcript(self):
        for bad in (reply(None), reply("half a sen"), reply("x\n=== EDIT LOG ===\n", cleanup.MAX_TOKENS)):
            self.model = lambda *a, bad=bad, **k: bad
            r = self.post().json()
            self.assertEqual(r["output"], self.heard)
            self.assertIn("didn't work", r["warning"])

    def test_bad_uploads(self):
        for args, code in (((wav(loud=False),), 422), ((b"not audio",), 422), ((b"x", "a.txt"), 415),
                           ((b"#EXTM3U\n#EXTINF:1,\n/etc/hosts\n", "a.mp3"), 422), ((wav(605),), 413)):
            with self.subTest(code=code, args=args[1:]):
                self.assertEqual(self.post(*args).status_code, code)
        self.assertEqual(self.sent, {})
        self.assertEqual(self.post(b"0" * (server.MAX_BYTES + 300_000)).status_code, 413)
        for names in ("x", [["a"]], [["", "b"]], [["a", "b" * 81]], [["a", "b"]] * 301, 5, [5]):
            self.assertEqual(self.post(names=names).status_code, 400, names)

    def test_limits(self):
        limiter = server.Limiter()
        self.assertEqual(sum(limiter.allow("a", 1000) for _ in range(50)), server.PER_VISITOR_HOUR)
        self.assertTrue(limiter.allow("a", 1000 + 3601))
        self.assertEqual(sum(limiter.allow(str(i), 5000) for i in range(500)), server.PER_DAY - server.PER_VISITOR_HOUR - 1)
        with patch.object(server, "limiter", limiter), patch.object(limiter, "allow", return_value=False):
            self.assertEqual(self.post().status_code, 429)

    def test_engines_fall_back(self):
        def broken(*a):
            raise RuntimeError("down")
        with patch.dict(speech.ENGINES, grok=broken):
            self.assertEqual(self.post().status_code, 200)
        with patch.dict(speech.ENGINES, {k: broken for k in speech.ORDER}):
            self.assertIn("Transcription didn't work", self.post().json()["detail"])

    def test_nothing_is_left_on_disk(self):
        self.post()
        self.post(b"not audio")
        self.assertEqual(self.files(), self.before)

    def test_interrupted_decoding_is_an_error_not_a_shorter_note(self):
        with patch.object(speech, "DECODE_TIMEOUT", 0):
            self.assertEqual(self.post(wav(60)).status_code, 422)

    def test_streamed_upload_matches_its_declared_length(self):
        with tempfile.NamedTemporaryFile(suffix=".wav") as f:
            f.write(wav(20))
            f.flush()
            self.model = lambda path, body, kind, token, timeout, length: {
                "text": str(len(b"".join(body)) == length > len(wav(20)))}
            self.assertEqual(speech.upload_engine("/x")(Path(f.name), KEY, None, ["李蕾蕾"])[0], "True")

    def test_chained_names_cannot_blow_up_the_text(self):
        chain = [(chr(0x4e00 + i), chr(0x4e01 + i) * 2) for i in range(300)]
        self.assertEqual(speech.apply_names("\u4e00", chain), "\u4e01\u4e01")
        self.assertEqual(speech.apply_names("a" * 5000, [("a" * 5, "b" * 80)]), "a" * 5000)
        self.assertEqual(speech.apply_names("好" * 5000, [("好", "b" * 80)]), "好" * 5000)
        self.assertEqual(speech.apply_names("Ann met Anna", [("Ann", "Anna")]), "Anna met Anna")

    def test_chunked_and_oversized_uploads_are_refused(self):
        r = self.web.post("/api/notes", content=wav(), headers={"transfer-encoding": "chunked"})
        self.assertEqual(r.status_code, 411)
        with patch.object(server, "MAX_BYTES", 1000):
            self.assertEqual(self.post(wav(2)).status_code, 413)

    def test_invented_addresses_do_not_reset_the_visitor_limit(self):
        with patch.object(server, "PER_VISITOR_HOUR", 2), patch.object(server, "PROXY_HOPS", 2):
            def send(chain):
                return self.web.post("/api/notes", files={"audio": ("a.wav", wav())}, data={"names": "[]"},
                                     headers={"x-forwarded-for": chain}).status_code
            self.assertEqual([send(f"9.9.9.{i}, 1.1.1.1, 7.7.7.7") for i in range(3)], [200, 200, 429])
            self.assertEqual(send("9.9.9.1, 2.2.2.2, 7.7.7.7"), 200)

    def send_pieces(self, data, size=100_000, key=None, order=None):
        key = key or str(uuid.uuid4())
        parts = [data[i:i + size] for i in range(0, len(data), size)]
        codes = [self.web.post(f"/api/pieces/{key}/{i}", content=parts[i]).status_code for i in order or range(len(parts))]
        return codes, self.web.post("/api/notes", data={"upload": key, "filename": "a.wav", "names": "[]"})

    def test_big_recordings_arrive_in_pieces_and_whole(self):
        audio, seen = wav(30), []
        def engine(path, token, language, terms):
            seen.append(path.read_bytes())
            return self.heard, 0
        with patch.dict(speech.ENGINES, grok=engine):
            codes, r = self.send_pieces(audio)
        self.assertEqual((set(codes), r.json()["output"], seen), ({200}, "李雷雷说打开 Excel", [audio]))
        self.assertEqual(self.files(), self.before)

    def test_broken_or_oversized_pieces_are_refused(self):
        codes, r = self.send_pieces(wav(30), order=[0, 2])
        self.assertEqual(codes, [200, 409])
        self.assertEqual(self.send_pieces(wav(1), key="../../etc/x")[1].status_code, 422)
        self.assertEqual(self.web.post(f"/api/pieces/{uuid.uuid4()}/0", content=b"0" * 1_000_001).status_code, 413)
        with patch.object(server, "MAX_BYTES", 150_000):
            self.assertEqual(self.send_pieces(wav(30))[0][:2], [200, 413])
        self.assertEqual(self.files(), self.before)

    def test_abandoned_pieces_are_deleted_and_active_ones_are_not(self):
        up = server.Uploads()
        for i in range(3):
            up.add(i, 0, b"x", "same network")
        with self.assertRaises(server.HTTPException):
            up.add(3, 0, b"x", "same network")
        self.assertEqual(list(up.items), [0, 1, 2])
        up.items[0]["touched"] -= up.IDLE + 1
        up.items[1]["started"] -= up.LIFETIME + 1
        up.add(3, 0, b"x", "same network")
        self.assertEqual(list(up.items), [2, 3])
        for bad in ((2, 1, b""), (2, 64, b"x")):
            with self.assertRaises(server.HTTPException):
                up.add(*bad, "same network")
        with patch.object(Path, "open", side_effect=OSError), self.assertRaises(server.HTTPException):
            up.add(2, 1, b"x", "same network")
        up.take(3).unlink()
        self.assertEqual((up.items, self.files()), ({}, self.before))

    def test_slow_notes_keep_the_connection_alive(self):
        def slow(*a):
            time.sleep(0.3)
            return self.heard, 0
        with patch.dict(speech.ENGINES, grok=slow), patch.object(server, "HEARTBEAT", 0.05):
            r = self.post()
        self.assertTrue(r.text.startswith("   "))
        self.assertEqual(r.json()["transcript"], self.heard)

    def test_slots_are_freed_after_every_outcome(self):
        def crash(*a, **k):
            raise ValueError
        for _ in range(3):
            self.post(b"not audio")
            with patch.object(cleanup, "clean", crash):
                self.assertIn("went wrong", self.post().json()["detail"])
        self.assertEqual(self.post().status_code, 200)


if __name__ == "__main__":
    unittest.main()
