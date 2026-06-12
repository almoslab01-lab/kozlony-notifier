"""
Magyar Közlöny email notifier
Checks for new issues via RSS, downloads the PDF, and sends it by email.
Run daily via GitHub Actions (see .github/workflows/check_kozlony.yml).
"""

import os
import re
import json
import smtplib
import urllib.request
import xml.etree.ElementTree as ET
from email.mime.multipart import MIMEMultipart
from email.mime.base import MIMEBase
from email.mime.text import MIMEText
from email import encoders
from pathlib import Path

# ── Configuration ─────────────────────────────────────────────────────────────
# Set these as GitHub Actions secrets (or local environment variables for testing)
EMAIL_SENDER   = os.environ["EMAIL_SENDER"]    # e.g. yourname@gmail.com
EMAIL_PASSWORD = os.environ["EMAIL_PASSWORD"]  # Gmail App Password (not your login password)
EMAIL_RECEIVER = os.environ["EMAIL_RECEIVER"]  # where to send the gazette

SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 587

RSS_URL       = "https://www.magyarkozlony.hu/feed"
STATE_FILE    = "last_seen.json"               # tracks the last seen issue GUID

# Only notify for Magyar Közlöny issues (set to False to also get Hivatalos Értesítő)
MK_ONLY = True
# ──────────────────────────────────────────────────────────────────────────────


def load_state() -> dict:
    if Path(STATE_FILE).exists():
        with open(STATE_FILE) as f:
            return json.load(f)
    return {}


def save_state(state: dict):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


def fetch_rss() -> ET.Element:
    req = urllib.request.Request(RSS_URL, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return ET.fromstring(resp.read())


def extract_pdf_url(item: ET.Element) -> str | None:
    """
    The RSS <link> points to the viewer page, e.g.:
      https://www.magyarkozlony.hu/dokumentumok/<hash>/megtekintes
    The PDF download URL follows the pattern in the HTML:
      https://www.magyarkozlony.hu/hivatalos-lapok/<id>/dokumentumok/<hash>/letoltes
    We scrape the viewer page to get the exact PDF link.
    """
    link_el = item.find("link")
    if link_el is None:
        return None
    viewer_url = link_el.text.strip()

    req = urllib.request.Request(viewer_url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            html = resp.read().decode("utf-8", errors="replace")
    except Exception as e:
        print(f"  Could not fetch viewer page: {e}")
        return None

    # Find the letoltes (download) link in the page source
    match = re.search(
        r'href="(https://www\.magyarkozlony\.hu/hivatalos-lapok/[^"]+/letoltes)"',
        html,
    )
    if match:
        return match.group(1)

    # Fallback: construct URL from the viewer URL hash
    hash_match = re.search(r"/dokumentumok/([a-f0-9]+)/megtekintes", viewer_url)
    if hash_match:
        doc_hash = hash_match.group(1)
        # Try the simpler legacy PDF URL pattern
        legacy_match = re.search(r'href="(/pdf/\d+)"', html)
        if legacy_match:
            return "https://www.magyarkozlony.hu" + legacy_match.group(1)
    return None


def download_pdf(pdf_url: str) -> bytes:
    req = urllib.request.Request(pdf_url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        return resp.read()


def send_email(subject: str, body: str, pdf_bytes: bytes, filename: str):
    msg = MIMEMultipart()
    msg["From"]    = EMAIL_SENDER
    msg["To"]      = EMAIL_RECEIVER
    msg["Subject"] = subject

    msg.attach(MIMEText(body, "plain", "utf-8"))

    attachment = MIMEBase("application", "pdf")
    attachment.set_payload(pdf_bytes)
    encoders.encode_base64(attachment)
    attachment.add_header("Content-Disposition", f'attachment; filename="{filename}"')
    msg.attach(attachment)

    with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
        server.starttls()
        server.login(EMAIL_SENDER, EMAIL_PASSWORD)
        server.sendmail(EMAIL_SENDER, EMAIL_RECEIVER, msg.as_string())


def main():
    print("Fetching RSS feed…")
    root = fetch_rss()
    channel = root.find("channel")
    if channel is None:
        print("ERROR: No <channel> element in RSS feed.")
        return

    state = load_state()
    last_guid = state.get("last_guid", "")

    items = channel.findall("item")
    if not items:
        print("No items in RSS feed.")
        return

    # Collect new items (stop at the first one we've already seen)
    new_items = []
    for item in items:
        guid_el = item.find("guid")
        guid = guid_el.text.strip() if guid_el is not None else ""
        title_el = item.find("title")
        title = title_el.text.strip() if title_el is not None else ""

        if guid == last_guid:
            break  # we've reached the last known issue

        if MK_ONLY and "Magyar Közlöny" not in title:
            print(f"  Skipping (not MK): {title}")
            continue

        new_items.append((guid, title, item))

    if not new_items:
        print("No new Magyar Közlöny issues found.")
        return

    # Process new items (oldest first so state is always consistent)
    for guid, title, item in reversed(new_items):
        print(f"New issue found: {title}")

        pub_date_el = item.find("pubDate")
        pub_date = pub_date_el.text.strip() if pub_date_el is not None else "ismeretlen dátum"

        print("  Looking for PDF URL…")
        pdf_url = extract_pdf_url(item)

        if pdf_url is None:
            print("  ERROR: Could not find PDF URL. Sending notification without attachment.")
            link_el = item.find("link")
            link = link_el.text.strip() if link_el is not None else RSS_URL
            body = (
                f"Megjelent egy új Magyar Közlöny:\n\n"
                f"Cím: {title}\n"
                f"Dátum: {pub_date}\n\n"
                f"A PDF-et nem sikerült letölteni. "
                f"Megnyitható itt: {link}"
            )
            send_email(
                subject=f"📰 Új Magyar Közlöny: {title}",
                body=body,
                pdf_bytes=b"",
                filename="",
            )
        else:
            print(f"  Downloading PDF from: {pdf_url}")
            try:
                pdf_bytes = download_pdf(pdf_url)
                size_kb = len(pdf_bytes) // 1024
                print(f"  Downloaded {size_kb} KB. Sending email…")

                safe_title = re.sub(r"[^\w\s\-.]", "", title).strip()
                filename = f"{safe_title}.pdf"

                body = (
                    f"Megjelent egy új Magyar Közlöny:\n\n"
                    f"Cím: {title}\n"
                    f"Dátum: {pub_date}\n\n"
                    f"A PDF csatolva található.\n\n"
                    f"Letöltési link: {pdf_url}"
                )

                send_email(
                    subject=f"📰 Új Magyar Közlöny: {title}",
                    body=body,
                    pdf_bytes=pdf_bytes,
                    filename=filename,
                )
                print(f"  Email sent to {EMAIL_RECEIVER}.")
            except Exception as e:
                print(f"  ERROR downloading/sending PDF: {e}")

        # Update state after each successful notification
        state["last_guid"] = guid
        save_state(state)

    print("Done.")


if __name__ == "__main__":
    main()
