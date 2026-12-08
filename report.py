import os
import sqlite3

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "time_tracker.db")

if not os.path.exists(DB_PATH):
    raise SystemExit(f"No database found at {DB_PATH}. Run prod.pyw first.")

conn = sqlite3.connect(DB_PATH)
cursor = conn.cursor()

cursor.execute("""
    SELECT date, category, ROUND(SUM(seconds) / 3600.0, 2) AS hours
    FROM activity_log
    GROUP BY date, category
    ORDER BY date DESC
""")

rows = cursor.fetchall()
if not rows:
    print("No activity recorded yet.")
for date, category, hours in rows:
    print(f"Date: {date} | Category: {category:<10} | Hours: {hours}")

conn.close()