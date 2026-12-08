import os
import sqlite3

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "time_tracker.db")

DASHBOARD_PORT = 8765
LOCAL_HOSTS = ["localhost", "127.0.0.1", "0.0.0.0", "[::1]"]

# Same rules as prod.pyw.
LEARNING_SITES = ["udemy", "coursera", "freecodecamp", "frontend masters", "scrimba",
                  "egghead", "pluralsight", "codecademy", "khan academy"]
LEARNING_WORDS = ["tutorial", "crash course", "full course", "course", "lesson",
                  "walkthrough", "for beginners", "learn ", "how to build", "explained"]
LEARNING_TOPICS = ["react", "next.js", "nextjs", "typescript", "javascript", "python",
                   "tailwind", "node.js", "prisma", "sql", "docker", "git ", "api", "css", "html"]


def norm_url(url):
    u = (url or "").strip().lower()
    if "://" in u:
        u = u.split("://", 1)[1]
    return u.rstrip("/")


def host_of(url):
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


def is_learning(title):
    return any(k in title for k in LEARNING_SITES) or (
        "youtube" in title and any(k in title for k in LEARNING_WORDS + LEARNING_TOPICS)
    )


if not os.path.exists(DB_PATH):
    raise SystemExit(f"No database found at {DB_PATH}. Run prod.pyw first.")

conn = sqlite3.connect(DB_PATH)

# Categories you set by hand on the dashboard are never touched.
try:
    manual = conn.execute("SELECT match_type, pattern FROM category_rules").fetchall()
except sqlite3.OperationalError:
    manual = []
manual_urls = {p for t, p in manual if t == "url"}
manual_domains = {p for t, p in manual if t == "domain"}
manual_titles = {p for t, p in manual if t == "title"}

columns = [row[1] for row in conn.execute("PRAGMA table_info(activity_log)")]
url_expr = "COALESCE(url, '')" if "url" in columns else "''"

rows = conn.execute(
    f"SELECT rowid, window_title, {url_expr} FROM activity_log WHERE category != 'Learning'"
).fetchall()

ids = []
for rowid, title, url in rows:
    title = (title or "").lower()
    url = (url or "").lower()
    # Respect hand-set categories.
    if url:
        if norm_url(url) in manual_urls or host_of(url) in manual_domains:
            continue
    elif title in manual_titles:
        continue
    # Local dev servers stay Work (the tracker's own dashboard doesn't count as one).
    if f":{DASHBOARD_PORT}" not in url and any(h in title or h in url for h in LOCAL_HOSTS):
        continue
    if is_learning(title):
        ids.append(rowid)

conn.executemany("UPDATE activity_log SET category = 'Learning' WHERE rowid = ?", [(i,) for i in ids])
conn.commit()
print(f"Re-categorized {len(ids)} rows as Learning.")
conn.close()