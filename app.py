"""VoiceNotesTaking: record or upload a voice memo, get cleaned-up text.

The AI Builder Space key stays on this server. Nothing a user sends is written to a database or log: the audio lives
in a temporary file until the request ends, and saved pairs and name lists stay in the user's browser.
"""
from collections import defaultdict, deque
import json
import logging
import os
from pathlib import Path
import tempfile
import threading
import time
import uuid

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

import cleanup
import speech

STATIC = Path(__file__).parent / "static"
MAX_BYTES = 20 * 1024 * 1024
PIECE_BYTES = 1_000_000
MAX_SECONDS = 600
HEARTBEAT = 8  # seconds
TOO_BIG = "That file is over 20 MB. Try a shorter or compressed recording."
MAX_NAMES = 300
EXTENSIONS = {".wav", ".mp3", ".m4a", ".flac", ".ogg", ".webm", ".mp4", ".aac"}
# Anyone can open the site and every note is billed to the owner's key, so use is capped.
PER_VISITOR_HOUR = int(os.getenv("NOTES_PER_VISITOR_HOUR", "20"))
PER_DAY = int(os.getenv("NOTES_PER_DAY", "200"))
# How many addresses the host's own proxies add to X-Forwarded-For. /health reports the number to set here.
PROXY_HOPS = int(os.getenv("PROXY_HOPS", "0"))

logging.basicConfig(level=logging.INFO)
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
slots = threading.BoundedSemaphore(2)  # the server has 256 MB of memory


class Limiter:
    def __init__(self):
        self.lock, self.day, self.visitors = threading.Lock(), deque(), defaultdict(deque)

    def allow(self, visitor, now=None):
        now = now or time.time()
        with self.lock:
            for key in [k for k, v in self.visitors.items() if v[-1] < now - 3600]:
                del self.visitors[key]
            mine = self.visitors[visitor]
            while mine and mine[0] < now - 3600:
                mine.popleft()
            while self.day and self.day[0] < now - 86400:
                self.day.popleft()
            if len(mine) >= PER_VISITOR_HOUR or len(self.day) >= PER_DAY:
                if not mine:
                    del self.visitors[visitor]
                return False
            mine.append(now)
            self.day.append(now)
            return True


limiter = Limiter()


@app.middleware("http")
async def guard(request: Request, call_next):
    if request.method == "POST":
        length = request.headers.get("content-length", "")
        # A chunked body ignores its declared length, so it could get past the size limit.
        if not length.isdigit() or "transfer-encoding" in request.headers:
            return JSONResponse({"detail": "The upload has no size."}, 411)
        if int(length) > MAX_BYTES + 200_000:
            return JSONResponse({"detail": TOO_BIG}, 413)
    response = await call_next(request)
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Cache-Control"] = "no-store" if request.url.path.startswith("/api") else "no-cache"
    return response


def read_names(value):
    """[[heard, correct], ...] from the browser -> clean pairs."""
    try:
        rows = json.loads(value)
        names = [tuple(" ".join(str(cell).replace("|", " ").split()) for cell in row) for row in rows]
        if len(names) > MAX_NAMES or any(len(n) != 2 or not all(n) or max(map(len, n)) > 80 for n in names):
            raise ValueError
    except (ValueError, TypeError):
        raise HTTPException(400, f"The names list can't be read. Use up to {MAX_NAMES} names of up to 80 characters.")
    return names


def forwarded(request):
    return [a.strip() for a in ",".join(request.headers.getlist("x-forwarded-for")).split(",") if a.strip()]


def visitor_of(request):
    # Visitors can invent the entries on the left; only the last PROXY_HOPS come from the host's proxies.
    chain = forwarded(request)
    return chain[-PROXY_HOPS] if 0 < PROXY_HOPS <= len(chain) else request.client.host


class Uploads:
    """Recordings that arrive in pieces, because the host's proxy refuses requests over 1 MB."""
    IDLE, LIFETIME, OPEN, PER_VISITOR, PIECES = 180, 900, 8, 3, 64

    def __init__(self):
        self.lock, self.items, self.sweeper = threading.Lock(), {}, None

    def add(self, key, index, data, visitor):
        if not data or index >= self.PIECES:
            raise HTTPException(400, "The upload can't be read. Try again.")
        with self.lock:
            self._expire()
            if index == 0 and key not in self.items:
                # Never drop someone else's active upload: people on one network share an address.
                if (len(self.items) >= self.OPEN
                        or sum(v["visitor"] == visitor for v in self.items.values()) >= self.PER_VISITOR):
                    raise HTTPException(503, "The service is busy. Wait a minute, then try again.")
                fd, name = tempfile.mkstemp(prefix="note-")
                os.close(fd)
                now = time.time()
                self.items[key] = {"path": Path(name), "size": 0, "next": 0, "visitor": visitor,
                                   "started": now, "touched": now}
                if not self.sweeper:
                    self.sweeper = threading.Thread(target=self._sweep_forever, daemon=True)
                    self.sweeper.start()
            item = self.items.get(key)
            if not item or index != item["next"]:
                raise HTTPException(409, "The upload was interrupted. Try again.")
            if item["size"] + len(data) > MAX_BYTES:
                self._drop(key)
                raise HTTPException(413, TOO_BIG)
            try:
                with item["path"].open("ab") as f:
                    f.write(data)
            except OSError:
                self._drop(key)
                raise HTTPException(503, "The service is busy. Wait a minute, then try again.")
            item.update(size=item["size"] + len(data), next=index + 1, touched=time.time())

    def take(self, key):
        """Hand over the finished file; the caller deletes it."""
        with self.lock:
            item = self.items.pop(key, None)
        if not item:
            raise HTTPException(409, "The upload was interrupted. Try again.")
        return item["path"]

    def _sweep_forever(self):
        while True:
            time.sleep(15)
            with self.lock:
                self._expire()

    def _expire(self):
        now = time.time()
        for key in [k for k, v in self.items.items()
                    if v["touched"] < now - self.IDLE or v["started"] < now - self.LIFETIME]:
            self._drop(key)

    def _drop(self, key):
        self.items.pop(key)["path"].unlink(missing_ok=True)


uploads = Uploads()


@app.post("/api/pieces/{key}/{index}")
async def add_piece(key: uuid.UUID, index: int, request: Request):
    if int(request.headers["content-length"]) > PIECE_BYTES:
        raise HTTPException(413, "That piece is too big.")
    uploads.add(key, index, await request.body(), visitor_of(request))
    return {"ok": True}


def check_audio(path):
    try:
        seconds, peak = speech.measure(path, MAX_SECONDS + 5)
    except speech.BadAudio:
        raise HTTPException(422, "That file can't be read as audio.")
    if seconds > MAX_SECONDS + 2:
        raise HTTPException(413, "Recordings can be up to 10 minutes long.")
    if peak < speech.SILENCE_PEAK:
        raise HTTPException(422, "No speech was found in the recording.")


def write_note(path, token, pairs):
    try:
        transcript = speech.transcribe(path, token, pairs)
    except speech.NoSpeech:
        return {"detail": "No speech was found in the recording."}
    except RuntimeError:
        return {"detail": "Transcription didn't work this time. Try again."}
    output = cleanup.clean(transcript, pairs, token)
    warning = ""
    if output is None:
        warning = "Clean-up didn't work this time, so this is the transcript as heard."
    elif len(transcript) >= 80 and len("".join(output.split())) < 0.85 * len("".join(transcript.split())):
        warning = "The text is much shorter than the transcript. Check that nothing is missing."
    return {"transcript": transcript, "output": output or transcript, "warning": warning}


@app.post("/api/notes")
def create_note(request: Request, audio: UploadFile | None = File(None), upload: uuid.UUID | None = Form(None),
                filename: str = Form(""), names: str = Form("[]")):
    """Audio comes as one file, or as the `upload` id of pieces already sent.

    A long note can take a minute, and proxies drop connections that stay quiet. So the reply starts at once and
    sends a space every few seconds, which JSON allows, until the result is ready. A failure after that point comes
    as {"detail": ...} with status 200.
    """
    path = uploads.take(upload) if upload else None
    working = False  # once True, the worker frees the slot and deletes the file
    has_slot = False
    try:
        pairs = read_names(names)
        ext = Path(filename if upload else (audio.filename or "") if audio else "").suffix.lower()
        if ext not in EXTENSIONS:
            raise HTTPException(415, "Use a WAV, MP3, M4A, MP4, FLAC, OGG, WebM or AAC file.")
        token = os.getenv("AI_BUILDER_TOKEN", "")
        if not token:
            logging.error("AI_BUILDER_TOKEN is not set")
            raise HTTPException(503, "The service isn't set up yet. Try again later.")
        has_slot = slots.acquire(timeout=20)
        if not has_slot:
            raise HTTPException(503, "The service is busy. Wait a moment, then try again.")
        if path:
            path = path.rename(path.with_suffix(ext))
        else:
            fd, name = tempfile.mkstemp(prefix="note-", suffix=ext)
            path, size = Path(name), 0
            with os.fdopen(fd, "wb") as f:
                while chunk := audio.file.read(1 << 20):
                    size += len(chunk)
                    if size > MAX_BYTES:
                        raise HTTPException(413, TOO_BIG)
                    f.write(chunk)
        check_audio(path)
        if not limiter.allow(visitor_of(request)):
            raise HTTPException(429, "The usage limit has been reached. Try again later.")

        result = {"detail": "Something went wrong. Try again."}

        def work():
            try:
                result_now = write_note(path, token, pairs)
                result.clear()
                result.update(result_now)
            except Exception as e:
                logging.error("note failed: %s", type(e).__name__)
            finally:
                path.unlink(missing_ok=True)
                slots.release()
        worker = threading.Thread(target=work, daemon=True)
        worker.start()
        working = True
    finally:
        if not working:
            if path:
                path.unlink(missing_ok=True)
            if has_slot:
                slots.release()

    def reply():
        while worker.is_alive():
            worker.join(HEARTBEAT)
            if worker.is_alive():
                yield " "
        yield json.dumps(result, ensure_ascii=False)
    return StreamingResponse(reply(), media_type="application/json")


@app.get("/health")
def health(request: Request):
    return {"ok": True, "proxy_hops": len(forwarded(request)), "you": visitor_of(request)}


@app.get("/settings")
def settings():
    return FileResponse(STATIC / "settings.html")


app.mount("/", StaticFiles(directory=STATIC, html=True))
