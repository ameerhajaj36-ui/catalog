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
    {"id": "premium_x18800",     "name": "Tiger Premium X18800 AI-SR",             "tokens": ["x18800"]},
    {"id": "premium_x18000_pro", "name": "Tiger Premium X18000 PRO 8K",            "tokens": ["x18000 pro", "x18000_pro", "x18000pro"]},
    {"id": "premium_x18000",     "name": "Tiger Premium X18000 8K",                "tokens": ["x18000"]},
    {"id": "one_billion_v3",     "name": "One Billion V3 – Intelligence (AI-SR)", "tokens": ["one_billion_v3", "one billion v3", "one_billion v3", "s905x5m", "ai-sr"]},
    {"id": "one_billion_l1",     "name": "One Billion L1",                        "tokens": ["one_billion_l1", "one billion l1", "hi3798", "hisi"]},
    {"id": "one_billion_v2",     "name": "One Billion V2 – ALEXANDER",            "tokens": ["one_billion_v2", "one billion v2", "alexander", "alexandre"]},
    {"id": "one_billion_v1_pro", "name": "One Billion V1 PRO",                    "tokens": ["one_billion_v1_pro", "one billion v1 pro", "v1_pro", "v1 pro"]},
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


_EDGE_RE = re.compile(r"^[^\w؀-ۿ]+|[^\w؀-ۿ)\].]+$")
_CHIP_RE = re.compile(r"^[A-Za-z0-9_\-]+$")


def split_notes(caption):
    ar, en = [], []
    for raw in (caption or "").splitlines():
        s = _EDGE_RE.sub("", raw.strip()).strip(" \t-—=•·*")
        if not s or "───" in s or "====" in s:
            continue
        low = s.lower()
        if (low.startswith("new software") or low.startswith("tiger ")
                or "official website" in low or low.endswith("official:") or low.endswith("official")
                or VERSION_RE.fullmatch(s) or DATE_ISO_RE.search(s)
                or "http" in low or "t.me/" in low or "tiger-site" in low or "magic-sw" in low):
            continue
        if _CHIP_RE.fullmatch(s) and any(c.isdigit() for c in s):
            continue
        (ar if ARABIC_RE.search(s) else en).append(s)
    return ("\n".join(ar).strip() or None, "\n".join(en).strip() or None)


def firmware_name(msg):
    if msg.document:
        for attr in msg.document.attributes:
            if getattr(attr, "file_name", None):
                return attr.file_name
    return None


def valid_iso_date(raw):
    try:
        datetime.strptime(raw, "%Y-%m-%d")
        return raw
    except ValueError:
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
    vm = VERSION_RE.search(caption) or VERSION_RE.search(fname)
    if not rule or rule["id"] not in ANDROID_IDS or not vm:
        return None

    iso = DATE_ISO_RE.search(caption) or DATE_ISO_RE.search(blob)
    date = valid_iso_date(iso.group(1)) if iso else None
    if not date:
        nm = DATE_NAME_RE.search(fname)
        date = valid_iso_date(f"{nm.group(3)}-{nm.group(2)}-{nm.group(1)}") if nm else None
    if not date:
        date = (msg.date or datetime.now(timezone.utc)).strftime("%Y-%m-%d")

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
    # GitHub Releases normalizes spaces and parentheses in uploaded asset filenames; upload a clean
    # ASCII filename so the public download URL is always deterministic, and verify the real asset URL.
    clean_stem = re.sub(r"[^A-Za-z0-9_-]+", ".", path.stem).strip(".") or "file"
    clean_name = f"{clean_stem}{path.suffix}"
    upload_path = path if clean_name == path.name else path.with_name(clean_name)
    if upload_path != path:
        path.replace(upload_path)
    try:
        sh(["gh", "release", "view", tag, "--repo", repo])
    except subprocess.CalledProcessError:
        sh(["gh", "release", "create", tag, "--repo", repo, "--title", tag, "--notes", "Tiger OTA"])
    sh(["gh", "release", "upload", tag, str(upload_path), "--repo", repo, "--clobber"])
    try:
        assets_json = sh(["gh", "release", "view", tag, "--repo", repo, "--json", "assets"]).stdout
        assets = json.loads(assets_json).get("assets", [])
        match = next((a for a in assets if a.get("name") == upload_path.name), None)
        if match and match.get("url"):
            return match["url"]
    except Exception:  # noqa: BLE001
        pass
    return f"https://github.com/{repo}/releases/download/{tag}/{upload_path.name}"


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


def existing_entry(catalog, device_id, version, date, file_name=None):
    dev = next((d for d in catalog["devices"] if d["id"] == device_id), None)
    if not dev:
        return None
    ups = dev.get("updates", [])
    hit = next((u for u in ups if u.get("version") == version and u.get("date") == date), None)
    if hit is not None or not file_name:
        return hit
    return next((u for u in ups if u.get("fileName") == file_name), None)


def release_tag_from_url(url, default_tag):
    if url:
        m = re.search(r"/releases/download/([^/]+)/", url)
        if m:
            return m.group(1)
    return default_tag


def version_tuple(ver):
    nums = [int(x) for x in re.findall(r"\d+", ver or "")]
    return tuple((nums + [0, 0, 0])[:3])


def upsert(catalog, device_id, name, entry, max_per_device):
    dev = next((d for d in catalog["devices"] if d["id"] == device_id), None)
    if dev is None:
        dev = {"id": device_id, "name": name, "brand": "Tiger", "androidStatus": "confirmed", "updates": []}
        catalog["devices"].append(dev)
    ups = [
        u for u in dev.get("updates", [])
        if not (
            (u.get("version") == entry["version"] and u.get("date") == entry["date"])
            or (entry.get("fileName") and u.get("fileName") == entry.get("fileName"))
        )
    ]
    ups.append(entry)
    ups.sort(key=lambda u: (u.get("date") or "", version_tuple(u.get("version"))), reverse=True)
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
        did, ver, date = meta["device_id"], meta["version"], meta["date"]
        dev_seen = seen_versions.setdefault(did, set())
        # Keep each device's newest max_per_device FILES, by date (version, date) is one release.
        key = (ver, date)
        if key in dev_seen:
            continue
        if len(dev_seen) >= max_per_device:
            continue
        dev_seen.add(key)

        prev = existing_entry(catalog, did, ver, date, meta["fileName"])
        prev_url = prev.get("downloadUrl") if prev else None
        needs_host = prev_url is None
        rehost_fw = bool(repo) and needs_host and (rehost_all or did not in fw_hosted_this_run)

        download_url = prev_url
        checksum = prev.get("checksum") if prev else None
        images = list((prev.get("images") if prev else None) or [])
        tag = release_tag_from_url(prev_url, f"{did}-{ver}-{date}")
        uploaded_images = False
        if rehost_fw:
            print(f"  + hosting {meta['name']} {ver} ({date})")
            download_url = checksum = None
            images = []
            with tempfile.TemporaryDirectory() as tmp:
                fw = Path(tmp) / meta["fileName"]
                await msg.download_media(file=str(fw))
                checksum = sha256(fw)
                download_url = gh_upload(repo, tag, fw)
                fw_hosted_this_run.add(did)
                for i, img_msg in enumerate(await grouped_images(client, channel, msg, did, ver)):
                    if i >= MAX_IMAGES_PER_UPDATE:
                        break
                    ip = Path(tmp) / f"{did}_{ver}_{i}.jpg"
                    await img_msg.download_media(file=str(ip))
                    small = compress_image(ip)
                    url = gh_upload(repo, tag, small)
                    if url:
                        images.append(url)
        elif repo and not needs_host and not images:
            imgs = await grouped_images(client, channel, msg, did, ver)
            if imgs:
                print(f"  + backfilling {len(imgs)} image(s) for {meta['name']} {ver} ({date})")
                with tempfile.TemporaryDirectory() as tmp:
                    for i, img_msg in enumerate(imgs):
                        if i >= MAX_IMAGES_PER_UPDATE:
                            break
                        ip = Path(tmp) / f"{did}_{ver}_{i}.jpg"
                        await img_msg.download_media(file=str(ip))
                        small = compress_image(ip)
                        url = gh_upload(repo, tag, small)
                        if url:
                            images.append(url)
                uploaded_images = bool(images)
        elif needs_host:
            print(f"  . queued {meta['name']} {ver} (will host next run)")

        notes_ar = meta["notesAr"] or (prev.get("notesAr") if prev else None)
        notes_en = meta["notesEn"] or (prev.get("notesEn") if prev else None)
        notes_changed = bool(prev) and (
            notes_ar != prev.get("notesAr") or notes_en != prev.get("notesEn")
        )
        upsert(catalog, did, meta["name"], {
            "version": ver, "date": meta["date"], "sizeMB": meta["sizeMB"],
            "source": "telegram_ota", "fileName": meta["fileName"],
            "downloadUrl": download_url,
            "pageUrl": os.environ.get("TG_INVITE", "https://t.me/+QR6_cUVzhNIwNmNi"),
            "checksum": checksum, "notesAr": notes_ar, "notesEn": notes_en,
            "images": images,
        }, max_per_device)
        if prev is None or rehost_fw or uploaded_images or notes_changed:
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


async def grouped_images(client, channel, msg, device_id=None, version=None):
    """Photos in the same album (grouped_id) OR adjacent photo-only messages belonging strictly to this release."""
    out = []
    if msg.grouped_id:
        async for m in client.iter_messages(channel, limit=20, min_id=msg.id - 10, max_id=msg.id + 10):
            if m.grouped_id == msg.grouped_id and m.photo:
                out.append(m)
        if out:
            return out

    # Fallback: scan strictly backward and forward until hitting ANY other document/firmware post
    # or an unrelated device/album so we never leak photos from a previous release or another box.
    async def scan_side(msgs):
        collected = []
        for m in msgs:
            if m.document:
                break
            if not m.photo or m.grouped_id:
                continue
            if msg.date and m.date and abs((m.date - msg.date).total_seconds()) > 120:
                break
            cap = (m.message or "").strip()
            if cap:
                rule = match_device(cap)
                if rule and device_id and rule["id"] != device_id:
                    break
                vm = VERSION_RE.search(cap)
                if vm and version and f"v{vm.group(1)}".lower() != version.lower():
                    break
            collected.append(m)
        return collected

    before = [m async for m in client.iter_messages(channel, limit=4, max_id=msg.id) if m.id < msg.id]
    after = list(reversed([m async for m in client.iter_messages(channel, limit=4, min_id=msg.id) if m.id > msg.id]))
    return list(reversed(await scan_side(before))) + await scan_side(after)


if __name__ == "__main__":
    for v in ("TG_API_ID", "TG_API_HASH", "TG_STRING_SESSION", "TG_CHANNEL"):
        if not os.environ.get(v):
            print(f"Missing env: {v}", file=sys.stderr)
            sys.exit(2)
    import asyncio
    asyncio.run(main_async())
