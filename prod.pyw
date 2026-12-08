import os
import json
import sqlite3
import ctypes
import logging
import threading
import subprocess
import webbrowser
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
import win32gui
import win32process
import sys
import psutil
import pystray
from PIL import Image, ImageDraw
from pywinauto import Desktop

if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
def resource_path(relative_path):
    base = getattr(sys, "_MEIPASS", BASE_DIR)
    return os.path.join(base, relative_path)
DB_PATH = os.path.join(BASE_DIR, "time_tracker.db")
LOG_PATH = os.path.join(BASE_DIR, "prod.log")
ICON_PATH = resource_path("tracker.ico")

logging.basicConfig(
    filename=LOG_PATH,
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)

# Tweet drafting lives in tweets.py so it can also be run on its own.
# If the file is missing, the tracker still works and the tweet features report that.
try:
    import tweets as tweets_mod
except ImportError:
    tweets_mod = None
    logging.exception("tweets.py not found; tweet drafting disabled")

POLL_INTERVAL = 5
IDLE_LIMIT = 180                 # 3 min of no input stops normal tracking
LEARNING_IDLE_LIMIT = 30 * 60    # 30 min of no input still counts while a tutorial is on screen
DASHBOARD_PORT = 8765
DASHBOARD_URL = f"http://localhost:{DASHBOARD_PORT}"

CATEGORIES = ["Work", "Learning", "Non-Work", "Other"]

WORK_APPS = ["code.exe", "windowsterminal.exe", "figma.exe", "postman.exe"]
WORK_KEYWORDS = ["github", "localhost", "nextjs", "vercel", "docs", "chatgpt", "claude"]
NON_WORK_KEYWORDS = ["youtube", "netflix", "reddit", "twitter", "facebook", "instagram", "steam"]

# Learning sites: always Learning.
LEARNING_SITES = ["udemy", "coursera", "freecodecamp", "frontend masters", "scrimba",
                  "egghead", "pluralsight", "codecademy", "khan academy"]
# Words that mark a video as a tutorial.
LEARNING_WORDS = ["tutorial", "crash course", "full course", "course", "lesson",
                  "walkthrough", "for beginners", "learn ", "how to build", "explained"]
# Topics: only count as Learning on YouTube.
LEARNING_TOPICS = ["react", "next.js", "nextjs", "typescript", "javascript", "python",
                   "tailwind", "node.js", "prisma", "sql", "docker", "git ", "api", "css", "html"]

# Browsers whose address bar we can read, and what counts as a local dev server.
BROWSERS = {"brave.exe", "chrome.exe", "msedge.exe"}
LOCAL_HOSTS = ["localhost", "127.0.0.1", "0.0.0.0", "[::1]"]


# ---------- URL helpers ----------

def norm_url(url):
    """Lowercase a URL and drop the scheme and trailing slash, so rules match reliably."""
    u = (url or "").strip().lower()
    if "://" in u:
        u = u.split("://", 1)[1]
    return u.rstrip("/")


def host_of(url):
    """Domain of a URL (no scheme, port, or leading www.). Returns '' if there isn't one."""
    u = (url or "").strip().lower()
    if not u:
        return ""
    if "://" in u:
        u = u.split("://", 1)[1]
    u = u.split("/")[0].split("?")[0].split("#")[0]
    if "@" in u:
        u = u.rsplit("@", 1)[1]
    if u.startswith("["):
        end = u.find("]")
        host = u[: end + 1] if end != -1 else u
    else:
        host = u.split(":", 1)[0]
    if host.startswith("www."):
        host = host[4:]
    return host


# ---------- Database ----------

def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS activity_log (
            date TEXT,
            app_name TEXT,
            window_title TEXT,
            category TEXT,
            seconds INTEGER
        )
    """)
    # Older databases have no url column. Add it once; old rows keep an empty url.
    columns = [row[1] for row in conn.execute("PRAGMA table_info(activity_log)")]
    if "url" not in columns:
        conn.execute("ALTER TABLE activity_log ADD COLUMN url TEXT DEFAULT ''")
    # Categories you set by hand on the dashboard. They override the built-in rules.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS category_rules (
            match_type TEXT NOT NULL,   -- 'url', 'domain' or 'title'
            pattern TEXT NOT NULL,
            category TEXT NOT NULL,
            PRIMARY KEY (match_type, pattern)
        )
    """)
    conn.commit()
    conn.close()


rules_lock = threading.Lock()
rules = {"url": {}, "domain": {}, "title": {}}


def load_rules():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    try:
        rows = conn.execute("SELECT match_type, pattern, category FROM category_rules").fetchall()
    finally:
        conn.close()
    fresh = {"url": {}, "domain": {}, "title": {}}
    for match_type, pattern, category in rows:
        if match_type in fresh and category in CATEGORIES:
            fresh[match_type][pattern] = category
    with rules_lock:
        rules.clear()
        rules.update(fresh)


def rule_category(title, url):
    """Category you set by hand for this page, or None."""
    with rules_lock:
        if url:
            return rules["url"].get(norm_url(url)) or rules["domain"].get(host_of(url))
        return rules["title"].get(title)


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]


ctypes.windll.kernel32.GetTickCount.restype = ctypes.c_uint


def get_idle_duration():
    lii = LASTINPUTINFO()
    lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
        return 0.0
    millis = (ctypes.windll.kernel32.GetTickCount() - lii.dwTime) & 0xFFFFFFFF
    return millis / 1000.0


def get_active_window_info():
    try:
        hwnd = win32gui.GetForegroundWindow()
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        app_name = psutil.Process(pid).name().lower()
        window_title = win32gui.GetWindowText(hwnd).lower()
        return app_name, window_title, hwnd
    except Exception:
        return "unknown", "", 0


def get_browser_url(hwnd):
    """Read the address bar of a Chromium browser window. Returns '' on failure."""
    try:
        win = Desktop(backend="uia").window(handle=hwnd)
        bar = win.child_window(title="Address and search bar", control_type="Edit")
        return (bar.get_value() or "").lower()
    except Exception:
        return ""


def categorize(app_name, title, url=""):
    # Categories you set by hand on the dashboard win over everything else.
    override = rule_category(title, url)
    if override:
        return override
    # Any local dev server is Work, overriding the keyword rules.
    # The tracker's own dashboard is excluded so viewing it doesn't count as Work.
    is_dashboard = f":{DASHBOARD_PORT}" in url
    if not is_dashboard and any(h in title or h in url for h in LOCAL_HOSTS):
        return "Work"
    if any(k in title for k in LEARNING_SITES):
        return "Learning"
    if "youtube" in title and any(k in title for k in LEARNING_WORDS + LEARNING_TOPICS):
        return "Learning"
    if any(k in title for k in NON_WORK_KEYWORDS):
        return "Non-Work"
    if app_name in WORK_APPS or any(k in title for k in WORK_KEYWORDS):
        return "Work"
    return "Other"


is_tracking = True
stop_event = threading.Event()
http_server = None


def create_icon_image(color):
    try:
        base = Image.open(ICON_PATH).convert("RGBA").resize((64, 64))
    except Exception:
        # Fall back to the old plain circle if the file is missing
        base = Image.new("RGBA", (64, 64), (30, 30, 30, 255))
        ImageDraw.Draw(base).ellipse((12, 12, 52, 52), fill=color)
        return base
    draw = ImageDraw.Draw(base)
    draw.ellipse((40, 40, 62, 62), fill="#ffffff")   # white ring so the dot stands out
    draw.ellipse((44, 44, 58, 58), fill=color)       # status dot
    return base


def tracking_loop():
    logging.info("Tracking thread started")
    while not stop_event.is_set():
        try:
            if is_tracking:
                app, title, hwnd = get_active_window_info()
                url = get_browser_url(hwnd) if app in BROWSERS else ""
                category = categorize(app, title, url)
                limit = LEARNING_IDLE_LIMIT if category == "Learning" else IDLE_LIMIT
                if get_idle_duration() < limit:
                    today = datetime.now().strftime("%Y-%m-%d")
                    conn = sqlite3.connect(DB_PATH, timeout=10)
                    try:
                        conn.execute(
                            "INSERT INTO activity_log (date, app_name, window_title, category, seconds, url) "
                            "VALUES (?, ?, ?, ?, ?, ?)",
                            (today, app, title, category, POLL_INTERVAL, url),
                        )
                        conn.commit()
                    finally:
                        conn.close()
        except Exception:
            logging.exception("Tracking error")
        stop_event.wait(POLL_INTERVAL)
    logging.info("Tracking thread stopped")


# ---------- Tweet drafts (logic in tweets.py) ----------

tweet_lock = threading.Lock()


def generate_tweets():
    """Generate today's tweet drafts. Only one run at a time. Raises RuntimeError on failure."""
    if tweets_mod is None:
        raise RuntimeError("tweets.py wasn't found next to prod.pyw.")
    if not tweet_lock.acquire(blocking=False):
        raise RuntimeError("Already generating drafts. Give it a moment.")
    try:
        return tweets_mod.generate_today()
    finally:
        tweet_lock.release()


def latest_tweets():
    if tweets_mod is None:
        return {"date": datetime.now().strftime("%Y-%m-%d"), "tweets": [],
                "note": "tweets.py wasn't found next to prod.pyw.", "generated_at": ""}
    return tweets_mod.latest_today()


# ---------- Dashboard (viewable in your browser) ----------

DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Nigel's Time Tracker</title>
<link rel="icon" href="/favicon.ico">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Figtree:wght@400;500;600;700;800;900&display=swap" rel="stylesheet">
<style>
  :root {
    --accent:#F04E23; --accent-soft:#F7A18B; --ink:#111111; --muted:#6B6B68;
    --border:#E8E6E3; --tile:#EAEAE8; --pill:#EEEEEC; --bg:#ffffff;
  }
  * { box-sizing:border-box; }
  html { scroll-behavior:smooth; scroll-padding-top:150px; }
  body { margin:0; background:var(--bg); color:var(--ink);
         font-family:"Figtree","Segoe UI",-apple-system,Helvetica,Arial,sans-serif; }
  .wrap { max-width:1280px; margin:0 auto; padding:0 40px; }

  /* Header */
  header.top { position:sticky; top:0; z-index:20; background:#fff; border-bottom:1px solid var(--border); }
  .top-row { display:flex; align-items:center; gap:24px; padding-top:18px; padding-bottom:14px; flex-wrap:wrap; }
  .brand { text-decoration:none; font-weight:900; letter-spacing:-.04em; line-height:.82; font-size:30px; display:block; }
  .brand .b1 { color:#000; display:block; }
  .brand .b2 { color:var(--accent); display:block; font-size:25px; }
  form.search { display:flex; align-items:center; flex:1; min-width:280px; max-width:560px; height:48px;
                background:var(--pill); border-radius:999px; overflow:hidden; }
  form.search select { border:0; background-color:transparent; font:inherit; font-weight:700; font-size:14px;
                       padding:0 34px 0 22px; height:100%; color:var(--ink); cursor:pointer; }
  form.search .divider { width:1px; align-self:stretch; background:#d8d6d2; margin:0; }
  form.search input { flex:1; min-width:0; border:0; background:transparent; font:inherit; font-size:14px;
                      padding:0 14px; height:100%; color:var(--ink); outline:none; }
  form.search input::placeholder { color:#8d8b86; }
  form.search button { border:0; background:transparent; padding:0 18px; height:100%; cursor:pointer; color:var(--ink); }
  select { appearance:none; -webkit-appearance:none;
           background-image:url("data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' width='12' height='8' viewBox='0 0 12 8'><path d='M1 1l5 5 5-5' fill='none' stroke='%23333' stroke-width='2' stroke-linecap='round'/></svg>");
           background-repeat:no-repeat; background-position:right 14px center; }
  .top-actions { margin-left:auto; display:flex; align-items:center; gap:14px; flex-wrap:wrap; }
  .updated { font-size:13px; color:var(--muted); }
  .btn { font:inherit; font-weight:700; font-size:14px; border-radius:12px; height:48px; padding:0 24px; cursor:pointer; }
  .btn.outline { background:#fff; color:var(--ink); border:1.5px solid var(--ink); }
  .btn.solid { background:#000; color:#fff; border:1.5px solid #000; }
  .btn.accent { background:var(--accent); color:#fff; border:0; border-radius:8px; height:44px; padding:0 26px; }
  .btn.sm { height:36px; padding:0 16px; font-size:13px; border-radius:10px; display:inline-flex; align-items:center;
            text-decoration:none; }
  .btn:hover { opacity:.88; }
  .btn:disabled { opacity:.5; cursor:wait; }
  nav.nav { display:flex; gap:32px; padding:0 0 14px; overflow-x:auto; }
  nav.nav a { text-decoration:none; color:var(--ink); font-weight:600; font-size:15px; white-space:nowrap; }
  nav.nav a.on { color:var(--accent); }

  /* Hero */
  .hero { display:grid; grid-template-columns:1fr 1fr; gap:16px; margin-top:24px; }
  .hero-left { border:1px solid var(--border); border-radius:20px; padding:40px 36px;
               background:linear-gradient(135deg,#FFEEE9 0%,#FFF8F6 35%,#fff 75%);
               display:flex; flex-direction:column; justify-content:flex-end; min-height:440px; }
  .hero-left h1 { font-size:44px; line-height:1.1; letter-spacing:-.02em; font-weight:700; margin:0 0 14px; }
  .hero-total { font-size:16px; color:var(--muted); margin:0 0 34px; }
  .hero-total b { color:var(--ink); font-size:22px; font-weight:800; }
  .hero-left label.q { font-weight:600; color:#5f5d59; margin-bottom:10px; display:block; }
  .finder { display:flex; align-items:center; gap:8px; flex-wrap:wrap; background:#F8F7F5;
            border:1px solid var(--border); border-radius:12px; padding:8px; }
  .finder select { flex:1; min-width:130px; border:0; background-color:transparent; font:inherit; font-weight:600;
                   color:#4a4844; height:44px; padding:0 34px 0 16px; cursor:pointer; }
  .hero-right { border-radius:20px; background:var(--tile); display:flex; flex-direction:column;
                align-items:center; justify-content:center; gap:22px; padding:32px 24px; min-height:440px; }
  .legend { display:flex; flex-wrap:wrap; justify-content:center; gap:10px 22px; font-size:14px; }
  .legend span { display:inline-flex; align-items:center; gap:8px; font-weight:600; }
  .legend em { font-style:normal; color:var(--muted); font-weight:500; }
  .dot { display:inline-block; width:10px; height:10px; border-radius:50%; }

  /* Sections */
  h2.sec { font-size:24px; font-weight:800; letter-spacing:-.01em; margin:52px 0 16px; }
  h2.sec small { font-size:13px; font-weight:500; color:var(--muted); margin-left:10px; letter-spacing:0; }
  .head-row { display:flex; align-items:center; justify-content:space-between; gap:16px; flex-wrap:wrap; }
  .head-row select, .pick { border:1px solid var(--border); border-radius:10px; background-color:#fff; font:inherit;
                            font-weight:600; font-size:14px; padding:8px 34px 8px 14px; color:var(--ink); cursor:pointer; }

  .tiles { display:grid; grid-template-columns:repeat(auto-fit,minmax(230px,1fr)); gap:16px; }
  .tile { background:var(--tile); border-radius:16px; padding:16px; min-height:200px; display:flex; flex-direction:column;
          justify-content:space-between; cursor:pointer; border:2px solid transparent; transition:background .15s; text-align:left;
          font:inherit; color:var(--ink); }
  .tile:hover { background:#E2E0DC; }
  .tile.active { border-color:var(--ink); }
  .tile h3 { margin:0; font-size:16px; font-weight:600; display:flex; align-items:center; gap:8px; }
  .tile .num { font-size:46px; font-weight:800; letter-spacing:-.03em; line-height:1; }
  .tile .sub { font-size:13px; color:var(--muted); margin:6px 0 12px; }
  .tile .share { height:6px; border-radius:3px; background:rgba(0,0,0,.09); overflow:hidden; }
  .tile .share span { display:block; height:100%; border-radius:3px; }
  .minis { display:grid; grid-template-columns:repeat(auto-fit,minmax(200px,1fr)); gap:16px; margin-top:16px; }
  .mini { background:var(--tile); border:0; border-radius:10px; height:64px; font:inherit; font-weight:600; font-size:14px;
          color:#333; cursor:pointer; }
  .mini:hover { background:#E2E0DC; }

  .panel { border:1px solid var(--border); border-radius:20px; padding:24px; background:#fff; }
  .askbar { display:flex; gap:12px; align-items:center; flex-wrap:wrap; padding:12px 14px; border-radius:14px;
            background:linear-gradient(90deg,#FFECE6 0%,#FBF7F6 55%,#FAFAF9 100%); margin-bottom:16px; }
  .askbar .lbl { display:flex; align-items:center; gap:7px; font-weight:800; white-space:nowrap; }
  .askbar input { flex:1; min-width:200px; height:44px; border:1px solid var(--border); border-radius:10px; padding:0 14px;
                  font:inherit; background:#fff; color:var(--ink); }
  .count { font-size:13px; color:var(--muted); margin:0 0 8px; }
  .scroll { overflow-x:auto; }
  .row { display:grid; grid-template-columns:90px 1fr 70px; gap:14px; align-items:center; margin:10px 0; font-size:14px; }
  .row.wide { grid-template-columns:150px 1fr 70px; }
  .row.site { grid-template-columns:minmax(120px,230px) 1fr 70px; }
  .row .lab { cursor:pointer; text-decoration:underline; text-decoration-color:var(--border); text-underline-offset:3px;
              overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .row .lab:hover { text-decoration-color:var(--ink); }
  .row .lab.now { color:var(--accent); font-weight:700; }
  .bar { display:flex; height:20px; border-radius:10px; overflow:hidden; background:var(--pill); }
  .bar span { display:block; height:100%; cursor:pointer; }
  .bar span:hover { opacity:.8; }
  .num-r { text-align:right; color:var(--muted); font-variant-numeric:tabular-nums; }
  .hint { color:var(--muted); font-size:13px; margin:0 0 12px; }
  .barlegend { display:flex; flex-wrap:wrap; gap:18px; font-size:13px; color:var(--muted); margin-top:14px; }
  .barlegend .dot { margin-right:6px; }
  .empty { color:var(--muted); font-size:14px; margin:6px 0; }

  table { width:100%; border-collapse:collapse; font-size:14px; }
  td, th { padding:10px 8px; border-bottom:1px solid var(--border); text-align:left; vertical-align:top; }
  th { color:var(--muted); font-weight:700; font-size:12px; text-transform:uppercase; letter-spacing:.06em; white-space:nowrap; }
  td.r, th.r { text-align:right; font-variant-numeric:tabular-nums; white-space:nowrap; }
  td.nw { white-space:nowrap; color:var(--muted); }
  td .title { word-break:break-word; font-weight:600; }
  td .url { display:block; color:var(--muted); font-size:12px; word-break:break-all; margin-top:2px; }
  select.catsel { border:1px solid var(--border); border-radius:999px; background-color:#fff; font:inherit; font-size:13px;
                  font-weight:600; padding:4px 28px 4px 12px; cursor:pointer; background-position:right 10px center; }
  .choice { display:flex; flex-direction:column; gap:6px; align-items:flex-start; min-width:150px; }
  .choice .cl { font-size:12px; color:var(--muted); }
  .choice button { font:inherit; font-size:12px; font-weight:700; border-radius:999px; padding:5px 12px; cursor:pointer;
                   border:1.5px solid var(--ink); background:var(--ink); color:#fff; }
  .choice button.ghost { background:#fff; color:var(--ink); }
  button.close { background:#fff; border:1.5px solid var(--ink); color:var(--ink); border-radius:10px; padding:6px 16px;
                 font:inherit; font-weight:700; font-size:13px; cursor:pointer; }

  /* Tweet drafts */
  .tweet { border:1px solid var(--border); border-radius:16px; padding:18px 20px; margin:0 0 14px; background:#FBFAF9; }
  .tweet .kind { font-size:12px; font-weight:800; text-transform:uppercase; letter-spacing:.06em; color:var(--accent); margin:0 0 8px; }
  .tweet .text { font-size:16px; line-height:1.5; margin:0 0 14px; white-space:pre-wrap; word-break:break-word; }
  .tweet .foot { display:flex; align-items:center; gap:10px; flex-wrap:wrap; }
  .tweet .chars { margin-left:auto; font-size:13px; color:var(--muted); font-variant-numeric:tabular-nums; }
  .tweet .chars.over { color:#C62828; font-weight:700; }

  #toast { position:fixed; left:50%; bottom:28px; transform:translateX(-50%); background:#000; color:#fff; padding:12px 22px;
           border-radius:999px; font-weight:600; font-size:14px; opacity:0; pointer-events:none; transition:opacity .2s; z-index:50; }
  #toast.show { opacity:1; }
  footer { height:64px; }

  @media (max-width:860px) {
    .wrap { padding:0 18px; }
    .hero { grid-template-columns:1fr; }
    .hero-left { padding:28px 22px; min-height:0; }
    .hero-left h1 { font-size:32px; }
    .hero-right { min-height:0; }
    .top-actions { margin-left:0; }
  }
</style>
</head>
<body>

<header class="top">
  <div class="wrap">
    <div class="top-row">
      <a class="brand" href="#overview"><span class="b1">Prod</span><span class="b2">.tracker</span></a>
      <form class="search" id="search-form" role="search">
        <select id="search-cat" aria-label="Category"></select>
        <span class="divider"></span>
        <input id="search-q" type="search" placeholder="Search pages, sites or apps..." aria-label="Search all logged pages">
        <button type="submit" aria-label="Search">
          <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><circle cx="11" cy="11" r="7"/><path d="M20 20l-3.5-3.5"/></svg>
        </button>
      </form>
      <div class="top-actions">
        <span class="updated">Updated <span id="updated">...</span></span>
        <button class="btn outline" id="refresh" type="button">Refresh</button>
        <button class="btn solid" id="btn-today" type="button">Today's pages</button>
      </div>
    </div>
    <nav class="nav" id="nav">
      <a href="#overview" class="on">Overview</a>
      <a href="#daily">Daily</a>
      <a href="#weekly">Weekly</a>
      <a href="#sites">Top sites</a>
      <a href="#apps">Apps</a>
      <a href="#tweets">Tweets</a>
    </nav>
  </div>
</header>

<main class="wrap" id="overview">

  <div class="hero">
    <div class="hero-left">
      <h1>Here's where your time went today</h1>
      <p class="hero-total"><b id="hero-total">0.00 h</b> tracked so far</p>
      <label class="q" for="hero-cat">What are you looking for?</label>
      <div class="finder">
        <select id="hero-cat" aria-label="Category"></select>
        <select id="hero-range" aria-label="Period"></select>
        <button class="btn accent" id="hero-go" type="button">Show pages</button>
      </div>
    </div>
    <div class="hero-right">
      <svg id="donut" viewBox="0 0 200 200" width="250" height="250" role="img" aria-label="Today by category"></svg>
      <div class="legend" id="donut-legend"></div>
    </div>
  </div>

  <h2 class="sec">Today by category <small>Click a tile to see its pages</small></h2>
  <div class="tiles" id="tiles"></div>

  <h2 class="sec">Browse by period</h2>
  <div class="minis" id="minis"></div>

  <section id="details" hidden>
    <h2 class="sec" id="details-heading">Pages</h2>
    <div class="panel">
      <div class="askbar">
        <span class="lbl">
          <svg width="18" height="18" viewBox="0 0 24 24" fill="#F04E23"><path d="M12 2l2.2 6.8L21 11l-6.8 2.2L12 20l-2.2-6.8L3 11l6.8-2.2z"/></svg>
          Filter pages
        </span>
        <input id="filter" type="search" placeholder="Narrow this list, e.g. react, github.com, figma" aria-label="Filter this list">
        <button class="btn accent" id="filter-go" type="button">Filter</button>
        <button class="close" id="details-close" type="button">Close</button>
      </div>
      <p class="count" id="details-count"></p>
      <div class="scroll" id="details-body"></div>
    </div>
  </section>

  <h2 class="sec" id="daily">
    <span class="head-row">
      <span>Daily breakdown</span>
      <select id="range" class="pick" aria-label="Date range">
        <option value="7">Last 7 days</option>
        <option value="14" selected>Last 14 days</option>
        <option value="30">Last 30 days</option>
        <option value="90">Last 90 days</option>
      </select>
    </span>
  </h2>
  <div class="panel">
    <p class="hint">Click a coloured segment to see its pages, or a date to see everything from that day.</p>
    <div id="days"></div>
    <div class="barlegend" id="bar-legend"></div>
  </div>

  <h2 class="sec" id="weekly">Weekly totals <small id="week-compare"></small></h2>
  <div class="panel">
    <p class="hint">Weeks run Monday to Sunday. Click a segment or a week to see its pages.</p>
    <div id="weeks"></div>
  </div>

  <h2 class="sec" id="sites">
    <span class="head-row">
      <span>Top sites</span>
      <select id="sites-range" class="pick" aria-label="Top sites range">
        <option value="7" selected>Last 7 days</option>
        <option value="14">Last 14 days</option>
        <option value="30">Last 30 days</option>
        <option value="90">Last 90 days</option>
        <option value="365">Last 365 days</option>
      </select>
    </span>
  </h2>
  <div class="panel">
    <p class="hint">Grouped by domain, browser time only. Click a site to see its pages.</p>
    <div id="sites-list"></div>
  </div>

  <h2 class="sec" id="apps">Top apps today</h2>
  <div class="panel"><div id="apps-list"></div></div>

  <h2 class="sec" id="tweets">
    <span class="head-row">
      <span>Tweet drafts <small id="tweets-meta"></small></span>
      <button class="btn accent" id="tweets-gen" type="button">Generate drafts</button>
    </span>
  </h2>
  <div class="panel">
    <p class="hint">Drafted from today's Work activity. Private-looking pages (mail, banking, logins and similar) are never sent. Edit before you post.</p>
    <div id="tweets-list"></div>
  </div>
</main>
<footer></footer>
<div id="toast" role="status"></div>

<script>
const CATS = ["Work", "Learning", "Non-Work", "Other"];
const COLORS = { "Work":"#111111", "Learning":"#F04E23", "Non-Work":"#9A9892", "Other":"#D9D6D0" };
const RANGES = [
  ["today", "Today"], ["yesterday", "Yesterday"], ["thisweek", "This week"], ["lastweek", "Last week"],
  ["7", "Last 7 days"], ["30", "Last 30 days"], ["90", "Last 90 days"], ["all", "All time"]
];
const MONTHS = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"];

const fmt = h => h.toFixed(2) + " h";
const pad = n => String(n).padStart(2, "0");
const ymd = d => d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate());
const parseYmd = s => { const p = s.split("-"); return new Date(+p[0], +p[1] - 1, +p[2]); };
const addDays = (s, n) => { const d = parseYmd(s); d.setDate(d.getDate() + n); return ymd(d); };
const short = s => { const d = parseYmd(s); return d.getDate() + " " + MONTHS[d.getMonth()]; };
const todayStr = () => ymd(new Date());
const mondayOf = s => { const d = parseYmd(s); d.setDate(d.getDate() - ((d.getDay() + 6) % 7)); return ymd(d); };

function rangeDates(key) {
  const t = todayStr();
  if (key === "today") return [t, t, "Today"];
  if (key === "yesterday") { const y = addDays(t, -1); return [y, y, "Yesterday"]; }
  if (key === "thisweek") return [mondayOf(t), t, "This week"];
  if (key === "lastweek") { const m = addDays(mondayOf(t), -7); return [m, addDays(m, 6), "Last week"]; }
  if (key === "7") return [addDays(t, -6), t, "Last 7 days"];
  if (key === "30") return [addDays(t, -29), t, "Last 30 days"];
  if (key === "90") return [addDays(t, -89), t, "Last 90 days"];
  return ["2000-01-01", t, "All time"];
}

function hostOf(url) {
  let u = (url || "").trim().toLowerCase();
  if (u.indexOf("://") > -1) u = u.split("://")[1];
  u = u.split("/")[0].split("?")[0].split("#")[0];
  if (u.indexOf("@") > -1) u = u.split("@").pop();
  let h;
  if (u.charAt(0) === "[") { const e = u.indexOf("]"); h = e > -1 ? u.slice(0, e + 1) : u; }
  else h = u.split(":")[0];
  return h.indexOf("www.") === 0 ? h.slice(4) : h;
}

function el(tag, props, children) {
  const node = document.createElement(tag);
  Object.assign(node, props || {});
  (children || []).forEach(c => node.append(c));
  return node;
}

let toastTimer = null;
function toast(msg) {
  const t = document.getElementById("toast");
  t.textContent = msg;
  t.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.remove("show"), 3200);
}

function buildBar(values, max, onSeg) {
  const bar = el("div", { className:"bar" });
  CATS.forEach(cat => {
    const h = values[cat] || 0;
    if (!h) return;
    const seg = el("span", { title: cat + ": " + fmt(h) + " (click for pages)" });
    seg.style.width = (h / max * 100) + "%";
    seg.style.background = COLORS[cat];
    seg.addEventListener("click", () => onSeg(cat));
    bar.append(seg);
  });
  return bar;
}

/* ---------- Page list (details) ---------- */

let selected = null;
let lastPages = [];

function showDetails(cat, start, end, label, q) {
  selected = { cat: cat, start: start, end: end, label: label, q: q || "" };
  document.getElementById("filter").value = "";
  loadDetails().then(() => {
    document.getElementById("details").scrollIntoView({ behavior:"smooth", block:"start" });
  });
}

async function loadDetails() {
  if (!selected) return;
  const params = new URLSearchParams({
    category: selected.cat, start: selected.start, end: selected.end, q: selected.q
  });
  const res = await fetch("/api/details?" + params.toString());
  if (!res.ok) return;
  const data = await res.json();
  lastPages = data.pages;
  document.getElementById("details").hidden = false;
  const catLabel = selected.cat === "All" ? "All categories" : selected.cat;
  document.getElementById("details-heading").textContent = selected.label + " \u00b7 " + catLabel;
  document.querySelectorAll(".tile").forEach(t => {
    t.classList.toggle("active", t.dataset.cat === selected.cat && selected.label === "Today");
  });
  renderDetails();
}

function renderDetails() {
  const body = document.getElementById("details-body");
  body.replaceChildren();
  const f = document.getElementById("filter").value.trim().toLowerCase();
  const rows = lastPages.filter(r => !f || (r[0] + " " + r[1] + " " + r[2]).toLowerCase().indexOf(f) > -1);
  const total = rows.reduce((a, r) => a + r[4], 0);
  document.getElementById("details-count").textContent =
    rows.length + (f ? " of " + lastPages.length : "") + " pages \u00b7 " + fmt(total);

  if (!rows.length) {
    body.append(el("p", { className:"empty", textContent:"No pages match this selection." }));
    return;
  }
  const table = el("table");
  table.append(el("thead", {}, [el("tr", {}, [
    el("th", { textContent:"Page" }), el("th", { textContent:"App" }), el("th", { textContent:"Last seen" }),
    el("th", { textContent:"Category" }), el("th", { className:"r", textContent:"Time" })
  ])]));
  const tbody = el("tbody");
  rows.forEach(r => {
    const page = el("td", {}, [el("span", { className:"title", textContent: r[1] || "(no title)" })]);
    if (r[2]) page.append(el("span", { className:"url", textContent: r[2] }));
    tbody.append(el("tr", {}, [
      page,
      el("td", { className:"nw", textContent: r[0] }),
      el("td", { className:"nw", textContent: short(r[5]) }),
      categoryCell(r),
      el("td", { className:"r", textContent: fmt(r[4]) })
    ]));
  });
  table.append(tbody);
  body.append(table);
}

function choiceButton(text, onClick, ghost) {
  const b = el("button", { type:"button", textContent:text, className: ghost ? "ghost" : "" });
  b.addEventListener("click", onClick);
  return b;
}

function categoryCell(r) {
  const td = el("td");
  const sel = el("select", { className:"catsel", title:"Change this page's category" });
  CATS.forEach(c => {
    const o = el("option", { value:c, textContent:c });
    if (c === r[3]) o.selected = true;
    sel.append(o);
  });
  sel.addEventListener("change", () => {
    const cat = sel.value;
    if (!r[2]) { applyCategory(r, cat, "page"); return; }
    const host = hostOf(r[2]);
    const box = el("div", { className:"choice" }, [
      el("span", { className:"cl", textContent:"Set to " + cat + " for:" }),
      choiceButton("This page", () => applyCategory(r, cat, "page"))
    ]);
    if (host) box.append(choiceButton("All of " + host, () => applyCategory(r, cat, "site")));
    box.append(choiceButton("Cancel", () => renderDetails(), true));
    td.replaceChildren(box);
  });
  td.append(sel);
  return td;
}

async function applyCategory(r, cat, scope) {
  try {
    const res = await fetch("/api/recategorize", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title: r[1], url: r[2], category: cat, scope: scope })
    });
    if (!res.ok) throw new Error("failed");
    const data = await res.json();
    toast("Moved " + data.changed + " logged entries to " + cat + ". Future visits too.");
  } catch (e) {
    toast("Couldn't change that category.");
  }
  load();
}

/* ---------- Overview ---------- */

function renderDonut(totals) {
  const NS = "http://www.w3.org/2000/svg";
  const svg = document.getElementById("donut");
  svg.replaceChildren();
  const r = 74, c = 2 * Math.PI * r;
  const sum = CATS.reduce((a, k) => a + totals[k], 0);
  const make = (tag, attrs) => {
    const n = document.createElementNS(NS, tag);
    Object.keys(attrs).forEach(k => n.setAttribute(k, attrs[k]));
    return n;
  };
  svg.append(make("circle", { cx:100, cy:100, r:r, fill:"none", stroke:"#fff", "stroke-width":26 }));
  let acc = 0;
  if (sum > 0) {
    CATS.forEach(cat => {
      const len = totals[cat] / sum * c;
      if (!len) return;
      svg.append(make("circle", {
        cx:100, cy:100, r:r, fill:"none", stroke:COLORS[cat], "stroke-width":26,
        "stroke-dasharray": len + " " + (c - len), "stroke-dashoffset": -acc,
        transform: "rotate(-90 100 100)"
      }));
      acc += len;
    });
  }
  const big = make("text", { x:100, y:104, "text-anchor":"middle", "font-size":34, "font-weight":800, fill:"#111" });
  big.textContent = sum.toFixed(2);
  const small = make("text", { x:100, y:126, "text-anchor":"middle", "font-size":12, fill:"#6B6B68" });
  small.textContent = sum > 0 ? "hours today" : "nothing yet today";
  svg.append(big, small);

  const legend = document.getElementById("donut-legend");
  legend.replaceChildren();
  CATS.forEach(cat => {
    const dot = el("span", { className:"dot" });
    dot.style.background = COLORS[cat];
    legend.append(el("span", {}, [dot, cat + " ", el("em", { textContent: fmt(totals[cat]) })]));
  });
}

function renderTiles(totals) {
  const sum = CATS.reduce((a, k) => a + totals[k], 0);
  const box = document.getElementById("tiles");
  box.replaceChildren();
  CATS.forEach(cat => {
    const dot = el("span", { className:"dot" });
    dot.style.background = COLORS[cat];
    const pct = sum > 0 ? Math.round(totals[cat] / sum * 100) : 0;
    const fill = el("span");
    fill.style.width = pct + "%";
    fill.style.background = COLORS[cat];
    const tile = el("button", { className:"tile", type:"button" }, [
      el("h3", {}, [dot, cat + " \u2192"]),
      el("div", {}, [
        el("div", { className:"num", textContent: fmt(totals[cat]) }),
        el("div", { className:"sub", textContent: pct + "% of today" }),
        el("div", { className:"share" }, [fill])
      ])
    ]);
    tile.dataset.cat = cat;
    tile.addEventListener("click", () => { const t = todayStr(); showDetails(cat, t, t, "Today"); });
    box.append(tile);
  });
  if (selected) {
    document.querySelectorAll(".tile").forEach(t => {
      t.classList.toggle("active", t.dataset.cat === selected.cat && selected.label === "Today");
    });
  }
}

async function loadSummary() {
  const days = document.getElementById("range").value;
  const res = await fetch("/api/summary?days=" + days);
  const data = await res.json();
  const t = todayStr();

  const totals = { "Work":0, "Learning":0, "Non-Work":0, "Other":0 };
  data.daily.forEach(([d, cat, h]) => { if (d === t) totals[cat] = h; });
  document.getElementById("hero-total").textContent =
    fmt(CATS.reduce((a, k) => a + totals[k], 0));
  renderDonut(totals);
  renderTiles(totals);

  // Daily bars
  const byDay = {};
  data.daily.forEach(([d, cat, h]) => { (byDay[d] = byDay[d] || {})[cat] = h; });
  const dates = Object.keys(byDay).sort().reverse();
  const max = Math.max(0.01, ...dates.map(d => Object.values(byDay[d]).reduce((a, b) => a + b, 0)));
  const daysBox = document.getElementById("days");
  daysBox.replaceChildren();
  if (!dates.length) daysBox.append(el("p", { className:"empty", textContent:"No activity recorded yet." }));
  dates.forEach(d => {
    const total = Object.values(byDay[d]).reduce((a, b) => a + b, 0);
    const bar = buildBar(byDay[d], max, cat => showDetails(cat, d, d, d));
    const lab = el("span", { className:"lab", textContent:d, title:"Show everything from this day" });
    lab.addEventListener("click", () => showDetails("All", d, d, d));
    daysBox.append(el("div", { className:"row" }, [lab, bar, el("span", { className:"num-r", textContent:fmt(total) })]));
  });

  // Top apps
  const appsBox = document.getElementById("apps-list");
  appsBox.replaceChildren();
  if (!data.apps.length) {
    appsBox.append(el("p", { className:"empty", textContent:"Nothing tracked today yet." }));
  } else {
    const table = el("table");
    table.append(el("thead", {}, [el("tr", {}, [
      el("th", { textContent:"App" }), el("th", { textContent:"Category" }),
      el("th", { className:"r", textContent:"Hours" })
    ])]));
    const body = el("tbody");
    data.apps.forEach(([app, cat, h]) => {
      body.append(el("tr", {}, [
        el("td", { textContent:app }), el("td", { textContent:cat }),
        el("td", { className:"r", textContent:fmt(h) })
      ]));
    });
    table.append(body);
    appsBox.append(table);
  }
}

async function loadWeekly() {
  const res = await fetch("/api/weekly?weeks=8");
  const data = await res.json();
  const thisWeek = mondayOf(todayStr());
  const byWeek = {};
  data.weekly.forEach(([w, cat, h]) => { (byWeek[w] = byWeek[w] || {})[cat] = h; });
  const sumOf = w => Object.values(byWeek[w] || {}).reduce((a, b) => a + b, 0);

  const weeks = [];
  for (let i = 0; i < 8; i++) weeks.push(addDays(thisWeek, -7 * i));
  const max = Math.max(0.01, ...weeks.map(sumOf));

  const cur = sumOf(thisWeek), prev = sumOf(addDays(thisWeek, -7));
  const diff = cur - prev;
  document.getElementById("week-compare").textContent =
    "This week so far " + fmt(cur) + " \u00b7 last week " + fmt(prev) +
    " (" + (diff >= 0 ? "+" : "\u2212") + Math.abs(diff).toFixed(2) + " h)";

  const box = document.getElementById("weeks");
  box.replaceChildren();
  weeks.forEach((w, i) => {
    const end = addDays(w, 6);
    const rangeLabel = short(w) + " \u2013 " + short(end);
    const lab = el("span", {
      className: "lab" + (i === 0 ? " now" : ""),
      textContent: i === 0 ? "This week" : rangeLabel,
      title: rangeLabel
    });
    lab.addEventListener("click", () => showDetails("All", w, end, rangeLabel));
    const bar = buildBar(byWeek[w] || {}, max, cat => showDetails(cat, w, end, rangeLabel));
    box.append(el("div", { className:"row wide" }, [lab, bar, el("span", { className:"num-r", textContent:fmt(sumOf(w)) })]));
  });
}

async function loadSites() {
  const days = parseInt(document.getElementById("sites-range").value, 10);
  const res = await fetch("/api/sites?days=" + days);
  const data = await res.json();
  const byHost = {}, order = [];
  data.sites.forEach(([host, cat, h]) => {
    if (!byHost[host]) { byHost[host] = {}; order.push(host); }
    byHost[host][cat] = h;
  });
  const sumOf = host => Object.values(byHost[host]).reduce((a, b) => a + b, 0);
  const box = document.getElementById("sites-list");
  box.replaceChildren();
  if (!order.length) {
    box.append(el("p", { className:"empty", textContent:"No browser pages logged in this period yet." }));
    return;
  }
  const max = Math.max(0.01, ...order.map(sumOf));
  const start = addDays(todayStr(), -(days - 1)), end = todayStr();
  const label = "Last " + days + " days";
  order.forEach(host => {
    const lab = el("span", { className:"lab", textContent:host, title:"Show pages on " + host });
    lab.addEventListener("click", () => showDetails("All", start, end, host + " \u00b7 " + label, host));
    const bar = buildBar(byHost[host], max, cat => showDetails(cat, start, end, host + " \u00b7 " + label, host));
    box.append(el("div", { className:"row site" }, [lab, bar, el("span", { className:"num-r", textContent:fmt(sumOf(host)) })]));
  });
}

/* ---------- Tweet drafts ---------- */

function renderTweets(data) {
  const box = document.getElementById("tweets-list");
  box.replaceChildren();
  document.getElementById("tweets-meta").textContent =
    data.generated_at ? "generated at " + data.generated_at : "";
  if (!data.tweets || !data.tweets.length) {
    box.append(el("p", { className:"empty",
      textContent: data.note || "No drafts yet today. Click Generate drafts." }));
    return;
  }
  data.tweets.forEach(t => {
    const len = t.text.length;
    const copy = el("button", { className:"btn solid sm", type:"button", textContent:"Copy" });
    copy.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(t.text);
        toast("Copied to clipboard.");
      } catch (e) {
        toast("Couldn't copy. Select the text and copy it by hand.");
      }
    });
    const post = el("a", {
      className:"btn outline sm", textContent:"Post on X", target:"_blank", rel:"noopener",
      href:"https://twitter.com/intent/tweet?text=" + encodeURIComponent(t.text)
    });
    box.append(el("div", { className:"tweet" }, [
      el("p", { className:"kind", textContent:t.type }),
      el("p", { className:"text", textContent:t.text }),
      el("div", { className:"foot" }, [
        copy, post,
        el("span", { className:"chars" + (len > 280 ? " over" : ""), textContent: len + " / 280" })
      ])
    ]));
  });
}

let tweetsBusy = false;

async function loadTweets() {
  if (tweetsBusy) return;
  const res = await fetch("/api/tweets");
  if (!res.ok) return;
  const data = await res.json();
  if (tweetsBusy) return;   // a generate started while this was loading; don't paint stale drafts
  renderTweets(data);
}

async function generateTweets() {
  const btn = document.getElementById("tweets-gen");
  btn.disabled = true;
  btn.textContent = "Generating...";
  tweetsBusy = true;
  try {
    const res = await fetch("/api/tweets/generate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}"
    });
    const text = await res.text();
    let data = null;
    try { data = JSON.parse(text); } catch (parseErr) { /* not JSON */ }
    if (!res.ok || !data) {
      throw new Error((data && data.error) || "Server error (HTTP " + res.status + "). Check prod.log.");
    }
    renderTweets(data);
    document.getElementById("tweets").scrollIntoView({ behavior:"smooth", block:"start" });
    toast(data.tweets.length ? "New drafts ready." : (data.note || "No drafts this time."));
  } catch (e) {
    toast(e.message || "Couldn't generate drafts.");
  }
  tweetsBusy = false;
  btn.disabled = false;
  btn.textContent = "Generate drafts";
}

async function load() {
  try {
    await Promise.all([loadSummary(), loadWeekly(), loadSites(), loadDetails(), loadTweets()]);
    document.getElementById("updated").textContent = new Date().toLocaleTimeString();
  } catch (e) {
    document.getElementById("updated").textContent = "failed";
  }
}

/* ---------- Setup ---------- */

function fillCategorySelect(id, allLabel) {
  const sel = document.getElementById(id);
  sel.append(el("option", { value:"All", textContent:allLabel }));
  CATS.forEach(c => sel.append(el("option", { value:c, textContent:c })));
}
fillCategorySelect("search-cat", "All");
fillCategorySelect("hero-cat", "All categories");

const heroRange = document.getElementById("hero-range");
RANGES.forEach(([key, label]) => heroRange.append(el("option", { value:key, textContent:label })));

const minis = document.getElementById("minis");
RANGES.forEach(([key, label]) => {
  const b = el("button", { className:"mini", type:"button", textContent:label });
  b.addEventListener("click", () => { const r = rangeDates(key); showDetails("All", r[0], r[1], r[2]); });
  minis.append(b);
});

document.getElementById("hero-go").addEventListener("click", () => {
  const r = rangeDates(heroRange.value);
  showDetails(document.getElementById("hero-cat").value, r[0], r[1], r[2]);
});

document.getElementById("search-form").addEventListener("submit", e => {
  e.preventDefault();
  const q = document.getElementById("search-q").value.trim();
  if (!q) return;
  showDetails(document.getElementById("search-cat").value, "2000-01-01", todayStr(), 'Search: "' + q + '"', q);
});

document.getElementById("filter").addEventListener("input", renderDetails);
document.getElementById("filter-go").addEventListener("click", renderDetails);
document.getElementById("details-close").addEventListener("click", () => {
  selected = null;
  document.getElementById("details").hidden = true;
  document.querySelectorAll(".tile.active").forEach(t => t.classList.remove("active"));
});
document.getElementById("refresh").addEventListener("click", load);
document.getElementById("btn-today").addEventListener("click", () => { const t = todayStr(); showDetails("All", t, t, "Today"); });
document.getElementById("range").addEventListener("change", loadSummary);
document.getElementById("sites-range").addEventListener("change", loadSites);
document.getElementById("tweets-gen").addEventListener("click", generateTweets);

document.querySelectorAll("#nav a").forEach(a => {
  a.addEventListener("click", () => {
    document.querySelectorAll("#nav a").forEach(x => x.classList.remove("on"));
    a.classList.add("on");
  });
});

load();
setInterval(load, 30000);
</script>
</body>
</html>
"""


def query_summary(days):
    today = datetime.now().date()
    start = (today - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    today_str = today.strftime("%Y-%m-%d")
    conn = sqlite3.connect(DB_PATH, timeout=10)
    try:
        daily = conn.execute(
            """
            SELECT date, category, ROUND(SUM(seconds) / 3600.0, 2)
            FROM activity_log
            WHERE date >= ?
            GROUP BY date, category
            """,
            (start,),
        ).fetchall()
        apps = conn.execute(
            """
            SELECT app_name, category, ROUND(SUM(seconds) / 3600.0, 2) AS hrs
            FROM activity_log
            WHERE date = ?
            GROUP BY app_name, category
            ORDER BY hrs DESC
            LIMIT 10
            """,
            (today_str,),
        ).fetchall()
    finally:
        conn.close()
    return {"today": today_str, "daily": daily, "apps": apps}


def query_weekly(weeks):
    """Hours per category for the last N weeks (weeks start on Monday)."""
    today = datetime.now().date()
    this_monday = today - timedelta(days=today.weekday())
    start = (this_monday - timedelta(weeks=weeks - 1)).strftime("%Y-%m-%d")
    conn = sqlite3.connect(DB_PATH, timeout=10)
    try:
        rows = conn.execute(
            """
            SELECT date(date, 'weekday 0', '-6 days') AS wk, category,
                   ROUND(SUM(seconds) / 3600.0, 2)
            FROM activity_log
            WHERE date >= ?
            GROUP BY wk, category
            """,
            (start,),
        ).fetchall()
    finally:
        conn.close()
    return {"this_week": this_monday.strftime("%Y-%m-%d"), "weekly": rows}


def query_sites(days, limit=12):
    """Browser time grouped by domain, most-visited first. Rows are (domain, category, hours)."""
    today = datetime.now().date()
    start = (today - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    conn = sqlite3.connect(DB_PATH, timeout=10)
    try:
        rows = conn.execute(
            """
            SELECT url, category, SUM(seconds)
            FROM activity_log
            WHERE date >= ? AND COALESCE(url, '') != ''
            GROUP BY url, category
            """,
            (start,),
        ).fetchall()
    finally:
        conn.close()

    by_host = {}
    for url, category, seconds in rows:
        if f":{DASHBOARD_PORT}" in url:
            continue  # the tracker's own dashboard
        host = host_of(url)
        if not host:
            continue
        cats = by_host.setdefault(host, {})
        cats[category] = cats.get(category, 0) + seconds

    ranked = sorted(by_host.items(), key=lambda kv: sum(kv[1].values()), reverse=True)[:limit]
    out = []
    for host, cats in ranked:
        for category, seconds in cats.items():
            out.append([host, category, round(seconds / 3600.0, 3)])
    return {"sites": out}


def query_details(category, start, end, q=""):
    """Pages/windows logged between two dates (inclusive), optionally for one category and/or matching text."""
    sql = """
        SELECT app_name, window_title, COALESCE(url, ''), category,
               ROUND(SUM(seconds) / 3600.0, 3) AS hrs, MAX(date)
        FROM activity_log
        WHERE date >= ? AND date <= ?
    """
    params = [start, end]
    if category != "All":
        sql += " AND category = ?"
        params.append(category)
    if q:
        like = "%" + q.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        sql += (
            " AND (window_title LIKE ? ESCAPE '\\'"
            " OR COALESCE(url, '') LIKE ? ESCAPE '\\'"
            " OR app_name LIKE ? ESCAPE '\\')"
        )
        params += [like, like, like]
    sql += """
        GROUP BY app_name, window_title, COALESCE(url, ''), category
        ORDER BY hrs DESC
        LIMIT 300
    """
    conn = sqlite3.connect(DB_PATH, timeout=10)
    try:
        pages = conn.execute(sql, params).fetchall()
    finally:
        conn.close()
    return {"pages": pages}


def recategorize(title, url, category, scope):
    """Move logged rows to a new category and remember the choice for future tracking.

    scope 'site'  -> every page on this page's domain
    scope 'page'  -> this exact URL (or, for non-browser windows, this exact window title)
    """
    if category not in CATEGORIES:
        raise ValueError("bad category")
    conn = sqlite3.connect(DB_PATH, timeout=10)
    try:
        changed = 0
        if url and scope == "site":
            host = host_of(url)
            if not host:
                raise ValueError("no domain for this page")
            match_type, pattern = "domain", host
            urls = [r[0] for r in conn.execute(
                "SELECT DISTINCT url FROM activity_log WHERE COALESCE(url, '') != ''"
            )]
            targets = [u for u in urls if host_of(u) == host]
            for i in range(0, len(targets), 400):
                chunk = targets[i:i + 400]
                cur = conn.execute(
                    "UPDATE activity_log SET category = ? WHERE url IN (%s)" % ",".join("?" * len(chunk)),
                    [category] + chunk,
                )
                changed += cur.rowcount
        elif url:
            match_type, pattern = "url", norm_url(url)
            cur = conn.execute("UPDATE activity_log SET category = ? WHERE url = ?", (category, url))
            changed = cur.rowcount
        else:
            match_type, pattern = "title", title
            cur = conn.execute(
                "UPDATE activity_log SET category = ? WHERE window_title = ? AND COALESCE(url, '') = ''",
                (category, title),
            )
            changed = cur.rowcount
        conn.execute(
            "INSERT OR REPLACE INTO category_rules (match_type, pattern, category) VALUES (?, ?, ?)",
            (match_type, pattern, category),
        )
        conn.commit()
    finally:
        conn.close()
    load_rules()
    return changed


def valid_date(value):
    try:
        datetime.strptime(value, "%Y-%m-%d")
        return True
    except (TypeError, ValueError):
        return False


class DashboardHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        # pythonw has no stderr, so the default logger would raise errors.
        pass

    def _send(self, status, content_type, body):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status, obj):
        self._send(status, "application/json", json.dumps(obj).encode("utf-8"))

    def _host_ok(self):
        # Blocks DNS-rebinding tricks: only answer requests addressed to localhost.
        host = (self.headers.get("Host") or "").lower()
        return host in (f"localhost:{DASHBOARD_PORT}", f"127.0.0.1:{DASHBOARD_PORT}")

    def _origin_ok(self):
        # Blocks other websites from sending changes to the dashboard in the background.
        origin = (self.headers.get("Origin") or "").lower()
        return origin in (f"http://localhost:{DASHBOARD_PORT}", f"http://127.0.0.1:{DASHBOARD_PORT}")

    def do_GET(self):
        try:
            if not self._host_ok():
                self._send(403, "text/plain", b"Forbidden")
                return
            url = urlparse(self.path)
            q = parse_qs(url.query)
            if url.path == "/":
                self._send(200, "text/html; charset=utf-8", DASHBOARD_HTML.encode("utf-8"))
            elif url.path == "/api/summary":
                try:
                    days = int(q.get("days", ["14"])[0])
                except ValueError:
                    days = 14
                days = max(1, min(days, 365))
                self._json(200, query_summary(days))
            elif url.path == "/api/weekly":
                try:
                    weeks = int(q.get("weeks", ["8"])[0])
                except ValueError:
                    weeks = 8
                weeks = max(1, min(weeks, 52))
                self._json(200, query_weekly(weeks))
            elif url.path == "/api/sites":
                try:
                    days = int(q.get("days", ["7"])[0])
                except ValueError:
                    days = 7
                days = max(1, min(days, 365))
                self._json(200, query_sites(days))
            elif url.path == "/api/details":
                category = q.get("category", ["All"])[0]
                start = q.get("start", [""])[0]
                end = q.get("end", [""])[0]
                text = q.get("q", [""])[0][:200]
                if category not in CATEGORIES + ["All"] or not valid_date(start) or not valid_date(end):
                    self._send(400, "text/plain", b"Bad request")
                    return
                self._json(200, query_details(category, start, end, text))
            elif url.path == "/api/tweets":
                self._json(200, latest_tweets())
            elif url.path == "/favicon.ico":
                try:
                    with open(ICON_PATH, "rb") as f:
                        self._send(200, "image/x-icon", f.read())
                except OSError:
                    self._send(404, "text/plain", b"Not found")
            else:
                self._send(404, "text/plain", b"Not found")
        except Exception:
            logging.exception("Dashboard request failed")
            try:
                self._send(500, "text/plain", b"Server error")
            except Exception:
                pass

    def do_POST(self):
        try:
            if not self._host_ok() or not self._origin_ok():
                self._send(403, "text/plain", b"Forbidden")
                return
            path = urlparse(self.path).path
            if path not in ("/api/recategorize", "/api/tweets/generate"):
                self._send(404, "text/plain", b"Not found")
                return
            if (self.headers.get("Content-Type") or "").split(";")[0].strip() != "application/json":
                self._send(415, "text/plain", b"Unsupported media type")
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > 20000:
                self._send(400, "text/plain", b"Bad request")
                return
            raw = self.rfile.read(length)

            if path == "/api/tweets/generate":
                try:
                    result = generate_tweets()
                except Exception as e:
                    logging.exception("Tweet generation failed")
                    self._json(502, {"error": str(e) or e.__class__.__name__})
                    return
                self._json(200, result)
                return

            data = json.loads(raw.decode("utf-8"))
            title = str(data.get("title", ""))
            page_url = str(data.get("url", ""))
            category = str(data.get("category", ""))
            scope = str(data.get("scope", "page"))
            if scope not in ("page", "site"):
                self._send(400, "text/plain", b"Bad request")
                return
            try:
                changed = recategorize(title, page_url, category, scope)
            except ValueError:
                self._send(400, "text/plain", b"Bad request")
                return
            self._json(200, {"changed": changed})
        except Exception:
            logging.exception("Dashboard POST failed")
            try:
                self._send(500, "text/plain", b"Server error")
            except Exception:
                pass


def start_dashboard():
    global http_server
    try:
        # 127.0.0.1 only: window titles and URLs are private, so nothing else on your network can read them.
        http_server = ThreadingHTTPServer(("127.0.0.1", DASHBOARD_PORT), DashboardHandler)
        threading.Thread(target=http_server.serve_forever, daemon=True).start()
        logging.info("Dashboard running at %s", DASHBOARD_URL)
    except OSError:
        logging.exception("Could not start dashboard on port %s (already in use?)", DASHBOARD_PORT)


def chrome_path():
    candidates = [
        os.path.join(os.environ.get("ProgramFiles", ""), "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
        os.path.join(os.environ.get("ProgramFiles(x86)", ""), "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
        os.path.join(os.environ.get("LocalAppData", ""), "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
        os.path.join(os.environ.get("ProgramFiles", ""), "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(os.environ.get("ProgramFiles(x86)", ""), "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(os.environ.get("LocalAppData", ""), "Google", "Chrome", "Application", "chrome.exe"),
    ]
    return next((p for p in candidates if os.path.exists(p)), None)


def open_url(url):
    path = chrome_path()
    if path:
        subprocess.Popen([path, url])
    else:
        webbrowser.open(url)


def open_dashboard(icon=None, item=None):
    open_url(DASHBOARD_URL)


# ---------- Tray menu ----------

def toggle_tracking(icon, item):
    global is_tracking
    is_tracking = not is_tracking
    icon.icon = create_icon_image("#22c55e" if is_tracking else "#f59e0b")
    icon.title = "Time Tracker: Active" if is_tracking else "Time Tracker: Paused"
    icon.update_menu()
    logging.info("Tracking %s", "resumed" if is_tracking else "paused")


def generate_tweets_from_tray(icon, item):
    """Draft tweets in the background, then show a notification and open the Tweets section."""
    def worker():
        try:
            result = generate_tweets()
        except Exception as e:
            logging.exception("Tweet generation failed")
            try:
                icon.notify(str(e)[:200], "Tweet drafts failed")
            except Exception:
                pass
            return
        count = len(result["tweets"])
        try:
            icon.notify(f"{count} drafts ready." if count else (result["note"] or "No drafts this time."),
                        "Tweet drafts")
        except Exception:
            pass
        if count:
            open_url(DASHBOARD_URL + "#tweets")
    threading.Thread(target=worker, daemon=True).start()


def quit_app(icon, item):
    stop_event.set()
    if http_server:
        threading.Thread(target=http_server.shutdown, daemon=True).start()
    icon.stop()


if __name__ == "__main__":
    try:
        # Prompt for the API key immediately when the app launches.
        if tweets_mod is not None:
            tweets_mod.get_or_prompt_api_key()

        init_db()
        load_rules()
        threading.Thread(target=tracking_loop, daemon=True).start()
        start_dashboard()

        menu = pystray.Menu(
            pystray.MenuItem("Open Dashboard", open_dashboard, default=True),
            pystray.MenuItem(
                lambda item: "Pause Tracking" if is_tracking else "Resume Tracking",
                toggle_tracking,
            ),
            pystray.MenuItem("Generate Tweet Drafts", generate_tweets_from_tray),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit", quit_app),
        )

        tray_icon = pystray.Icon(
            "TimeTracker",
            create_icon_image("#22c55e"),
            "Time Tracker: Active",
            menu,
        )
        tray_icon.run()

    except Exception:
        logging.exception("Fatal error")
        raise