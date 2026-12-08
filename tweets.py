import os
import json
import sqlite3
import logging
import tkinter as tk
import sys
from tkinter import messagebox
from tkinter import simpledialog
import urllib.error
import urllib.request
from datetime import datetime
from urllib.parse import urlparse

if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))

DB_PATH = os.path.join(BASE_DIR, "time_tracker.db")
OUT_DIR = os.path.join(BASE_DIR, "tweets")
KEY_FILE = os.path.join(BASE_DIR, "llm_key.txt")

def get_or_prompt_api_key():
    # 1. Return existing key if gemini_key.txt already has one
    if os.path.exists(KEY_FILE):
        with open(KEY_FILE, "r", encoding="utf-8") as f:
            key = f.read().strip()
        if key:
            return key

    # 2. Otherwise, pop up a native Windows input box on first launch
    root = tk.Tk()
    root.withdraw()  # Hide the blank main window
    root.attributes("-topmost", True)  # Bring the popup to the front

    key = simpledialog.askstring(
        "OpenRouter API key",
        "Welcome! Paste your OpenRouter API key below\n"
        "(Get a free key at openrouter.ai/keys):",
        parent=root
    )

    if key and key.strip():
        clean_key = key.strip()
        with open(KEY_FILE, "w", encoding="utf-8") as f:
            f.write(clean_key)
        messagebox.showinfo("Saved", "API key saved to gemini_key.txt!", parent=root)
        root.destroy()
        return clean_key

    root.destroy()
    return ""

API_KEY = get_or_prompt_api_key()

# Full OpenRouter chat completions endpoint
DEFAULT_URL = "https://openrouter.ai" + "/api/v1/chat/completions"
API_URL = os.environ.get("LLM_API_URL", DEFAULT_URL)

# Prioritizes fast, non-reasoning free models before falling back to the free router
CUSTOM_MODEL = os.environ.get("LLM_MODEL", "").strip()
FALLBACK_MODELS = [
    "google/gemma-4-26b-a4b-it:free",
    "nvidia/nemotron-3.5-lightning:free",
    "openrouter/free",
]
MODELS_TO_TRY = [CUSTOM_MODEL] if CUSTOM_MODEL else FALLBACK_MODELS

MIN_SECONDS = 120  # ignore pages you barely touched
MAX_ITEMS = 25

# Anything matching these never leaves your machine.
PRIVATE_WORDS = [
    "password", "bank", "inbox", "mail", "invoice", "login",
    "sign in", "payment", "wallet", "token", "secret", "admin"
]


def load_api_key():
    """API key from LLM_API_KEY env var, or from llm_key.txt next to this file."""
    key = os.environ.get("LLM_API_KEY", "").strip()
    if key:
        return key
    try:
        with open(KEY_FILE, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        if "localhost" in API_URL or "127.0.0.1" in API_URL:
            return "ollama"
        return ""


def out_path(date):
    return os.path.join(OUT_DIR, f"tweets_{date}.json")


def work_summary(date):
    conn = sqlite3.connect(DB_PATH, timeout=10)
    try:
        rows = conn.execute(
            """
            SELECT app_name, window_title, COALESCE(url, ''), SUM(seconds)
            FROM activity_log
            WHERE date = ? AND category = 'Work'
            GROUP BY app_name, window_title, COALESCE(url, '')
            HAVING SUM(seconds) >= ?
            ORDER BY SUM(seconds) DESC
            LIMIT ?
            """,
            (date, MIN_SECONDS, MAX_ITEMS),
        ).fetchall()
    finally:
        conn.close()

    lines = []
    for app, title, url, secs in rows:
        if ":8765" in url:  # the tracker's own dashboard
            continue
        blob = f"{title} {url}".lower()
        if any(w in blob for w in PRIVATE_WORDS):
            continue
        p = urlparse(url if "://" in url else "//" + url) if url else None
        where = (p.netloc + p.path) if p else app  # drop query strings
        lines.append(f"- {round(secs / 60)} min | {title[:90]} | {where[:80]}")
    return "\n".join(lines)


PROMPT = """Below is what I worked on today (minutes, window title, site/app), pulled from my time tracker.
I'm a web developer (React/Next.js/TypeScript). Write 3 tweet drafts for me:
1. "Build in public": what I'm building/shipping, with one concrete detail.
2. "Lesson or tip": something I likely learned or hit today, useful to other devs.
3. "Conversation starter": a question or mild hot take that invites replies.

Rules:
- Each tweet MUST be 260 characters or fewer (including spaces and hashtags).
- - Every tweet MUST end with 2-3 relevant hashtags.
- Select hashtags based on the actual work activity, not randomly.
- Combine popular hashtags (#webdev, #buildinpublic) with specific ones (#nextjs, #reactjs, #typescript).
- Use different hashtag combinations across the three tweets.
- Hashtags count towards the 260-character limit.
- First person, casual and human, no emoji spam, no corporate tone.
- Infer the story from the titles, but don't invent facts that aren't supported, and don't mention client names, private repos or anything that looks confidential.
- Reply with ONLY a valid JSON object containing a "tweets" key mapped to an array of exactly 3 objects, shaped like:
  {{"tweets": [{{"type": "Build in public", "text": "the tweet"}}]}}
- If the data is too thin for good tweets, reply with: {{"tweets": []}}

Today's work activity:
{summary}
"""


def _send_request(payload, api_key):
    req = urllib.request.Request(
        API_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "HTTP-Referer": "http://localhost:8765",
            "X-Title": "TimeTrackerTweetBot",
            "User-Agent": "TimeTrackerTweetBot/1.0",
        },
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def ask_llm(summary, api_key):
    last_error = "No models available."

    for model_name in MODELS_TO_TRY:
        payload = {
            "model": model_name,
            "messages": [
                {
                    "role": "system",
                    "content": "You are a helpful assistant that outputs strictly valid JSON objects."
                },
                {
                    "role": "user",
                    "content": PROMPT.format(summary=summary)
                }
            ],
            "temperature": 0.85,
            "max_tokens": 2048,
            "reasoning": {"enabled": False},
            "response_format": {"type": "json_object"},
        }

        try:
            data = _send_request(payload, api_key)
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:300]
            # Strip optional flags if a specific free model rejects them
            if e.code == 400 and ("response_format" in detail.lower() or "reasoning" in detail.lower()):
                payload.pop("response_format", None)
                payload.pop("reasoning", None)
                try:
                    data = _send_request(payload, api_key)
                except urllib.error.HTTPError as retry_e:
                    last_error = f"{model_name} HTTP {retry_e.code}: {retry_e.read().decode('utf-8', 'replace')[:200]}"
                    continue
            else:
                last_error = f"{model_name} HTTP {e.code}: {detail}"
                continue
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            last_error = f"{model_name} connection error: {e}"
            continue

        try:
            content = data["choices"][0]["message"].get("content")
            if content and str(content).strip():
                return str(content)
            last_error = f"{model_name} returned empty content."
        except (KeyError, IndexError, AttributeError):
            last_error = f"{model_name} returned an unexpected format."

    raise RuntimeError(f"All free models failed. Last error: {last_error}")


def parse_tweets(raw):
    """Turn the model's reply into [{'type': ..., 'text': ...}, ...]."""
    if not raw or not isinstance(raw, str):
        raise RuntimeError("Model returned an empty reply. Try again.")

    text = raw.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
        text = text.strip()

    try:
        data = json.loads(text)
    except ValueError:
        raise RuntimeError("Couldn't read the model's reply. Try again.")

    if isinstance(data, dict):
        data = data.get("tweets", [])

    out = []
    for item in data if isinstance(data, list) else []:
        if isinstance(item, dict) and str(item.get("text") or "").strip():
            out.append({
                "type": str(item.get("type") or "Tweet")[:40],
                "text": str(item["text"]).strip(),
            })
    return out[:3]


def save(result):
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(out_path(result["date"]), "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)


def latest_today():
    """The most recent batch generated today, or an empty result."""
    date = datetime.now().strftime("%Y-%m-%d")
    try:
        with open(out_path(date), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"date": date, "tweets": [], "note": "", "generated_at": ""}


def generate_today():
    """Generate 3 fresh tweets from today's Work activity. Raises RuntimeError on failure."""
    now = datetime.now()
    date = now.strftime("%Y-%m-%d")
    summary = work_summary(date)
    result = {
        "date": date,
        "tweets": [],
        "note": "",
        "generated_at": now.strftime("%H:%M"),
    }

    if not summary:
        result["note"] = "Not enough Work activity today to draft tweets yet."
    else:
        api_key = load_api_key()
        if not api_key:
            raise RuntimeError(
                "No API key found. Set the LLM_API_KEY environment variable "
                "(setx LLM_API_KEY \"your-key\", then restart the tracker) "
                "or put the key in llm_key.txt next to prod.pyw."
            )
        result["tweets"] = parse_tweets(ask_llm(summary, api_key))
        if not result["tweets"]:
            result["note"] = "The model found too little to work with. Do some more work and try again."

    save(result)
    logging.info("Generated %d tweet drafts", len(result["tweets"]))
    return result


if __name__ == "__main__":
    try:
        res = generate_today()
    except RuntimeError as e:
        raise SystemExit(str(e))

    for t in res["tweets"]:
        print(f"[{t['type']}] {t['text']}\n")
    if res["note"]:
        print(res["note"])
