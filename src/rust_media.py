"""Adapt legacy message images without following paths or URLs from a profile."""

import base64
import hashlib
import json
import sqlite3
from contextlib import closing


def _convert(event, archived):
    payload = event["payload"]
    unavailable = 0
    for message in (payload, payload.get("message")):
        if not isinstance(message, dict) or not isinstance(message.get("content"), list):
            continue
        for part in message["content"]:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "image_url":
                # Never resolve an external reference supplied by an imported history.
                text = "[External image not imported]"
                unavailable += int(message is payload)
            elif part.get("type") == "image_ref" and part["asset_id"] in archived:
                text = f"[Archived image {part['asset_id']}]"
            else:
                continue
            part.clear()
            part.update(type="text", text=text)
    return unavailable


def _save_images(path, assets):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS images(asset_id TEXT PRIMARY KEY, media_type TEXT, content BLOB)")
        for asset in assets:
            raw = base64.b64decode(asset["base64"], validate=True)
            mime = asset["media_type"]
            key = asset["asset_id"]
            if "sha256:" + hashlib.sha256(mime.encode() + b"\0" + raw).hexdigest() != key:
                raise ValueError("Invalid Python image digest")
            db.execute("INSERT OR IGNORE INTO images VALUES(?,?,?)", (key, mime, raw))
            if db.execute("SELECT media_type,content FROM images WHERE asset_id=?", (key,)).fetchone() != (mime, raw):
                raise ValueError("Invalid image archive")
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("Inconsistent image archive")


def prepare_session(path, data, *, reduce=False):
    archive = json.loads(path.read_bytes())
    removed = []
    if reduce:
        # A Rust replay includes the event, draft and receipt. Its exact serialized
        # size is only known to Core. Reduce the binary budget on explicit rejection.
        assets = sorted(archive["assets"], key=lambda a: len(a["base64"]), reverse=True)
        budget = sum(len(a["base64"]) for a in assets) // 2
        for asset in assets:
            if budget <= 0:
                break
            removed.append(asset)
            budget -= len(asset["base64"])
        if removed:
            _save_images(data / "python-images.sqlite3", removed)

    keys = {asset["asset_id"] for asset in removed}
    external = sum(_convert(event, keys) for event in archive["events"])
    if external or keys:
        for operation in archive["operations"]:
            for event in operation["intent"]["events"]:
                _convert(event, keys)
        archive["assets"] = [asset for asset in archive["assets"] if asset["asset_id"] not in keys]
        path.write_text(json.dumps(archive, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return len(archive["events"]), external, len(keys)
