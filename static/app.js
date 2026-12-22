import { namesText, parseNames, savePair, savingOn, setSaving } from "./store.js";

const $ = (id) => document.getElementById(id);
const MAX_SECONDS = 600, MAX_BYTES = 20 * 1024 * 1024, PIECE_BYTES = 800_000;
let recorder = null, note = null, lastAudio = null, busy = false, startedAt = 0, frame = 0, audioContext = null;

const say = (text, isError = false) => {
  $("status").textContent = text;
  $("status").classList.toggle("error", isError);
};

function setBusy(on) {
  busy = on;
  $("record").disabled = $("file").disabled = on;
  $("status").classList.toggle("working", on);
}

// ---------- recording ----------
async function startRecording() {
  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio: true });
  } catch (e) {
    say(e.name === "NotAllowedError"
      ? "The microphone is blocked. Allow it in your browser's site settings, or upload a file."
      : "No microphone was found. You can upload a file instead.", true);
    return;
  }
  const type = ["audio/webm;codecs=opus", "audio/mp4", "audio/ogg;codecs=opus"].find((t) => MediaRecorder.isTypeSupported(t));
  const chunks = [];
  recorder = new MediaRecorder(stream, { ...(type && { mimeType: type }), audioBitsPerSecond: 64000 });
  recorder.ondataavailable = (e) => chunks.push(e.data);
  recorder.onstop = () => {
    const mime = recorder.mimeType;
    stream.getTracks().forEach((t) => t.stop());
    audioContext.close();
    cancelAnimationFrame(frame);
    recorder = null;
    $("record").classList.remove("on");
    $("record-label").textContent = "Record";
    $("file").disabled = false;
    const ext = mime.includes("mp4") ? "mp4" : mime.includes("ogg") ? "ogg" : "webm";
    send(new Blob(chunks, { type: mime }), `recording.${ext}`);
  };
  audioContext = new AudioContext();
  const analyser = audioContext.createAnalyser();
  analyser.fftSize = 1024;
  audioContext.createMediaStreamSource(stream).connect(analyser);
  recorder.start();
  startedAt = Date.now();
  $("record").classList.add("on");
  $("record-label").textContent = "Stop";
  $("file").disabled = true;
  $("retry").hidden = true;
  say("Recording. Click Stop when you're done.");
  drawMeter(analyser);
}

function drawMeter(analyser) {
  const canvas = $("meter"), ctx = canvas.getContext("2d"), samples = new Uint8Array(analyser.fftSize);
  const levels = new Array(60).fill(0), step = canvas.width / levels.length;
  let last = 0;
  const draw = (now) => {
    const seconds = Math.floor((Date.now() - startedAt) / 1000);
    $("timer").textContent = `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
    if (seconds >= MAX_SECONDS) return recorder.stop();
    if (now - last > 60) {
      last = now;
      analyser.getByteTimeDomainData(samples);
      levels.push(Math.min(1, Math.max(...samples.map((s) => Math.abs(s - 128))) / 64));
      levels.shift();
      ctx.clearRect(0, 0, canvas.width, canvas.height);
      ctx.fillStyle = getComputedStyle(canvas).color;
      levels.forEach((level, i) => {
        const h = Math.max(4, level * canvas.height);
        ctx.fillRect(i * step + 2, (canvas.height - h) / 2, step - 4, h);
      });
    }
    frame = requestAnimationFrame(draw);
  };
  frame = requestAnimationFrame(draw);
}

// ---------- processing ----------
async function post(url, body) {
  const response = await fetch(url, { method: "POST", body });
  const data = await response.json().catch(() => ({}));
  // A note that fails partway arrives as { detail } with status 200.
  if (!response.ok || data.detail) {
    throw new Error(typeof data.detail === "string" ? data.detail : "Something went wrong. Try again.");
  }
  return data;
}

async function send(blob, filename) {
  if (blob.size > MAX_BYTES) return say("That file is over 20 MB. Try a shorter or compressed recording.", true);
  lastAudio = [blob, filename];
  $("retry").hidden = true;
  setBusy(true);
  say("Transcribing and tidying up…");
  const form = new FormData();
  form.append("names", JSON.stringify(parseNames(namesText()).names));
  try {
    if (blob.size <= PIECE_BYTES) {
      form.append("audio", blob, filename);
    } else {
      // The host refuses requests over 1 MB, so bigger recordings go up in pieces.
      const id = crypto.randomUUID();
      for (let i = 0; i * PIECE_BYTES < blob.size; i++) {
        say(`Uploading… ${Math.round((100 * i * PIECE_BYTES) / blob.size)}%`);
        await post(`/api/pieces/${id}/${i}`, blob.slice(i * PIECE_BYTES, (i + 1) * PIECE_BYTES));
      }
      form.append("upload", id);
      form.append("filename", filename);
      say("Transcribing and tidying up…");
    }
    const data = await post("/api/notes", form);
    note = { id: crypto.randomUUID(), created_at: new Date().toISOString(), ...data };
    $("output").value = data.output;
    $("transcript").textContent = data.transcript;
    $("copy").textContent = "Copy";
    $("result").hidden = false;
    lastAudio = null;
    say(data.warning || "Done. Edit anything you like, then copy.", Boolean(data.warning));
  } catch (e) {
    // The recording is kept in memory so it is not lost.
    say(e instanceof TypeError ? "The connection dropped. Check it, then try again." : e.message, true);
    $("retry").hidden = false;
  } finally {
    setBusy(false);
  }
}

// ---------- copy and save ----------
async function copy() {
  const edited = $("output").value;
  try {
    await navigator.clipboard.writeText(edited);
  } catch {
    $("output").select();
    if (!document.execCommand("copy")) return say("Copying is blocked here. Select the text and copy it yourself.", true);
  }
  $("copy").textContent = "Copied";
  if (!$("save").checked) return say("Copied. Nothing was saved.");
  try {
    savePair({ id: note.id, created_at: note.created_at, raw_output: note.output, edited, transcript: note.transcript });
    say("Copied, and saved in this browser.");
  } catch {
    say("Copied, but not saved: this browser's storage is full or blocked.", true);
  }
}

$("record").addEventListener("click", () => (recorder ? recorder.stop() : startRecording()));
$("file").addEventListener("change", (e) => {
  const file = e.target.files[0];
  if (file) send(file, file.name);
  e.target.value = "";
});
$("retry").addEventListener("click", () => send(...lastAudio));
$("copy").addEventListener("click", copy);
$("output").addEventListener("input", () => { $("copy").textContent = "Copy"; });
$("save").checked = savingOn();
$("save").addEventListener("change", (e) => setSaving(e.target.checked));
window.addEventListener("beforeunload", (e) => { if (recorder || busy) e.preventDefault(); });
if (!navigator.mediaDevices || !window.MediaRecorder) {
  $("record").disabled = true;
  say("This browser can't record. You can upload a file instead.");
}
