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
                scraped_at TEXT NOT NULL
            )
        """)
    # Stores the exact snapshot that was last sent via email
    conn.execute("""
            CREATE TABLE IF NOT EXISTS last_emailed (
                unit_name TEXT PRIMARY KEY,
                price REAL NOT NULL
            )
        """)


def fetch_listings(url):
  """Loads belltowerflats.com/floor-plans/ and parses floor plan prices with regex."""
  with sync_playwright() as p:
    browser = p.chromium.launch(headless=True)
    page = browser.new_page()
    page.goto(url, wait_until="networkidle", timeout=30000)
    page_text = page.locator("body").inner_text()
    browser.close()

  # Matches blocks like: A1 ... 1 Unit Available ... From $1,104 /mo
  pattern = re.compile(
      r"\b([A-E]\d[A-Z]?)\b[\s\S]{0,120}?From\s+\$([\d,]+)\s*/mo",
      re.IGNORECASE,
  )

  listings = {}
  for match in pattern.finditer(page_text):
    plan_name = match.group(1).upper()
    price = float(match.group(2).replace(",", ""))
    if plan_name not in listings:
      listings[plan_name] = price

  return listings


def get_last_emailed_snapshot():
  with sqlite3.connect(DB_PATH) as conn:
    rows = conn.execute("SELECT unit_name, price FROM last_emailed").fetchall()
  return dict(rows)


def update_last_emailed_snapshot(current_dict):
  with sqlite3.connect(DB_PATH) as conn:
    conn.execute("DELETE FROM last_emailed")
    conn.executemany(
        "INSERT INTO last_emailed (unit_name, price) VALUES (?, ?)",
        current_dict.items(),
    )


def log_listings(current_dict):
  now = datetime.now().isoformat(timespec="seconds")
  with sqlite3.connect(DB_PATH) as conn:
    conn.executemany(
        "INSERT INTO listings_log (unit_name, price, scraped_at) VALUES (?, ?,"
        " ?)",
        [(name, price, now) for name, price in current_dict.items()],
    )


def send_email(subject, body):
  msg = MIMEText(body)
  msg["Subject"] = subject
  msg["From"] = EMAIL_SENDER
  msg["To"] = EMAIL_RECEIVER

  with smtplib.SMTP(SMTP_SERVER, SMTP_PORT) as server:
    server.starttls()
    server.login(EMAIL_SENDER, EMAIL_APP_PASSWORD)
    server.send_message(msg)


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
  for name, price in sorted(current.items()):
    if name not in previous:
      changes.append(f"NEW: {name} — ${price:,.0f}/mo")
    elif price != previous[name]:
      diff = price - previous[name]
      direction = "DROPPED" if diff < 0 else "INCREASED"
      changes.append(
          f"{direction}: {name} — ${previous[name]:,.0f} -> ${price:,.0f}"
          f" ({diff:+,.0f})"
      )

  for name, old_price in sorted(previous.items()):
    if name not in current:
      changes.append(f"REMOVED: {name} (was ${old_price:,.0f}/mo)")

  if changes:
    report = f"Bell Tower Flats Rent Alert ({timestamp} UTC)\n"
    report += f"Source: {TARGET_URL}\n\n"
    report += "CHANGES SINCE LAST EMAIL:\n" + "\n".join(changes)
    report += "\n\nCURRENT AVAILABLE LISTINGS:\n"
    report += "\n".join(
        f"• {name}: ${price:,.0f}/mo" for name, price in sorted(current.items())
    )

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
