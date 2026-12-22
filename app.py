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

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

import cleanup
import speech

STATIC = Path(__file__).parent / "static"
MAX_BYTES = 20 * 1024 * 1024
MAX_SECONDS = 600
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
            return JSONResponse({"detail": "That file is over 20 MB. Try a shorter or compressed recording."}, 413)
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


@app.post("/api/notes")
def create_note(request: Request, audio: UploadFile = File(...), names: str = Form("[]")):
    pairs = read_names(names)
    ext = Path(audio.filename or "").suffix.lower()
    if ext not in EXTENSIONS:
        raise HTTPException(415, "Use a WAV, MP3, M4A, MP4, FLAC, OGG, WebM or AAC file.")
    token = os.getenv("AI_BUILDER_TOKEN", "")
    if not token:
        logging.error("AI_BUILDER_TOKEN is not set")
        raise HTTPException(503, "The service isn't set up yet. Try again later.")
    if not slots.acquire(timeout=20):
        raise HTTPException(503, "The service is busy. Wait a moment, then try again.")
    try:
        with tempfile.NamedTemporaryFile(prefix="note-", suffix=ext) as f:
            size = 0
            while chunk := audio.file.read(1 << 20):
                size += len(chunk)
                if size > MAX_BYTES:
                    raise HTTPException(413, "That file is over 20 MB. Try a shorter or compressed recording.")
                f.write(chunk)
            f.flush()
            path = Path(f.name)
            try:
                seconds, peak = speech.measure(path, MAX_SECONDS + 5)
            except speech.BadAudio:
                raise HTTPException(422, "That file can't be read as audio.")
            if seconds > MAX_SECONDS + 2:
                raise HTTPException(413, "Recordings can be up to 10 minutes long.")
            if peak < speech.SILENCE_PEAK:
                raise HTTPException(422, "No speech was found in the recording.")
            if not limiter.allow(visitor_of(request)):
                raise HTTPException(429, "The usage limit has been reached. Try again later.")
            try:
                transcript = speech.transcribe(path, token, pairs)
            except speech.NoSpeech:
                raise HTTPException(422, "No speech was found in the recording.")
            except RuntimeError:
                raise HTTPException(502, "Transcription didn't work this time. Try again.")
        output = cleanup.clean(transcript, pairs, token)
    finally:
        slots.release()
    warning = ""
    if output is None:
        warning = "Clean-up didn't work this time, so this is the transcript as heard."
    elif len(transcript) >= 80 and len("".join(output.split())) < 0.85 * len("".join(transcript.split())):
        warning = "The text is much shorter than the transcript. Check that nothing is missing."
    return {"transcript": transcript, "output": output or transcript, "warning": warning}


@app.get("/health")
def health(request: Request):
    return {"ok": True, "proxy_hops": len(forwarded(request)), "you": visitor_of(request)}


@app.get("/settings")
def settings():
    return FileResponse(STATIC / "settings.html")


app.mount("/", StaticFiles(directory=STATIC, html=True))
