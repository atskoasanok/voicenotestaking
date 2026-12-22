# VoiceNotesTaking

Record or upload a voice note and get back tidy text that is still in your own words.

## How it works
1. The browser sends the audio and your names list to `POST /api/notes`. Audio over 800 KB goes first, in pieces, to
   `/api/pieces`, because the host refuses requests over 1 MB.
2. `speech.py` transcribes the audio, falling back to another speech engine if one fails.
3. `cleanup.py` tidies the transcript by the rules in `skill.md`, then applies your names list.
4. The page shows the result in an editable box. **Copy** also saves the raw output and your edited
   version as a pair in your browser, unless you turn saving off.

The server keeps no audio, text or names. Saved pairs and the names list live in the browser's local
storage; the Settings page can download or delete the pairs.

## Run it locally
You need Python 3.13, `ffmpeg` and an AI Builder Space key in the `AI_BUILDER_TOKEN` environment variable.
The server reads the key; it is never sent to the browser.

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app:app --port 8000
```

## Test
The tests make no API calls.

```bash
.venv/bin/pip install httpx
.venv/bin/python -B -m unittest discover -s tests
```

## Limits
A note can be up to 10 minutes or 20 MB. `NOTES_PER_VISITOR_HOUR` (default 20) and `NOTES_PER_DAY`
(default 200) cap usage. The counts reset when the server restarts.

Set `PROXY_HOPS` to the `proxy_hops` number that `/health` shows on the deployed site, so that visitors are
counted by an address they can't fake. `/health` then shows your own public address as `you`.
