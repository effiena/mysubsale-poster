"""MySubsale Homes auto-poster.

Reads the next house marked "ready" in a Google Sheet, downloads the photos
from its Google Drive folder, posts them to a Telegram channel as one album
(caption on the first photo), then marks the row "posted".

Run once and exit. Schedule it with Railway Cron.
"""
import hashlib
import io
import json
import os
import re
import secrets
import sys
import time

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

# Threads (optional). Up to two accounts. Posting turns on only if Cloudinary
# and at least one account (user id + token) are set.
CLD_NAME = _env("CLOUDINARY_CLOUD_NAME", "")
CLD_KEY = _env("CLOUDINARY_API_KEY", "")
CLD_SECRET = _env("CLOUDINARY_API_SECRET", "")
ACCOUNTS = []
for _suffix, _columns, _caption_cols in (
    ("", ["Threads 1", "Threads"], ["Caption 1"]),
    ("_2", ["Threads 2"], ["Caption 2"]),
):
    _uid = _env("THREADS_USER_ID" + _suffix, "")
    _tok = _env("THREADS_ACCESS_TOKEN" + _suffix, "")
    if _uid and _tok:
        ACCOUNTS.append({"user": _uid, "token": _tok, "columns": _columns, "caption_cols": _caption_cols})
# If PUBLIC_BASE_URL is set, photos for Threads are hosted by this Railway app
# (see app.py) instead of Cloudinary.
PUBLIC_BASE_URL = _env("PUBLIC_BASE_URL", "").rstrip("/")
PHOTO_DIR = _env("PHOTO_DIR", "/tmp/photos")
HOSTED = []
THREADS_ON = bool(ACCOUNTS) and (bool(PUBLIC_BASE_URL) or all([CLD_NAME, CLD_KEY, CLD_SECRET]))
if _env("DISABLE_THREADS", "").lower() in ("1", "true", "yes"):
    THREADS_ON = False  # Telegram only; the Threads columns are ignored
TH = "https://graph.threads.net/v1.0"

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


def upload_public(content, name):
    """Threads needs a public image URL.
    With PUBLIC_BASE_URL set, the photo is saved here and served by app.py.
    Otherwise it is uploaded to Cloudinary."""
    if PUBLIC_BASE_URL:
        os.makedirs(PHOTO_DIR, exist_ok=True)
        ext = os.path.splitext(name)[1].lower()
        if ext not in (".jpg", ".jpeg", ".png"):
            ext = ".jpg"
        fname = secrets.token_urlsafe(18) + ext  # unguessable name
        path = os.path.join(PHOTO_DIR, fname)
        with open(path, "wb") as f:
            f.write(content)
        HOSTED.append(path)
        return f"{PUBLIC_BASE_URL}/photos/{fname}"
    ts = str(int(time.time()))
    folder = "mysubsale"
    signature = hashlib.sha1(f"folder={folder}&timestamp={ts}{CLD_SECRET}".encode()).hexdigest()
    r = requests.post(
        f"https://api.cloudinary.com/v1_1/{CLD_NAME}/image/upload",
        data={"api_key": CLD_KEY, "timestamp": ts, "folder": folder, "signature": signature},
        files={"file": (name, content)},
        timeout=120,
    )
    data = r.json()
    if "secure_url" not in data:
        raise RuntimeError(f"Cloudinary error: {data.get('error', {}).get('message', data)}")
    return data["secure_url"]


def th_post(path, token, **params):
    r = requests.post(f"{TH}/{path}", data={**params, "access_token": token}, timeout=60)
    data = r.json()
    if "id" not in data:
        raise RuntimeError(f"Threads error: {data.get('error', {}).get('message', data)}")
    return data["id"]


def th_wait(container_id, token):
    for _ in range(40):
        r = requests.get(
            f"{TH}/{container_id}",
            params={"fields": "status,error_message", "access_token": token},
            timeout=30,
        )
        data = r.json()
        status = data.get("status")
        if status == "FINISHED":
            return
        if status in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Threads media {status}: {data.get('error_message', '')}")
        time.sleep(3)
    raise RuntimeError("Threads media took too long to process")


def send_threads(urls, caption, account):
    """Single photo or a carousel (2-10 photos). urls = public image links."""
    text = (caption or "")[:500]
    user, token = account["user"], account["token"]
    if len(urls) == 1:
        container = th_post(f"{user}/threads", token, media_type="IMAGE", image_url=urls[0], text=text)
    else:
        children = []
        for u in urls:
            cid = th_post(f"{user}/threads", token, media_type="IMAGE", image_url=u, is_carousel_item="true")
            th_wait(cid, token)
            children.append(cid)
        container = th_post(
            f"{user}/threads", token, media_type="CAROUSEL", children=",".join(children), text=text
        )
    th_wait(container, token)
    return th_post(f"{user}/threads_publish", token, creation_id=container)


def set_status(sheets, status_col, row_number, value):
    sheets.spreadsheets().values().update(
        spreadsheetId=SHEET_ID,
        range=f"'{SHEET_NAME}'!{col_letter(status_col)}{row_number}",
        valueInputOption="USER_ENTERED",
        body={"values": [[value]]},
    ).execute()


class Header(dict):
    """Column lookup that ignores case, spaces, hyphens and underscores,
    so 'Threads 2', 'Threads-2' and 'threads_2' all match."""

    @staticmethod
    def _n(key):
        return re.sub(r"[\s_-]+", " ", str(key).strip()).lower()

    def __init__(self, headers):
        super().__init__()
        for i, h in enumerate(headers):
            super().__setitem__(self._n(h), i)

    def __getitem__(self, key):
        return super().__getitem__(self._n(key))

    def get(self, key, default=None):
        return super().get(self._n(key), default)

    def __contains__(self, key):
        return super().__contains__(self._n(key))


def cell(row, idx, name):
    i = idx.get(name)
    return row[i].strip() if i is not None and len(row) > i else ""


def fetch_photos(drive, row, idx):
    folder = folder_id_from_row(row, idx)
    if not folder:
        raise RuntimeError("no Drive folder link")
    files = list_photos(drive, folder)
    if not files:
        raise RuntimeError("no photos in folder")
    return [(f["name"], download(drive, f["id"]), f["mimeType"]) for f in files]


def cleanup_hosted():
    while HOSTED:
        try:
            os.remove(HOSTED.pop())
        except OSError:
            pass


def main():
    try:
        run_job()
    finally:
        cleanup_hosted()


def run_job():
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

    # Find the header row: the first row that has both Status and Caption.
    # (Works even if you add a title row above the headers.)
    hdr = None
    for r_i, r in enumerate(rows[:15]):
        names = {Header._n(c) for c in r}
        if "status" in names and "caption" in names:
            hdr = r_i
            break
    if hdr is None:
        sys.exit("Could not find a header row with both 'Status' and 'Caption' in the first 15 rows.")
    headers = [h.strip() for h in rows[hdr]]
    idx = Header(headers)
    for needed in ("Status", "Caption"):
        if needed not in idx:
            sys.exit(f"Missing column header: {needed}")
    accounts = []
    if THREADS_ON:
        for acc in ACCOUNTS:
            col = next((c for c in acc["columns"] if c in idx), None)
            if col is None:
                print(f"Add a column headed '{acc['columns'][0]}' to post to that Threads account.")
                continue
            cap_col = next((c for c in acc["caption_cols"] if c in idx), None)
            accounts.append({**acc, "column": col, "caption_col": cap_col})

    handled = 0
    for n, row in enumerate(rows[hdr + 1:], start=hdr + 2):  # n = sheet row number
        if handled >= POSTS_PER_RUN:
            break
        status = cell(row, idx, "Status").lower()
        do_telegram = status == "ready"
        todo = []  # Threads accounts to post to for this row
        for acc in accounts:
            th_status = cell(row, idx, acc["column"]).lower()
            if (do_telegram and th_status != "posted") or th_status == "ready":
                todo.append(acc)
        if not (do_telegram or todo):
            continue

        handled += 1
        print(f"Row {n}: telegram={do_telegram} threads={[a['column'] for a in todo]}")
        main_caption = row[idx["Caption"]] if len(row) > idx["Caption"] else ""
        try:
            photos = fetch_photos(drive, row, idx)
        except Exception as e:
            print(f"Row {n}: FAILED - {e}")
            if do_telegram:
                set_status(sheets, idx["Status"], n, f"error: {str(e)[:80]}")
            for acc in todo:
                set_status(sheets, idx[acc["column"]], n, f"error: {str(e)[:80]}")
            continue

        telegram_ok = True
        if do_telegram:
            try:
                send_photos(photos, main_caption)
                set_status(sheets, idx["Status"], n, "posted")
                print(f"Row {n}: Telegram posted {len(photos)} photo(s).")
            except Exception as e:
                telegram_ok = False
                print(f"Row {n}: Telegram FAILED - {e}")
                set_status(sheets, idx["Status"], n, f"error: {str(e)[:80]}")

        if todo and telegram_ok:
            try:
                urls = [upload_public(content, name) for name, content, _ in photos]
            except Exception as e:
                urls = None
                for acc in todo:
                    set_status(sheets, idx[acc["column"]], n, f"error: {str(e)[:80]}")
                print(f"Row {n}: upload FAILED - {e}")
            if urls:
                for acc in todo:
                    cc = acc["caption_col"]
                    cap = main_caption
                    if cc and len(row) > idx[cc] and row[idx[cc]].strip():
                        cap = row[idx[cc]]
                    try:
                        send_threads(urls, cap, acc)
                        set_status(sheets, idx[acc["column"]], n, "posted")
                        print(f"Row {n}: {acc['column']} posted.")
                    except Exception as e:
                        print(f"Row {n}: {acc['column']} FAILED - {e}")
                        set_status(sheets, idx[acc["column"]], n, f"error: {str(e)[:80]}")

    if handled == 0:
        print("Nothing to post.")


if __name__ == "__main__":
    main()
