#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Tiger Easy — Fast Telegram OTA sync (7 Android models only)
===========================================================

Runs in GitHub Actions on a 5-minute schedule with an active real-time watch
window so newly posted firmware files, delayed release notes, and screenshots
for the 7 supported Tiger Android models are mirrored within ~15-60 seconds,
while keeping strictly the newest 3 releases per model and pruning removed
firmware releases/assets from GitHub Releases automatically.
"""

import asyncio
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from telethon import TelegramClient, events
from telethon.errors import FloodWaitError, RpcCallFailError, ServerError
from telethon.sessions import StringSession

# Exactly the 7 supported Tiger Android receiver models — ignore everything else.
DEVICE_RULES = [
    {"id": "premium_x18800",     "name": "Tiger Premium X18800 AI-SR",             "tokens": ["x18800"]},
    {"id": "premium_x18000_pro", "name": "Tiger Premium X18000 PRO 8K",            "tokens": ["x18000 pro", "x18000_pro", "x18000pro"]},
    {"id": "premium_x18000",     "name": "Tiger Premium X18000 8K",                "tokens": ["x18000"]},
    {"id": "one_billion_v3",     "name": "One Billion V3 – Intelligence (AI-SR)", "tokens": ["one_billion_v3", "one billion v3", "one_billion v3", "one-billion-v3", "onebillionv3", "one_bilion_v3", "one bilion v3", "s905x5m", "ai-sr"]},
    {"id": "one_billion_l1",     "name": "One Billion L1",                        "tokens": ["one_billion_l1", "one billion l1", "one-billion-l1", "onebillionl1", "one_bilion_l1", "one bilion l1", "hi3798", "hisi"]},
    {"id": "one_billion_v2",     "name": "One Billion V2 – ALEXANDER",            "tokens": ["one_billion_v2", "one billion v2", "one-billion-v2", "onebillionv2", "one_bilion_v2", "one bilion v2", "alexander", "alexandre"]},
    {"id": "one_billion_v1_pro", "name": "One Billion V1 PRO",                    "tokens": ["one_billion_v1_pro", "one billion v1 pro", "one-billion-v1-pro", "onebillionv1pro", "one_bilion_v1_pro", "one bilion v1 pro", "v1_pro", "v1 pro"]},
]

VERSION_RE = re.compile(r"(?:^|[^A-Za-z0-9])[vV](\d+\.\d+(?:\.\d+)?)(?=$|[^0-9])")
DATE_ISO_RE = re.compile(r"Date\s*:?\s*(\d{4}-\d{2}-\d{2})", re.IGNORECASE)
DATE_NAME_RE = re.compile(r"(?:^|[^0-9])(\d{2})(\d{2})(\d{4})(?=$|[^0-9])")
ARABIC_RE = re.compile(r"[؀-ۿ]")
FW_EXT = (".bin", ".zip")

ANDROID_IDS = {r["id"] for r in DEVICE_RULES}
NON_ANDROID_RE = re.compile(r"\blinux\b", re.IGNORECASE)

IMG_MAX_WIDTH = 960
IMG_JPEG_QUALITY = 78
MAX_IMAGES_PER_UPDATE = 10

_DECOR_STRIP = " \t\r\n-—=_•·*|/\\🔸🔹✅☑️▶️⭐📌🆕🔥⚡📲📡🛠️🎁🚀✨⬇️⬆️➡️⬅️✔️❌⚠️📣🎉💎"
_CHIP_RE = re.compile(r"^[A-Za-z0-9_\-]+$")


def sh(args, check=True, **kw):
    return subprocess.run(args, check=check, capture_output=True, text=True, **kw)


def match_device(text):
    low = f" {text.lower()} "
    for rule in DEVICE_RULES:
        if any(tok in low for tok in rule["tokens"]):
            return rule
    return None


def split_notes(caption):
    ar, en = [], []
    for raw in (caption or "").splitlines():
        s = raw.strip(_DECOR_STRIP)
        s = re.sub(r"^[^\w\u0600-\u06FF+#]+|[^\w\u0600-\u06FF)+%!?؟:.\]]+$", "", s).strip(_DECOR_STRIP)
        if not s or "───" in s or "====" in s or "➖➖" in s or "▬▬" in s:
            continue
        low = s.lower()
        if (low.startswith("new software")
                or re.fullmatch(r"tiger[\s_-]*[a-z0-9 +._-]{0,40}", low)
                or "official website" in low or low.endswith("official:") or low.endswith("official")
                or VERSION_RE.fullmatch(s) or DATE_ISO_RE.search(s)
                or "http" in low or "t.me/" in low or "tiger-site" in low or "magic-sw" in low):
            continue
        if _CHIP_RE.fullmatch(s) and any(c.isdigit() for c in s):
            continue
        (ar if ARABIC_RE.search(s) else en).append(s)
    return ("\n".join(ar).strip() or None, "\n".join(en).strip() or None)


def merge_note_texts(*parts):
    lines = []
    seen = set()
    for p in parts:
        if not p:
            continue
        for line in p.splitlines():
            clean = line.strip()
            if clean and clean not in seen:
                seen.add(clean)
                lines.append(clean)
    return "\n".join(lines).strip() or None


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
    return f"https://github.com/{repo}/releases/download/{tag}/{upload_path.name}"


def prune_stale_github_releases(repo, catalog):
    """Delete firmware releases & tags no longer present in the 3-per-device catalog."""
    if not repo:
        return
    active_tags = set()
    for dev in catalog.get("devices", []):
        if dev.get("id") not in ANDROID_IDS:
            continue
        for u in dev.get("updates", []):
            for url in [u.get("downloadUrl"), *(u.get("images") or [])]:
                if url:
                    m = re.search(r"/releases/download/([^/]+)/", str(url))
                    if m:
                        active_tags.add(m.group(1))
    try:
        out = sh(["gh", "release", "list", "--repo", repo, "--limit", "200", "--json", "tagName"]).stdout
        releases = json.loads(out or "[]")
    except Exception as e:  # noqa: BLE001
        print(f"  ! could not list releases for pruning: {e}", file=sys.stderr)
        return

    device_prefixes = tuple(f"{did}-" for did in ANDROID_IDS)
    for rel in releases:
        tag = rel.get("tagName", "")
        if tag.startswith(device_prefixes) and tag not in active_tags:
            print(f"  - pruning obsolete release {tag} from {repo}")
            res = sh(["gh", "release", "delete", tag, "--repo", repo, "--cleanup-tag", "--yes"], check=False)
            if res.returncode != 0:
                print(f"    ! prune warning ({tag}): {res.stderr.strip()}", file=sys.stderr)


def compress_image(src: Path) -> Path:
    try:
        from PIL import Image
        out = src.with_suffix(".hd.jpg")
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
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_catalog(path):
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {"version": "1.3.0", "lastUpdated": "", "apps": [], "devices": []}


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


def _msg_dates(m, explicit_date=None):
    dates = set()
    if explicit_date:
        dates.add(explicit_date)
    if m.date:
        dates.add(m.date.strftime("%Y-%m-%d"))
        dates.add((m.date + timedelta(hours=3)).strftime("%Y-%m-%d"))
    return dates


def _adjacent_dates(rel_dates):
    expanded = set(rel_dates)
    for d in rel_dates:
        try:
            dt = datetime.strptime(d, "%Y-%m-%d")
            expanded.add((dt + timedelta(days=1)).strftime("%Y-%m-%d"))
        except ValueError:
            pass
    return expanded


async def collect_release_context(client, channel, msg, device_id=None, version=None, release_date=None):
    imgs = []
    seen_img_ids = set()
    seen_msg_ids = set()
    ar_parts = []
    en_parts = []
    rel_dates = _msg_dates(msg, release_date)
    allowed_dates = _adjacent_dates(rel_dates)
    anchor_id = msg.id

    def accept_msg(m):
        if m.id in seen_msg_ids:
            return
        seen_msg_ids.add(m.id)
        if m.photo and m.id not in seen_img_ids:
            seen_img_ids.add(m.id)
            imgs.append(m)
        if m.id != msg.id:
            cap = (m.message or "").strip()
            if cap:
                na, ne = split_notes(cap)
                if na:
                    ar_parts.append(na)
                if ne:
                    en_parts.append(ne)

    if msg.grouped_id:
        async for m in client.iter_messages(channel, min_id=msg.id - 12, max_id=msg.id + 12, limit=25):
            if m.grouped_id == msg.grouped_id:
                accept_msg(m)
                if m.id > anchor_id:
                    anchor_id = m.id

    # Inspect up to 5 messages immediately preceding the firmware file for notes/screenshots posted first.
    async for m in client.iter_messages(channel, max_id=msg.id, limit=6):
        if m.id >= msg.id:
            continue
        if firmware_name(m):
            break
        m_dates = _msg_dates(m)
        if allowed_dates and m_dates and not (m_dates & allowed_dates):
            break
        cap = (m.message or "").strip()
        if cap:
            iso = DATE_ISO_RE.search(cap)
            if iso and release_date:
                explicit_d = valid_iso_date(iso.group(1))
                if explicit_d and explicit_d != release_date:
                    break
            rule = match_device(cap)
            if rule and device_id and rule["id"] != device_id:
                target_rule = next((r for r in DEVICE_RULES if r["id"] == device_id), None)
                low_cap = f" {cap.lower()} "
                if not (target_rule and any(tok in low_cap for tok in target_rule["tokens"])):
                    break
            versions_in_cap = [f"v{vm.group(1)}".lower() for vm in VERSION_RE.finditer(cap)]
            looks_like_release_header = bool(rule) or "new software" in cap.lower() or bool(iso)
            if looks_like_release_header and versions_in_cap and version and version.lower() not in versions_in_cap:
                break
        accept_msg(m)

    async for m in client.iter_messages(channel, min_id=anchor_id, reverse=True, limit=60):
        if m.id <= anchor_id:
            continue
        if firmware_name(m):
            break
        m_dates = _msg_dates(m)
        if allowed_dates and m_dates and not (m_dates & allowed_dates):
            break
        cap = (m.message or "").strip()
        if cap:
            iso = DATE_ISO_RE.search(cap)
            if iso and release_date:
                explicit_d = valid_iso_date(iso.group(1))
                if explicit_d and explicit_d != release_date:
                    break
            rule = match_device(cap)
            if rule and device_id and rule["id"] != device_id:
                target_rule = next((r for r in DEVICE_RULES if r["id"] == device_id), None)
                low_cap = f" {cap.lower()} "
                if not (target_rule and any(tok in low_cap for tok in target_rule["tokens"])):
                    break
            versions_in_cap = [f"v{vm.group(1)}".lower() for vm in VERSION_RE.finditer(cap)]
            looks_like_release_header = bool(rule) or "new software" in cap.lower() or bool(iso)
            if looks_like_release_header and versions_in_cap and version and version.lower() not in versions_in_cap:
                break
        accept_msg(m)

    imgs.sort(key=lambda x: x.id)
    return imgs, merge_note_texts(*ar_parts), merge_note_texts(*en_parts)


async def resolve_channel(client, channel):
    channel = str(channel).strip()
    m = re.search(r"(?:t\.me/\+|t\.me/joinchat/|^\+)([\w-]+)", channel)
    if m:
        from telethon.tl.functions.messages import CheckChatInviteRequest
        from telethon.tl.types import ChatInviteAlready
        invite = await client(CheckChatInviteRequest(m.group(1)))
        if isinstance(invite, ChatInviteAlready):
            return invite.chat
        raise ValueError("Account is not a member of invite-link channel.")

    m = re.search(r"t\.me/([\w]+)", channel)
    if m:
        channel = m.group(1)

    target = int(channel) if channel.lstrip("-").isdigit() else channel
    try:
        return await client.get_entity(target)
    except Exception:
        # Warm entity cache only when direct resolution failed.
        await client.get_dialogs()
        return await client.get_entity(target)


def commit_and_push_catalog(catalog_path):
    if not os.environ.get("AUTO_COMMIT_PUSH"):
        return
    try:
        sh(["git", "config", "user.name", "tiger-ota-bot"])
        sh(["git", "config", "user.email", "actions@users.noreply.github.com"])
        sh(["git", "add", str(catalog_path)])
        commit = sh(["git", "commit", "-m", "Update catalog from Telegram"], check=False)
        if commit.returncode == 0:
            sh(["git", "pull", "--rebase", "origin", "main"], check=False)
            sh(["git", "push", "origin", "main"])
            print("Committed and pushed catalog.json immediately.")
    except Exception as e:  # noqa: BLE001
        print(f"  ! git push deferred to workflow step: {e}", file=sys.stderr)


async def sync_once(client, channel, repo, catalog_path, max_per_device, scan_limit):
    catalog = load_catalog(catalog_path)
    # Enforce strictly the 7 supported Android models in catalog["devices"].
    before_count = len(catalog.get("devices", []))
    catalog["devices"] = [d for d in catalog.get("devices", []) if d.get("id") in ANDROID_IDS]
    changed = len(catalog["devices"]) != before_count

    seen_versions = {}
    async for msg in client.iter_messages(channel, limit=scan_limit):
        meta = parse(msg)
        if not meta:
            continue
        did, ver, date = meta["device_id"], meta["version"], meta["date"]
        dev_seen = seen_versions.setdefault(did, set())
        key = (ver, date)
        if key in dev_seen or len(dev_seen) >= max_per_device:
            continue
        dev_seen.add(key)

        prev = existing_entry(catalog, did, ver, date, meta["fileName"])
        prev_url = prev.get("downloadUrl") if prev else None
        needs_host = prev_url is None
        rehost_fw = bool(repo) and needs_host

        download_url = prev_url
        checksum = prev.get("checksum") if prev else None
        images = list((prev.get("images") if prev else None) or [])
        tag = release_tag_from_url(prev_url, f"{did}-{ver}-{date}")
        uploaded_images = False
        imgs, extra_ar, extra_en = await collect_release_context(client, channel, msg, did, ver, date)
        merged_ar = merge_note_texts(meta["notesAr"], extra_ar)
        merged_en = merge_note_texts(meta["notesEn"], extra_en)
        target_imgs = imgs[:MAX_IMAGES_PER_UPDATE]
        images_need_refresh = (
            bool(target_imgs)
            and (
                len(images) != len(target_imgs)
                or any(not str(u).endswith(".hd.jpg") for u in images)
            )
        )

        if rehost_fw:
            print(f"  + hosting {meta['name']} {ver} ({date}) [imgs={len(target_imgs)}, ar={bool(merged_ar)}, en={bool(merged_en)}]")
            download_url = checksum = None
            images = []
            with tempfile.TemporaryDirectory() as tmp:
                fw = Path(tmp) / meta["fileName"]
                if msg.document:
                    await client.download_file(msg.document, file=str(fw), part_size_kb=512)
                else:
                    await msg.download_media(file=str(fw))
                checksum = sha256(fw)
                download_url = gh_upload(repo, tag, fw)
                for i, img_msg in enumerate(target_imgs):
                    ip = Path(tmp) / f"{did}_{ver}_{i}.jpg"
                    await img_msg.download_media(file=str(ip))
                    small = compress_image(ip)
                    url = gh_upload(repo, tag, small)
                    if url:
                        images.append(url)
        elif repo and not needs_host and images_need_refresh:
            print(f"  + syncing {len(target_imgs)} HD images for {meta['name']} {ver} ({date}) [was {len(images)}]")
            refreshed_images = []
            with tempfile.TemporaryDirectory() as tmp:
                for i, img_msg in enumerate(target_imgs):
                    ip = Path(tmp) / f"{did}_{ver}_{i}.jpg"
                    await img_msg.download_media(file=str(ip))
                    small = compress_image(ip)
                    url = gh_upload(repo, tag, small)
                    if url:
                        refreshed_images.append(url)
            if refreshed_images:
                images = refreshed_images
                uploaded_images = True
        elif repo and not needs_host and not target_imgs and images:
            images = []
            uploaded_images = True

        notes_ar = merge_note_texts(prev.get("notesAr") if prev else None, merged_ar)
        notes_en = merge_note_texts(prev.get("notesEn") if prev else None, merged_en)
        notes_changed = bool(prev) and (
            notes_ar != prev.get("notesAr") or notes_en != prev.get("notesEn")
        )
        if prev and (uploaded_images or notes_changed):
            print(f"  ~ updated {meta['name']} {ver} ({date}): imgs={len(images)}, ar={bool(notes_ar)}, en={bool(notes_en)}")

        before_len = len(next((d.get("updates", []) for d in catalog["devices"] if d["id"] == did), []))
        upsert(catalog, did, meta["name"], {
            "version": ver, "date": meta["date"], "sizeMB": meta["sizeMB"],
            "source": "telegram_ota", "fileName": meta["fileName"],
            "downloadUrl": download_url,
            "pageUrl": os.environ.get("TG_INVITE", "https://t.me/+QR6_cUVzhNIwNmNi"),
            "checksum": checksum, "notesAr": notes_ar, "notesEn": notes_en,
            "images": images,
        }, max_per_device)
        after_len = len(next((d.get("updates", []) for d in catalog["devices"] if d["id"] == did), []))
        if prev is None or rehost_fw or uploaded_images or notes_changed or after_len != before_len:
            changed = True

    if changed:
        catalog["lastUpdated"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        catalog_path.write_text(json.dumps(catalog, ensure_ascii=False, indent=2), encoding="utf-8")
        prune_stale_github_releases(repo, catalog)
        commit_and_push_catalog(catalog_path)
        print(f"Updated {catalog_path}")
    else:
        prune_stale_github_releases(repo, catalog)
        print("No new firmware.")
    return changed


async def main_async():
    api_id = int(os.environ["TG_API_ID"])
    api_hash = os.environ["TG_API_HASH"]
    session = os.environ["TG_STRING_SESSION"]
    channel_spec = os.environ["TG_CHANNEL"]
    repo = os.environ.get("GH_REPO", "")
    catalog_path = Path(os.environ.get("CATALOG_PATH", "catalog.json"))
    max_per_device = int(os.environ.get("MAX_PER_DEVICE", "3"))
    scan_limit = int(os.environ.get("SCAN_LIMIT", "250"))
    watch_seconds = int(os.environ.get("WATCH_SECONDS", "240"))

    client = TelegramClient(StringSession(session), api_id, api_hash)

    for attempt in range(3):
        try:
            await client.start()
            channel = await resolve_channel(client, channel_spec)
            break
        except (ServerError, RpcCallFailError, FloodWaitError, TimeoutError, OSError) as e:
            print(f"Transient Telegram error ({attempt + 1}/3): {e}", file=sys.stderr)
            if attempt == 2:
                # Never trigger noisy CI failure emails on transient Telegram server hiccups.
                await client.disconnect()
                return False
            await asyncio.sleep(5)
        except Exception as e:  # noqa: BLE001
            print(f"Could not resolve channel {channel_spec!r}: {e}", file=sys.stderr)
            await client.disconnect()
            return False

    print(f"Connected. Scanning {scan_limit} messages (7 Android models only, watch={watch_seconds}s)")
    any_changed = False
    try:
        if await sync_once(client, channel, repo, catalog_path, max_per_device, scan_limit):
            any_changed = True

        if watch_seconds > 0:
            trigger = asyncio.Event()

            @client.on(events.NewMessage(chats=channel))
            async def _on_new(event):
                msg = event.message
                txt = (msg.message or "") + " " + (firmware_name(msg) or "")
                # Ignore clearly unrelated Linux/other-brand chatter unless it's a photo/note follow-up.
                if NON_ANDROID_RE.search(txt):
                    return
                if firmware_name(msg) and not parse(msg):
                    return
                trigger.set()

            deadline = time.monotonic() + watch_seconds
            while time.monotonic() < deadline:
                remaining = max(1.0, deadline - time.monotonic())
                try:
                    await asyncio.wait_for(trigger.wait(), timeout=min(remaining, 30.0))
                    trigger.clear()
                    # Brief settle window so album screenshots/captions arriving together sync in one batch.
                    await asyncio.sleep(6.0)
                    if await sync_once(client, channel, repo, catalog_path, max_per_device, 80):
                        any_changed = True
                except asyncio.TimeoutError:
                    continue
    except (ServerError, RpcCallFailError, FloodWaitError, TimeoutError, OSError) as e:
        print(f"Transient Telegram interruption during watch: {e}", file=sys.stderr)
    finally:
        await client.disconnect()

    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write(f"changed={'true' if any_changed else 'false'}\n")
    return any_changed


if __name__ == "__main__":
    for v in ("TG_API_ID", "TG_API_HASH", "TG_STRING_SESSION", "TG_CHANNEL"):
        if not os.environ.get(v):
            print(f"Skipping OTA sync: missing env {v} (not configured on this repository).")
            sys.exit(0)
    asyncio.run(main_async())
