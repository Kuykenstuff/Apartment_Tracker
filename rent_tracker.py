from datetime import datetime
from email.mime.text import MIMEText
import os
import re
import smtplib
import sqlite3
from playwright.sync_api import sync_playwright

# --- Configuration ---
TARGET_URL = "https://belltowerflats.com/floor-plans/"
DB_PATH = "rent_history.db"

SMTP_SERVER = "smtp.gmail.com"
SMTP_PORT = 587
EMAIL_SENDER = os.environ["EMAIL_SENDER"]
EMAIL_APP_PASSWORD = os.environ["EMAIL_APP_PASSWORD"]
EMAIL_RECEIVER = os.environ["EMAIL_RECEIVER"]


def init_db():
  with sqlite3.connect(DB_PATH) as conn:
    # Logs every hourly check for historical tracking
    conn.execute("""
            CREATE TABLE IF NOT EXISTS listings_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                unit_name TEXT NOT NULL,
                price REAL NOT NULL,
                details TEXT,
                scraped_at TEXT NOT NULL
            )
        """)
    # Stores the exact snapshot that was last sent via email
    conn.execute("""
            CREATE TABLE IF NOT EXISTS last_emailed (
                unit_name TEXT PRIMARY KEY,
                price REAL NOT NULL,
                details TEXT
            )
        """)
    # Safely add 'details' column if upgrading from an older rent_history.db
    for table in ("listings_log", "last_emailed"):
      cols = [
          row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
      ]
      if "details" not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN details TEXT")


def fetch_listings(url):
  """Loads belltowerflats.com/floor-plans/ and parses floor plan prices and specs."""
  with sync_playwright() as p:
    browser = p.chromium.launch(headless=True)
    page = browser.new_page()
    page.goto(url, wait_until="networkidle", timeout=30000)
    page_text = page.locator("body").inner_text()
    browser.close()

  # Matches blocks like:
  # A1 ... 1 Bed  1 Bath  777 Sq. Ft.  From $1,104 /mo
  pattern = re.compile(
      r"\b([A-E]\d[A-Z]?)\b[\s\S]{0,80}?"
      r"(Studio|\d+\s*Bed)\s+"
      r"(\d+\s*Bath)\s+"
      r"([\d,]+\s*Sq\.?\s*Ft\.?)[\s\S]{0,60}?"
      r"From\s+\$([\d,]+)\s*/mo",
      re.IGNORECASE,
  )

  listings = {}
  for match in pattern.finditer(page_text):
    plan_name = match.group(1).upper()
    beds = match.group(2).strip()
    baths = match.group(3).strip()
    sqft = match.group(4).strip()
    price = float(match.group(5).replace(",", ""))
    details = f"{beds}, {baths}, {sqft}"

    if plan_name not in listings:
      listings[plan_name] = (price, details)

  return listings


def get_last_emailed_snapshot():
  with sqlite3.connect(DB_PATH) as conn:
    rows = conn.execute(
        "SELECT unit_name, price, details FROM last_emailed"
    ).fetchall()
  return {name: (price, details or "") for name, price, details in rows}


def update_last_emailed_snapshot(current_dict):
  with sqlite3.connect(DB_PATH) as conn:
    conn.execute("DELETE FROM last_emailed")
    conn.executemany(
        "INSERT INTO last_emailed (unit_name, price, details) VALUES (?, ?, ?)",
        [
            (name, price, details)
            for name, (price, details) in current_dict.items()
        ],
    )


def log_listings(current_dict):
  now = datetime.now().isoformat(timespec="seconds")
  with sqlite3.connect(DB_PATH) as conn:
    conn.executemany(
        "INSERT INTO listings_log (unit_name, price, details, scraped_at)"
        " VALUES (?, ?, ?, ?)",
        [
            (name, price, details, now)
            for name, (price, details) in current_dict.items()
        ],
    )


def get_price_history(unit_name):
  """Returns (first_seen_date, list of (date, price) transitions) for a unit."""
  with sqlite3.connect(DB_PATH) as conn:
    rows = conn.execute(
        """
            SELECT price, scraped_at
            FROM listings_log
            WHERE unit_name = ?
            ORDER BY id ASC
            """,
        (unit_name,),
    ).fetchall()

  if not rows:
    return None, []

  first_seen = rows[0][1][:10]  # YYYY-MM-DD
  transitions = []
  for price, scraped_at in rows:
    date_str = scraped_at[:10]
    # Only record when the price differs from the previous distinct price
    if not transitions or transitions[-1][1] != price:
      transitions.append((date_str, price))

  return first_seen, transitions


def format_history_line(unit_name):
  first_seen, transitions = get_price_history(unit_name)
  if not first_seen:
    return "   First seen: Unknown"
  history_str = " -> ".join(
      f"${price:,.0f} ({date_str})" for date_str, price in transitions
  )
  return f"   First seen: {first_seen} | History: {history_str}"


def send_email(subject, body):
  recipients = [
      email.strip() for email in EMAIL_RECEIVER.split(",") if email.strip()
  ]

  msg = MIMEText(body)
  msg["Subject"] = subject
  msg["From"] = EMAIL_SENDER
  msg["To"] = ", ".join(recipients)

  with smtplib.SMTP(SMTP_SERVER, SMTP_PORT) as server:
    server.starttls()
    server.login(EMAIL_SENDER, EMAIL_APP_PASSWORD)
    server.send_message(msg, to_addrs=recipients)


def check_once():
  timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
  print(f"[{timestamp}] Checking {TARGET_URL}...")

  current = fetch_listings(TARGET_URL)
  if not current:
    print(f"[{timestamp}] Warning: 0 listings found. Skipping snapshot update.")
    return

  log_listings(current)
  previous = get_last_emailed_snapshot()

  changes = []
  for name, (price, details) in sorted(current.items()):
    spec = f" ({details})" if details else ""
    if name not in previous:
      changes.append(f"NEW: {name}{spec} — ${price:,.0f}/mo")
    else:
      old_price, _ = previous[name]
      if price != old_price:
        diff = price - old_price
        direction = "DROPPED" if diff < 0 else "INCREASED"
        changes.append(
            f"{direction}: {name}{spec} — ${old_price:,.0f} -> ${price:,.0f}"
            f" ({diff:+,.0f})"
        )

  for name, (old_price, old_details) in sorted(previous.items()):
    if name not in current:
      spec = f" ({old_details})" if old_details else ""
      changes.append(f"REMOVED: {name}{spec} (was ${old_price:,.0f}/mo)")

  if changes:
    report = f"Bell Tower Flats Rent Alert ({timestamp} UTC)\n"
    report += f"Source: {TARGET_URL}\n\n"
    report += "CHANGES SINCE LAST EMAIL:\n" + "\n".join(changes)
    report += "\n\nCURRENT AVAILABLE LISTINGS & PRICE HISTORY:\n"
    for name, (price, details) in sorted(current.items()):
      report += f"• {name} ({details}): ${price:,.0f}/mo\n"
      report += format_history_line(name) + "\n\n"

    send_email(f"Rent Change Alert ({len(changes)} update(s))", report)
    update_last_emailed_snapshot(current)
    print(f"[{timestamp}] Email sent with {len(changes)} change(s).")
  else:
    print(f"[{timestamp}] No changes since last email. No email sent.")


def main():
  init_db()
  check_once()


if __name__ == "__main__":
  main()
