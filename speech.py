"""Speech to text through AI Builder Space.

Engines are tried in order: grok, realtime, default (recordings over 10 minutes are refused by app.py).
"""
import array
import base64
import json
import logging
import os
import re
import socket
import ssl
import struct
import subprocess
import sys
import threading
import urllib.error
import urllib.request
import uuid

HOST, BASE = "space.ai-builders.com", "/backend"
CHUNK = 9600  # bytes of PCM per websocket frame (~200 ms)
RATE = 24000
SILENCE_PEAK = 500  # of 32767; a recording that never gets louder than this has no speech
TIMEOUT = 90
DECODE_TIMEOUT = 120
ORDER = ["grok", "realtime", "default"]
# Only real audio containers: playlist formats could make ffmpeg open other files or addresses.
FORMATS = "wav,mp3,flac,ogg,aac,mov,mp4,m4a,3gp,3g2,mj2,matroska,webm"
log = logging.getLogger("voicenotes")


# Letters of scripts written with spaces between words (Latin, Greek, Cyrillic), plus digits.
WORD_CHARS = "0-9A-Za-z_\u00c0-\u024f\u0370-\u03ff\u0400-\u04ff"


def apply_names(text, names):
    """Correct every name in one pass. Replaced text is never rescanned: chained rows could double it each time."""
    patterns, corrections = [], []
    for heard, correct in sorted(names, key=lambda n: -len(n[0])):
        # When the correction extends the heard word (Ann -> Anna), don't apply it twice.
        done = "(?!" + re.escape(correct[len(heard):]) + ")" if correct.startswith(heard) and correct != heard else ""
        # Whole-word matching only where words are spaced; Chinese or Japanese names match anywhere.
        before = f"(?<![{WORD_CHARS}])" if re.match(f"[{WORD_CHARS}]", heard[0]) else ""
        after = f"(?![{WORD_CHARS}])" if re.match(f"[{WORD_CHARS}]", heard[-1]) else ""
        patterns.append(f"({before}{re.escape(heard)}{done}{after})")
        corrections.append(correct)
    if not patterns:
        return text
    fixed = re.sub("|".join(patterns), lambda m: corrections[m.lastindex - 1], text)
    return fixed if len(fixed) <= 4 * len(text) + 1000 else text


class BadAudio(Exception):
    """The upload cannot be read as audio."""


def pcm_chunks(path, size, max_seconds=None):
    """Yield PCM16 mono 24 kHz in pieces, so a long recording never sits in memory whole."""
    limit = ["-t", str(max_seconds)] if max_seconds else []
    proc = subprocess.Popen(["ffmpeg", "-v", "error", "-nostdin", "-threads", "1", "-protocol_whitelist", "file",
                             "-format_whitelist", FORMATS, "-i", str(path), "-vn", *limit,
                             "-f", "s16le", "-ar", str(RATE), "-ac", "1", "-"],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    timer = threading.Timer(DECODE_TIMEOUT, proc.kill)
    timer.start()
    try:
        while chunk := proc.stdout.read(size):
            yield chunk
        if proc.wait() < 0:  # stopped partway: an error, or the end of the note would go missing unnoticed
            raise BadAudio()
    finally:
        timer.cancel()
        proc.kill()
        proc.wait()
        proc.stdout.close()


def measure(path, max_seconds):
    """Return (seconds, loudest sample). Silence is found here because engines invent text for silent audio."""
    total = peak = 0
    for chunk in pcm_chunks(path, RATE * 2, max_seconds):
        samples = array.array("h", chunk[:len(chunk) // 2 * 2])
        if sys.byteorder == "big":
            samples.byteswap()
        total += len(samples)
        if samples:
            peak = max(peak, max(samples), -min(samples))
    if not total:
        raise BadAudio()
    return total / RATE, peak


def api_post(path, body, content_type, token, timeout, length=None):
    """`body` is bytes, or an iterable of bytes with its total `length`."""
    req = urllib.request.Request(f"https://{HOST}{BASE}{path}", body, {
        "Authorization": f"Bearer {token}", "Content-Type": content_type,
        "Content-Length": str(len(body) if length is None else length)})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code}: {e.read().decode(errors='replace')[:300]}")


def post_json(path, payload, token, timeout):
    return api_post(path, json.dumps(payload).encode(), "application/json", token, timeout)


def upload_engine(endpoint, send_terms=True):
    """Engines that take a multipart file upload and return {"text", "billing": {"total_cost"}}."""
    def run(path, token, language, terms):
        boundary = uuid.uuid4().hex
        head = b""
        for key, value in (("language", language), ("terms", ",".join(terms) if send_terms else "")):
            if value:
                head += f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode()
        head += (f'--{boundary}\r\nContent-Disposition: form-data; name="audio_file"; filename="{path.name}"\r\n'
                 f'Content-Type: application/octet-stream\r\n\r\n').encode()
        tail = f"\r\n--{boundary}--\r\n".encode()

        def body():
            yield head
            with path.open("rb") as f:
                while block := f.read(1 << 16):
                    yield block
            yield tail
        result = api_post(endpoint, body(), f"multipart/form-data; boundary={boundary}", token, TIMEOUT,
                          len(head) + path.stat().st_size + len(tail))
        return (result.get("text") or "").strip(), (result.get("billing") or {}).get("total_cost")
    return run


class WebSocket:
    """Minimal client-side websocket (RFC 6455) over TLS, standard library only."""

    def __init__(self, path, timeout=120):
        raw = socket.create_connection((HOST, 443), timeout=timeout)
        self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=HOST)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET {path} HTTP/1.1\r\nHost: {HOST}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                           f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            head += self._read(1)
        if b" 101 " not in head.split(b"\r\n")[0]:
            raise RuntimeError("websocket handshake failed: " + head.split(b"\r\n")[0].decode(errors="replace"))

    def _read(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise EOFError("connection closed")
            buf += chunk
        return buf

    def send(self, opcode, payload):
        n, mask = len(payload), os.urandom(4)
        if n < 126:
            hdr = bytes([0x80 | opcode, 0x80 | n])
        elif n < 65536:
            hdr = bytes([0x80 | opcode, 0x80 | 126]) + struct.pack(">H", n)
        else:
            hdr = bytes([0x80 | opcode, 0x80 | 127]) + struct.pack(">Q", n)
        self.sock.sendall(hdr + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def recv_json(self):
        data = b""
        while True:
            b1, b2 = self._read(2)
            opcode, n = b1 & 0x0F, b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            payload = self._read(n)
            if opcode == 9:                      # ping -> pong
                self.send(10, payload)
            elif opcode == 8:
                raise EOFError("server closed the connection")
            elif opcode in (0, 1, 2):
                data += payload
                if b1 & 0x80:
                    return json.loads(data)

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


def realtime_engine(path, token, language, terms):
    """gpt-realtime over a websocket: ticket -> stream PCM16 mono 24 kHz -> commit."""
    payload = {"model": "gpt-realtime", "vad": False,
               "prompt": "Transcribe in English. Do not translate." if language == "en"
               else "Transcribe in the language spoken. Do not translate."}
    if language:
        payload["language"] = language
    if terms:
        payload["terms"] = terms
    session = api_post("/v1/audio/realtime/sessions", json.dumps(payload).encode(), "application/json", token, 60)
    ws = WebSocket(BASE + session["ws_url"])
    text, cost = "", None
    try:
        while True:
            msg = ws.recv_json()
            if msg["type"] == "session_ready":
                break
            if msg["type"] == "error":
                raise RuntimeError(f"{msg.get('code')}: {msg.get('message')}")
        for chunk in pcm_chunks(path, CHUNK):
            ws.send(2, chunk)
        ws.send(1, json.dumps({"type": "commit"}).encode())
        while True:
            try:
                msg = ws.recv_json()
            except (EOFError, OSError):
                if text:          # transcript arrived; only the usage message is missing
                    break
                raise
            if msg["type"] == "transcript_completed":
                text = msg["text"]
                ws.sock.settimeout(15)  # usage may follow; don't wait long for it
            elif msg["type"] == "usage":
                cost = msg.get("estimated_cost_usd")
                break
            elif msg["type"] == "error":
                raise RuntimeError(f"{msg.get('code')}: {msg.get('message')}")
    finally:
        ws.close()
    return text.strip(), cost


ENGINES = {
    "grok": upload_engine("/v1/audio/grok-transcription"),
    "realtime": realtime_engine,
    "default": upload_engine("/v1/audio/transcriptions"),
}


class NoSpeech(Exception):
    """Every engine answered, and none of them heard any speech."""


def transcribe(path, token, names):
    """Return the first non-empty transcript, with the user's exact name corrections applied."""
    # The correct spellings double as recognition hints; Grok takes at most 100 of up to 50 characters.
    terms = sorted({c for _, c in names if len(c) <= 50 and not set(c) & set("(,")})[:100]
    failed = False
    for name in ORDER:
        try:
            text, _ = ENGINES[name](path, token, None, terms)
        except Exception as e:
            failed = True
            log.warning("engine %s failed: %s", name, type(e).__name__)
            continue
        if text:
            return apply_names(text, names)
    if failed:
        raise RuntimeError("no engine returned a transcript")
    raise NoSpeech()
