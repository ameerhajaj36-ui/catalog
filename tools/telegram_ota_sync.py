#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Tiger Easy — Telegram OTA sync (cloud / CI)
===========================================

Runs in GitHub Actions on a schedule. Reads the Tiger firmware Telegram channel, and for every
firmware post it:
  * identifies the device and version/date/size,
  * splits the "what's new" notes into Arabic / English,
  * collects the post's images,
  * downloads the firmware + images and uploads them to this repo's GitHub Releases
    (permanent public links),
  * writes catalog.json keeping the latest 3 versions per device.

The end-user app then reads catalog.json (raw.githubusercontent) and everything works for everyone,
with no personal PC and no Telegram app kept open.

Auth: a Telethon StringSession created ONCE (see tools/gen_session.py), stored as the
TG_STRING_SESSION repo secret. The channel is private, so a real member account is required.

Environment (provided by the workflow from repo secrets / variables):
    TG_API_ID, TG_API_HASH, TG_STRING_SESSION   -> Telegram login
    TG_CHANNEL                                   -> channel id/username you joined
    GH_REPO                                      -> "owner/catalog" (for release uploads)
    CATALOG_PATH                                 -> catalog.json path (default ./catalog.json)
    MAX_PER_DEVICE                               -> versions kept per device (default 3)
    SCAN_LIMIT                                   -> how many recent messages to scan (default 200)
"""

import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from telethon import TelegramClient
from telethon.sessions import StringSession

# device id -> tokens that identify it in a caption/filename (checked in order; first match wins)
DEVICE_RULES = [
    {"id": "one_billion_v3",     "name": "One Billion V3 – Intelligence (AI-SR)", "tokens": ["one_billion_v3", "one billion v3", "s905x5m", "ai-sr"]},
    {"id": "one_billion_l1",     "name": "One Billion L1",                        "tokens": ["one_billion_l1", "one billion l1", "hi3798", "hisi"]},
    {"id": "one_billion_v2",     "name": "One Billion V2 – ALEXANDER",            "tokens": ["one_billion_v2", "one billion v2", "alexander", "alexandre"]},
    {"id": "one_billion_v1_pro", "name": "One Billion V1 PRO",                    "tokens": ["one_billion_v1_pro", "one billion v1 pro", "v1_pro", "v1 pro"]},
    {"id": "x200_pro_max",       "name": "X200 PRO MAX",                          "tokens": ["x200_pro_max", "x200 pro max"]},
    {"id": "x200_pro",           "name": "X200 PRO (OTT + S2)",                   "tokens": ["x200_pro", "x200 pro"]},
    {"id": "x_one_pro",          "name": "X-One Pro",                             "tokens": ["x-one pro", "x_one_pro", "xone pro"]},
    {"id": "x_one",              "name": "X-One",                                 "tokens": ["x-one", "x_one", "xone"]},
    {"id": "m2000_vega",         "name": "M2000 Vega",                            "tokens": ["m2000", "m-2000", "vega"]},
    {"id": "t3000_forever_ca",   "name": "T3000 FOREVER (CA)",                    "tokens": ["t3000", "t-3000", "forever", "rk3229"]},
]

VERSION_RE = re.compile(r"\b[vV](\d+\.\d+(?:\.\d+)?)\b")
DATE_ISO_RE = re.compile(r"Date\s*:?\s*(\d{4}-\d{2}-\d{2})", re.IGNORECASE)
DATE_NAME_RE = re.compile(r"\b(\d{2})(\d{2})(\d{4})\b")  # ddMMyyyy in a filename
ARABIC_RE = re.compile(r"[؀-ۿ]")
FW_EXT = (".bin", ".zip")

# Only Android receivers belong in this app. These ids are all Android; non-Android posts
# (e.g. "One Million V6" / "Linux 4K") match no rule and are skipped. This keeps the guard explicit.
ANDROID_IDS = {r["id"] for r in DEVICE_RULES}
NON_ANDROID_RE = re.compile(r"\blinux\b", re.IGNORECASE)

# Keep update images light for slow connections.
IMG_MAX_WIDTH = 640
IMG_JPEG_QUALITY = 70
MAX_IMAGES_PER_UPDATE = 3


def sh(args, **kw):
    return subprocess.run(args, check=True, capture_output=True, text=True, **kw)


def match_device(text):
    low = f" {text.lower()} "
    for rule in DEVICE_RULES:
        if any(tok in low for tok in rule["tokens"]):
            return rule
    return None


def split_notes(caption):
    """Return (notesAr, notesEn) from the caption, dropping the header/version/date noise."""
    ar, en = [], []
    for raw in (caption or "").splitlines():
        s = raw.strip(" \t✓✦•·-*🔥🟠❤️")
        if not s or "───" in s or "====" in s:
            continue
        low = s.lower()
        if (low.startswith("new software") or low.startswith("tiger ") or VERSION_RE.fullmatch(s)
                or DATE_ISO_RE.search(s) or "t.me/" in low or "tiger-site" in low or "magic-sw" in low):
            continue
        (ar if ARABIC_RE.search(s) else en).append(s)
    return ("\n".join(ar).strip() or None, "\n".join(en).strip() or None)


def firmware_name(msg):
    if msg.document:
        for attr in msg.document.attributes:
            if getattr(attr, "file_name", None):
                return attr.file_name
    return None


def parse(msg):
    caption = msg.message or ""
    fname = firmware_name(msg)
    if not fname or not fname.lower().endswith(FW_EXT):
        return None
    blob = f"{fname}\n{caption}"
    # Android receivers only: skip anything that isn't a known Android model, or is marked Linux.
    if NON_ANDROID_RE.search(blob):
        return None
    rule = match_device(blob)
    vm = VERSION_RE.search(blob)
    if not rule or rule["id"] not in ANDROID_IDS or not vm:
        return None

    iso = DATE_ISO_RE.search(blob)
    if iso:
        date = iso.group(1)
    else:
        nm = DATE_NAME_RE.search(fname)
        date = f"{nm.group(3)}-{nm.group(2)}-{nm.group(1)}" if nm else datetime.now(timezone.utc).strftime("%Y-%m-%d")

    size_mb = round(msg.document.size / 1048576, 2) if msg.document else None
    notes_ar, notes_en = split_notes(caption)
    return {
        "device_id": rule["id"], "name": rule["name"],
        "version": f"v{vm.group(1)}", "date": date, "sizeMB": size_mb,
        "fileName": fname, "notesAr": notes_ar, "notesEn": notes_en,
    }


def gh_upload(repo, tag, path):
    if not repo:
        return None
    try:
        sh(["gh", "release", "view", tag, "--repo", repo])
    except subprocess.CalledProcessError:
        sh(["gh", "release", "create", tag, "--repo", repo, "--title", tag, "--notes", "Tiger OTA"])
    sh(["gh", "release", "upload", tag, str(path), "--repo", repo, "--clobber"])
    safe = path.name.replace(" ", ".")
    return f"https://github.com/{repo}/releases/download/{tag}/{safe}"


def compress_image(src: Path) -> Path:
    """Shrink an update screenshot so it loads fast on slow links. Falls back to the original."""
    try:
        from PIL import Image
        out = src.with_suffix(".min.jpg")
        with Image.open(src) as im:
            im = im.convert("RGB")
            if im.width > IMG_MAX_WIDTH:
                h = round(im.height * IMG_MAX_WIDTH / im.width)
                im = im.resize((IMG_MAX_WIDTH, h), Image.LANCZOS)
            im.save(out, "JPEG", quality=IMG_JPEG_QUALITY, optimize=True)
        return out
    except Exception as e:  # noqa: BLE001
        print(f"  ! image compress skipped: {e}", file=sys.stderr)
        return src


def sha256(path):
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_catalog(path):
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {"version": "1.2.0", "lastUpdated": "", "apps": [], "devices": []}


def existing_entry(catalog, device_id, version):
    """The update already stored for this device+version, or None."""
    dev = next((d for d in catalog["devices"] if d["id"] == device_id), None)
    if not dev:
        return None
    return next((u for u in dev.get("updates", []) if u.get("version") == version), None)


def upsert(catalog, device_id, name, entry, max_per_device):
    dev = next((d for d in catalog["devices"] if d["id"] == device_id), None)
    if dev is None:
        dev = {"id": device_id, "name": name, "brand": "Tiger", "androidStatus": "confirmed", "updates": []}
        catalog["devices"].append(dev)
    ups = [u for u in dev.get("updates", []) if u.get("version") != entry["version"]]
    ups.append(entry)
    ups.sort(key=lambda u: u.get("date") or "", reverse=True)
    dev["updates"] = ups[:max_per_device]


async def resolve_channel(client, channel):
    """Resolve TG_CHANNEL into a Telethon entity, whatever form it was given in:
    a numeric id (-100...), a @username / t.me/name, or a private invite link (t.me/+hash).
    The account must already be a member of the channel."""
    channel = str(channel).strip()

    # Private invite link or bare hash: t.me/+HASH, t.me/joinchat/HASH, or +HASH
    m = re.search(r"(?:t\.me/\+|t\.me/joinchat/|^\+)([\w-]+)", channel)
    if m:
        from telethon.tl.functions.messages import CheckChatInviteRequest
        from telethon.tl.types import ChatInviteAlready
        invite = await client(CheckChatInviteRequest(m.group(1)))
        if isinstance(invite, ChatInviteAlready):
            return invite.chat
        raise ValueError(
            "The account is not a member of this invite-link channel. "
            "Join the channel once with that account, then re-run."
        )

    # Public username in a t.me link -> keep just the username
    m = re.search(r"t\.me/([\w]+)", channel)
    if m:
        channel = m.group(1)

    # Numeric id like -1001866422667 must be an int for get_entity
    if channel.lstrip("-").isdigit():
        channel = int(channel)

    return await client.get_entity(channel)


async def main_async():
    api_id = int(os.environ["TG_API_ID"])
    api_hash = os.environ["TG_API_HASH"]
    session = os.environ["TG_STRING_SESSION"]
    channel = os.environ["TG_CHANNEL"]
    repo = os.environ.get("GH_REPO", "")
    catalog_path = Path(os.environ.get("CATALOG_PATH", "catalog.json"))
    max_per_device = int(os.environ.get("MAX_PER_DEVICE", "3"))
    scan_limit = int(os.environ.get("SCAN_LIMIT", "200"))

    catalog = load_catalog(catalog_path)
    client = TelegramClient(StringSession(session), api_id, api_hash)
    await client.start()

    # Loading dialogs first puts every channel the account is a member of into Telethon's entity
    # cache, so a private channel resolves by id afterwards.
    try:
        await client.get_dialogs()
        channel = await resolve_channel(client, channel)
    except Exception as e:  # noqa: BLE001
        print(f"Could not resolve channel {channel!r}: {e}", file=sys.stderr)
        await client.disconnect()
        sys.exit(1)
    print(f"Connected. Scanning last {scan_limit} messages of the channel")

    seen_versions = {}  # device_id -> set, to keep only the newest MAX distinct versions
    fw_hosted_this_run = set()  # device ids that used their one firmware-host budget this run
    # Firmware files are huge (up to ~1.5 GB), so a run re-hosts at most ONE firmware per device:
    # the newest version that doesn't yet have a direct link. Across successive runs this backfills
    # the kept versions (newest first) until all MAX_PER_DEVICE have a direct download, while every
    # single run stays short. Versions already hosted are carried over untouched. REHOST_ALL=1 hosts
    # every missing version in one run instead.
    rehost_all = os.environ.get("REHOST_ALL", "").strip() in ("1", "true", "yes")
    changed = False

    async for msg in client.iter_messages(channel, limit=scan_limit):
        meta = parse(msg)
        if not meta:
            continue
        did, ver = meta["device_id"], meta["version"]
        dev_seen = seen_versions.setdefault(did, set())
        if len(dev_seen) >= max_per_device and ver not in dev_seen:
            continue  # already captured enough newer versions for this device
        dev_seen.add(ver)

        prev = existing_entry(catalog, did, ver)
        already_hosted = bool(prev and prev.get("downloadUrl"))
        # Messages arrive newest-first, so the newest not-yet-hosted version gets this run's budget.
        rehost_fw = bool(repo) and not already_hosted and (rehost_all or did not in fw_hosted_this_run)

        download_url = checksum = None
        images = []
        if already_hosted:
            # Keep the file already on Releases; no re-download.
            download_url = prev.get("downloadUrl")
            checksum = prev.get("checksum")
            images = prev.get("images", []) or []
        elif rehost_fw:
            print(f"  + hosting {meta['name']} {ver} ({meta['date']})")
            with tempfile.TemporaryDirectory() as tmp:
                tag = f"{did}-{ver}"
                fw = Path(tmp) / meta["fileName"]
                await msg.download_media(file=str(fw))
                checksum = sha256(fw)
                download_url = gh_upload(repo, tag, fw)
                fw_hosted_this_run.add(did)
                # Images attached to the same post (grouped album) -> compress -> upload.
                for i, img_msg in enumerate(await grouped_images(client, channel, msg)):
                    if i >= MAX_IMAGES_PER_UPDATE:
                        break
                    ip = Path(tmp) / f"{did}_{ver}_{i}.jpg"
                    await img_msg.download_media(file=str(ip))
                    small = compress_image(ip)
                    url = gh_upload(repo, tag, small)
                    if url:
                        images.append(url)
        else:
            # Recorded now; a later run will host it (one older version per run).
            print(f"  . queued {meta['name']} {ver} (will host next run)")

        upsert(catalog, did, meta["name"], {
            "version": ver, "date": meta["date"], "sizeMB": meta["sizeMB"],
            "source": "telegram_ota", "fileName": meta["fileName"],
            "downloadUrl": download_url,
            "pageUrl": os.environ.get("TG_INVITE", "https://t.me/+QR6_cUVzhNIwNmNi"),
            "checksum": checksum, "notesAr": meta["notesAr"], "notesEn": meta["notesEn"],
            "images": images,
        }, max_per_device)
        # Commit only when something materially changed (new version recorded, or one got hosted).
        if prev is None or rehost_fw:
            changed = True

    await client.disconnect()
    if changed:
        catalog["lastUpdated"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        catalog_path.write_text(json.dumps(catalog, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Updated {catalog_path}")
    else:
        print("No new firmware.")
    # Signal the workflow whether to commit.
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write(f"changed={'true' if changed else 'false'}\n")


async def grouped_images(client, channel, msg):
    """Photos posted in the same album (grouped_id) as the firmware message."""
    if not msg.grouped_id:
        return []
    out = []
    async for m in client.iter_messages(channel, limit=20, min_id=msg.id - 10, max_id=msg.id + 10):
        if m.grouped_id == msg.grouped_id and m.photo:
            out.append(m)
    return out


if __name__ == "__main__":
    for v in ("TG_API_ID", "TG_API_HASH", "TG_STRING_SESSION", "TG_CHANNEL"):
        if not os.environ.get(v):
            print(f"Missing env: {v}", file=sys.stderr)
            sys.exit(2)
    import asyncio
    asyncio.run(main_async())
