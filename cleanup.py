"""Clean a transcript with skill.md, then apply the user's exact name corrections."""
import logging
from pathlib import Path

import speech

MODEL = "gemini-4-argon"
MAX_TOKENS = 16000
MARKER = "=== EDIT LOG ==="
SKILL = (Path(__file__).parent / "skill.md").read_text(encoding="utf-8")
TASK = ("You are given one voice-memo transcript. Apply the skill above to it, using the names table above. Output the "
        "cleaned transcript text, then a line === EDIT LOG ===, then the edit log lines as the skill's Output section "
        "describes (original, changed, basis, tab-separated). Nothing else.")
log = logging.getLogger("voicenotes")


def names_table(names):
    rows = "\n".join(f"| {heard} | {correct} |" for heard, correct in names)
    return "# names.md\n\n## Confirmed\n| Heard | Correct |\n|---|---|\n" + rows


def ask_model(transcript, names, token):
    return speech.post_json("/v1/chat/completions", {
        "model": MODEL, "temperature": 0, "max_tokens": MAX_TOKENS,
        # Without this the model spends thousands of hidden tokens and takes over a minute.
        "extra_body": {"gemini": {"thinking_config": {"thinking_level": "low"}}},
        "messages": [{"role": "system", "content": f"{SKILL}\n\n{names_table(names)}\n\n{TASK}"},
                     {"role": "user", "content": transcript}]}, token, timeout=60)


def clean(transcript, names, token, attempts=2):
    """Return the cleaned text, or None when the model gave no complete answer."""
    for _ in range(attempts):
        try:
            data = ask_model(transcript, names, token)
            reply = (data["choices"][0]["message"]["content"] or "").strip()
            used = (data.get("usage") or {}).get("completion_tokens") or 0
        except Exception as e:
            log.warning("clean-up call failed: %s", type(e).__name__)
            continue
        text, marker, _ = reply.partition(MARKER)
        # A reply cut off at the token limit has no edit log; never show it as finished.
        if text.strip() and marker and used < MAX_TOKENS:
            return speech.apply_names(text.strip(), names)
        log.warning("clean-up reply was incomplete")
    return None
