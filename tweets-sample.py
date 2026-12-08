import os
import json
import sqlite3
import logging
import sys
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
KEY_FILE = os.path.join(BASE_DIR, "gemini_key.txt")

MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.1-flash-lite")
API_URL = (
    f"https://generativelanguage.googleapis.com/v1beta/models/"
    f"{MODEL}:generateContent"
)

MIN_SECONDS = 120  # Ignore pages you barely touched
MAX_ITEMS = 25

# Anything matching these never leaves your machine.
PRIVATE_WORDS = [
    "password",
    "bank",
    "inbox",
    "mail",
    "invoice",
    "login",
    "sign in",
    "payment",
    "wallet",
    "token",
    "secret",
    "admin",
]


def load_api_key():
    """
    API key from the GEMINI_API_KEY environment variable,
    or from gemini_key.txt next to this file.

    Read on every call, so adding the key file doesn't need a restart.
    """
    key = os.environ.get("GEMINI_API_KEY", "").strip()

    if key:
        return key

    try:
        with open(KEY_FILE, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def out_path(date):
    return os.path.join(OUT_DIR, f"tweets_{date}.json")


def work_summary(date):
    conn = sqlite3.connect(DB_PATH, timeout=10)

    try:
        rows = conn.execute(
            """
            SELECT
                app_name,
                window_title,
                COALESCE(url, ''),
                SUM(seconds)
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
        if ":8765" in url:
            # The tracker's own dashboard.
            continue

        blob = f"{title} {url}".lower()

        if any(w in blob for w in PRIVATE_WORDS):
            continue

        p = urlparse(url if "://" in url else "//" + url) if url else None
        where = (p.netloc + p.path) if p else app

        # Drop query strings.
        lines.append(
            f"- {round(secs / 60)} min | {title[:90]} | {where[:80]}"
        )

    return "\n".join(lines)


PROMPT = """
Below is what I worked on today (minutes, window title, site/app),
pulled from my time tracker.

I'm a web developer (React/Next.js/TypeScript).

Write 3 tweet drafts for me:

1. "Build in public": what I'm building/shipping, with one concrete detail.
2. "Lesson or tip": something I likely learned or hit today, useful to other devs.
3. "Conversation starter": a question or mild hot take that invites replies.

Rules:
- Each tweet MUST be 260 characters or fewer (including spaces and hashtags).
- Include 1 or 2 relevant developer hashtags at the end of every tweet
  (e.g., #buildinpublic, #nextjs, #reactjs, #typescript, #webdev).
- First person, casual and human, no emoji spam, no corporate tone.
- Infer the story from the titles, but don't invent facts that aren't supported,
  and don't mention client names, private repos or anything that looks confidential.

Reply with ONLY a JSON array of exactly 3 objects, each shaped like:
{{"type": "Build in public", "text": "the tweet"}}.

If the data is too thin for good tweets, reply with an empty array [].

Today's work activity:
{summary}
"""


class BadRequest(RuntimeError):
    """Gemini rejected the request (HTTP 400), usually an unsupported option for this model."""


def ask_gemini(summary, api_key):
    config = {
        "maxOutputTokens": 4096,
        "temperature": 0.9,
        "responseMimeType": "application/json",
    }

    # thinkingBudget is a Gemini 2.5 option;
    # newer models can reject it.
    if MODEL.startswith("gemini-2.5"):
        config["thinkingConfig"] = {"thinkingBudget": 0}

    try:
        return _ask(summary, api_key, config)

    except BadRequest as first:
        logging.warning(
            "Gemini rejected the full config (%s); retrying with a minimal one",
            first,
        )

        return _ask(
            summary,
            api_key,
            {"responseMimeType": "application/json"},
        )


def _ask(summary, api_key, config):
    body = json.dumps(
        {
            "contents": [
                {
                    "parts": [
                        {"text": PROMPT.format(summary=summary)}
                    ]
                }
            ],
            "generationConfig": config,
        }
    ).encode("utf-8")

    req = urllib.request.Request(
        API_URL,
        data=body,
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            data = json.load(r)

    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        msg = f"Gemini returned HTTP {e.code}: {detail}"

        if e.code == 400:
            raise BadRequest(msg)

        raise RuntimeError(msg)

    except urllib.error.URLError as e:
        raise RuntimeError(f"Couldn't reach Gemini: {e.reason}")

    except TimeoutError:
        raise RuntimeError("Gemini took too long to answer. Try again.")

    except (OSError, ValueError) as e:
        raise RuntimeError(f"Problem talking to Gemini: {e}")

    try:
        parts = data["candidates"][0]["content"]["parts"]

    except (KeyError, IndexError):
        raise RuntimeError(
            "Gemini returned no text (it may have blocked the request)."
        )

    return "".join(p.get("text", "") for p in parts)


def parse_tweets(raw):
    """Turn the model's reply into [{'type': ..., 'text': ...}, ...]."""
    text = raw.strip()

    if text.startswith("```"):
        text = text.strip("`")

        if text.lower().startswith("json"):
            text = text[4:]

    try:
        data = json.loads(text)

    except ValueError:
        raise RuntimeError("Couldn't read the model's reply. Try again.")

    if isinstance(data, dict):
        data = data.get("tweets", [])

    out = []

    for item in data if isinstance(data, list) else []:
        if isinstance(item, dict) and str(item.get("text", "")).strip():
            out.append(
                {
                    "type": str(item.get("type", "Tweet"))[:40],
                    "text": str(item["text"]).strip(),
                }
            )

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
        return {
            "date": date,
            "tweets": [],
            "note": "",
            "generated_at": "",
        }


def generate_today():
    """
    Generate 3 fresh tweets from today's Work activity.
    Raises RuntimeError on failure.
    """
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
        result["note"] = (
            "Not enough Work activity today to draft tweets yet."
        )

    else:
        api_key = load_api_key()

        if not api_key:
            raise RuntimeError(
                "No Gemini API key found. "
                "Set the GEMINI_API_KEY environment variable "
                '(setx GEMINI_API_KEY "your-key", then restart the tracker) '
                "or put the key in gemini_key.txt next to prod.pyw."
            )

        result["tweets"] = parse_tweets(
            ask_gemini(summary, api_key)
        )

        if not result["tweets"]:
            result["note"] = (
                "The model found too little to work with. "
                "Do some more work and try again."
            )

    save(result)

    logging.info(
        "Generated %d tweet drafts",
        len(result["tweets"]),
    )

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