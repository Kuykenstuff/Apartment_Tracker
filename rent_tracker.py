from datetime import datetime
from email.mime.multipart import MIMEMultipart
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

  first_seen = rows[0][1][:10]
  transitions = []
  for price, scraped_at in rows:
    date_str = scraped_at[:10]
    if not transitions or transitions[-1][1] != price:
      transitions.append((date_str, price))

  return first_seen, transitions


def build_email_html(timestamp, changes, current):
  """Builds a clean, responsive HTML email with styled tables."""
  # Build rows for the "Changes" table
  change_rows = ""
  for status, name, details, summary, color in changes:
    change_rows += f"""
        <tr>
            <td style="padding: 8px 12px; border-bottom: 1px solid #e5e7eb; font-weight: bold; color: {color};">{status}</td>
            <td style="padding: 8px 12px; border-bottom: 1px solid #e5e7eb; font-weight: 600;">{name}</td>
            <td style="padding: 8px 12px; border-bottom: 1px solid #e5e7eb; color: #4b5563;">{details}</td>
            <td style="padding: 8px 12px; border-bottom: 1px solid #e5e7eb;">{summary}</td>
        </tr>"""

  # Build rows for the "Current Available Listings" table
  listing_rows = ""
  for idx, (name, (price, details)) in enumerate(sorted(current.items())):
    bg = "#f9fafb" if idx % 2 == 1 else "#ffffff"
    first_seen, transitions = get_price_history(name)
    history_str = (
        " &rarr; ".join(
            f"${p:,.0f} <span style='color:#6b7280;'>({d})</span>"
            for d, p in transitions
        )
        if transitions
        else "N/A"
    )

    listing_rows += f"""
        <tr style="background-color: {bg};">
            <td style="padding: 10px 12px; border-bottom: 1px solid #e5e7eb; font-weight: 600; vertical-align: top;">{name}</td>
            <td style="padding: 10px 12px; border-bottom: 1px solid #e5e7eb; color: #374151; vertical-align: top;">{details}</td>
            <td style="padding: 10px 12px; border-bottom: 1px solid #e5e7eb; font-weight: 600; white-space: nowrap; vertical-align: top;">${price:,.0f}/mo</td>
            <td style="padding: 10px 12px; border-bottom: 1px solid #e5e7eb; color: #4b5563; white-space: nowrap; vertical-align: top;">{first_seen or 'Unknown'}</td>
            <td style="padding: 10px 12px; border-bottom: 1px solid #e5e7eb; font-size: 13px; color: #374151; vertical-align: top;">{history_str}</td>
        </tr>"""

  return f"""
    <html>
      <body style="font-family: Arial, Helvetica, sans-serif; color: #111827; line-height: 1.5; max-width: 820px; margin: 0 auto; padding: 16px;">
        <h2 style="margin-bottom: 4px; color: #1f2937;">Bell Tower Flats Rent Alert</h2>
        <p style="margin-top: 0; font-size: 13px; color: #6b7280;">
          Checked: {timestamp} UTC &bull; <a href="{TARGET_URL}" style="color: #2563eb; text-decoration: none;">View Floor Plans</a>
        </p>

        <h3 style="margin-top: 24px; margin-bottom: 8px; color: #1f2937;">Changes Since Last Email</h3>
        <table style="width: 100%; border-collapse: collapse; font-size: 14px; border: 1px solid #e5e7eb;">
          <thead>
            <tr style="background-color: #1f2937; color: #ffffff; text-align: left;">
              <th style="padding: 8px 12px;">Status</th>
              <th style="padding: 8px 12px;">Plan</th>
              <th style="padding: 8px 12px;">Details</th>
              <th style="padding: 8px 12px;">Price Update</th>
            </tr>
          </thead>
          <tbody>
            {change_rows}
          </tbody>
        </table>

        <h3 style="margin-top: 28px; margin-bottom: 8px; color: #1f2937;">Current Available Listings &amp; Price History</h3>
        <table style="width: 100%; border-collapse: collapse; font-size: 14px; border: 1px solid #e5e7eb;">
          <thead>
            <tr style="background-color: #1f2937; color: #ffffff; text-align: left;">
              <th style="padding: 10px 12px;">Plan</th>
              <th style="padding: 10px 12px;">Details</th>
              <th style="padding: 10px 12px;">Current Rent</th>
              <th style="padding: 10px 12px;">First Seen</th>
              <th style="padding: 10px 12px;">Price History</th>
            </tr>
          </thead>
          <tbody>
            {listing_rows}
          </tbody>
        </table>
      </body>
    </html>
    """


def send_email(subject, plain_body, html_body):
  recipients = [
      email.strip() for email in EMAIL_RECEIVER.split(",") if email.strip()
  ]

  msg = MIMEMultipart("alternative")
  msg["Subject"] = subject
  msg["From"] = EMAIL_SENDER
  msg["To"] = ", ".join(recipients)

  msg.attach(MIMEText(plain_body, "plain"))
  msg.attach(MIMEText(html_body, "html"))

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
  plain_changes = []

  for name, (price, details) in sorted(current.items()):
    if name not in previous:
      changes.append(("NEW", name, details, f"${price:,.0f}/mo", "#2563eb"))
      plain_changes.append(f"NEW: {name} ({details}) — ${price:,.0f}/mo")
    else:
      old_price, _ = previous[name]
      if price != old_price:
        diff = price - old_price
        if diff < 0:
          status, color = "DROPPED", "#15803d"
        else:
          status, color = "INCREASED", "#b91c1c"
        summary = f"${old_price:,.0f} &rarr; ${price:,.0f} ({diff:+,.0f})"
        changes.append((status, name, details, summary, color))
        plain_changes.append(
            f"{status}: {name} ({details}) — ${old_price:,.0f} ->"
            f" ${price:,.0f} ({diff:+,.0f})"
        )

  for name, (old_price, old_details) in sorted(previous.items()):
    if name not in current:
      changes.append((
          "REMOVED",
          name,
          old_details,
          f"Was ${old_price:,.0f}/mo",
          "#6b7280",
      ))
      plain_changes.append(
          f"REMOVED: {name} ({old_details}) (was ${old_price:,.0f}/mo)"
      )

  if changes:
    plain_body = f"Bell Tower Flats Rent Alert ({timestamp} UTC)\n{TARGET_URL}\n\n"
    plain_body += "CHANGES:\n" + "\n".join(plain_changes) + "\n\n"
    plain_body += "CURRENT AVAILABLE LISTINGS:\n"
    for name, (price, details) in sorted(current.items()):
      plain_body += f"• {name} ({details}): ${price:,.0f}/mo\n"

    html_body = build_email_html(timestamp, changes, current)
    send_email(
        f"Rent Change Alert ({len(changes)} update(s))", plain_body, html_body
    )
    update_last_emailed_snapshot(current)
    print(f"[{timestamp}] Email sent with {len(changes)} change(s).")
  else:
    print(f"[{timestamp}] No changes since last email. No email sent.")


def main():
  init_db()
  check_once()


if __name__ == "__main__":
  main()
