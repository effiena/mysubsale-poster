"""MySubsale Homes auto-poster.

Reads the next house marked "ready" in a Google Sheet, downloads the photos
from its Google Drive folder, posts them to a Telegram channel as one album
(caption on the first photo), then marks the row "posted".

Run once and exit. Schedule it with Railway Cron.
"""
import io
import json
import os
import re
import sys

import requests
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

def _env(name, default=None):
    value = os.environ.get(name, default)
    if value is None:
        sys.exit(f"Missing environment variable: {name}")
    return value.strip()  # removes stray spaces, tabs and new lines


BOT_TOKEN = _env("TELEGRAM_BOT_TOKEN")
CHAT_ID = _env("TELEGRAM_CHAT_ID", "@mysubsalehomes")
SHEET_ID = _env("SHEET_ID")
_m = re.search(r"/d/([A-Za-z0-9_-]+)", SHEET_ID)  # allow a full sheet link too
if _m:
    SHEET_ID = _m.group(1)
SHEET_NAME = _env("SHEET_NAME", "Subsale")
MAX_PHOTOS = min(int(_env("MAX_PHOTOS", "10")), 10)
POSTS_PER_RUN = int(_env("POSTS_PER_RUN", "1"))
CREDS_JSON = _env("GOOGLE_SERVICE_ACCOUNT_JSON")

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive.readonly",
]
TG = f"https://api.telegram.org/bot{BOT_TOKEN}"


def col_letter(index):
    """0 -> A, 25 -> Z, 26 -> AA"""
    s = ""
    index += 1
    while index:
        index, r = divmod(index - 1, 26)
        s = chr(65 + r) + s
    return s


def get_services():
    info = json.loads(CREDS_JSON)
    creds = service_account.Credentials.from_service_account_info(info, scopes=SCOPES)
    sheets = build("sheets", "v4", credentials=creds, cache_discovery=False)
    drive = build("drive", "v3", credentials=creds, cache_discovery=False)
    return sheets, drive


def folder_id_from_row(row, idx):
    fid = row[idx["Folder ID"]].strip() if idx.get("Folder ID") is not None and len(row) > idx["Folder ID"] else ""
    if fid:
        return fid
    link = row[idx["Media Link"]] if idx.get("Media Link") is not None and len(row) > idx["Media Link"] else ""
    m = re.search(r"folders/([A-Za-z0-9_-]+)", link)
    return m.group(1) if m else ""


def list_photos(drive, folder_id):
    resp = drive.files().list(
        q=f"'{folder_id}' in parents and mimeType contains 'image/' and trashed = false",
        orderBy="name",
        pageSize=MAX_PHOTOS,
        fields="files(id,name,mimeType)",
        supportsAllDrives=True,
        includeItemsFromAllDrives=True,
    ).execute()
    return resp.get("files", [])


def download(drive, file_id):
    request = drive.files().get_media(fileId=file_id, supportsAllDrives=True)
    buf = io.BytesIO()
    downloader = MediaIoBaseDownload(buf, request)
    done = False
    while not done:
        _, done = downloader.next_chunk()
    return buf.getvalue()


def tg_check(resp):
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram error: {data.get('description')}")
    return data


def send_photos(photos, caption):
    """photos: list of (name, bytes, mime). Caption goes on the first photo."""
    caption = (caption or "")[:1024]
    if len(photos) == 1:
        name, content, mime = photos[0]
        r = requests.post(
            f"{TG}/sendPhoto",
            data={"chat_id": CHAT_ID, "caption": caption},
            files={"photo": (name, content, mime)},
            timeout=120,
        )
        return tg_check(r)

    media, files = [], {}
    for i, (name, content, mime) in enumerate(photos):
        key = f"photo{i}"
        item = {"type": "photo", "media": f"attach://{key}"}
        if i == 0 and caption:
            item["caption"] = caption
        media.append(item)
        files[key] = (name, content, mime)
    r = requests.post(
        f"{TG}/sendMediaGroup",
        data={"chat_id": CHAT_ID, "media": json.dumps(media)},
        files=files,
        timeout=300,
    )
    return tg_check(r)


def set_status(sheets, status_col, row_number, value):
    sheets.spreadsheets().values().update(
        spreadsheetId=SHEET_ID,
        range=f"'{SHEET_NAME}'!{col_letter(status_col)}{row_number}",
        valueInputOption="USER_ENTERED",
        body={"values": [[value]]},
    ).execute()


def main():
    sheets, drive = get_services()
    result = sheets.spreadsheets().values().get(
        spreadsheetId=SHEET_ID,
        range=f"'{SHEET_NAME}'!A:Z",
        valueRenderOption="FORMATTED_VALUE",
    ).execute()
    rows = result.get("values", [])
    if not rows:
        print("Sheet is empty.")
        return

    headers = [h.strip() for h in rows[0]]
    idx = {h: i for i, h in enumerate(headers)}
    for needed in ("Status", "Caption"):
        if needed not in idx:
            sys.exit(f"Missing column header: {needed}")

    posted = 0
    for n, row in enumerate(rows[1:], start=2):  # n = sheet row number
        if posted >= POSTS_PER_RUN:
            break
        status = row[idx["Status"]].strip().lower() if len(row) > idx["Status"] else ""
        if status != "ready":
            continue

        caption = row[idx["Caption"]] if len(row) > idx["Caption"] else ""
        folder = folder_id_from_row(row, idx)
        print(f"Row {n}: posting...")

        try:
            if not folder:
                raise RuntimeError("no Drive folder link")
            files = list_photos(drive, folder)
            if not files:
                raise RuntimeError("no photos in folder")
            photos = [(f["name"], download(drive, f["id"]), f["mimeType"]) for f in files]
            send_photos(photos, caption)
        except Exception as e:  # mark the row so it does not retry forever
            print(f"Row {n}: FAILED - {e}")
            set_status(sheets, idx["Status"], n, f"error: {str(e)[:80]}")
            posted += 1
            continue

        set_status(sheets, idx["Status"], n, "posted")
        print(f"Row {n}: posted {len(photos)} photo(s).")
        posted += 1

    if posted == 0:
        print("Nothing marked ready.")


if __name__ == "__main__":
    main()
