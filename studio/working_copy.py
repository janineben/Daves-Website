"""A portable copy of the portfolio being edited, including its web-size photos."""

from hashlib import sha256
from io import BytesIO
import json
import re
from uuid import uuid4
from zipfile import BadZipFile, ZIP_STORED, ZipFile

from .store import MAX_UPLOAD, StudioError, _jpeg, clean_snapshot, public_asset_ids


MAX_COPY = 64 * 1024 * 1024
MAX_MANIFEST = 2 * 1024 * 1024
MANIFEST = "portfolio.json"


def export_copy(store, revision):
    output = BytesIO()
    with store._transaction() as db, ZipFile(output, "w") as archive:
        draft = json.loads(store._workspace(db, revision)["draft"])
        photos = {}
        for asset in public_asset_ids(draft):
            data = store.asset_path(asset).read_bytes()
            if output.tell() + len(data) > MAX_COPY:
                raise StudioError("This portfolio exceeds the 64 MB saved-copy limit. You can still publish it.", 413)
            photos[asset] = sha256(data).hexdigest()
            archive.writestr(f"photos/{asset}.jpg", data)
        manifest = json.dumps({"format": "dave-studio-1", "photos": photos, "draft": draft}).encode()
        if len(manifest) > MAX_MANIFEST:
            raise StudioError("This portfolio has too much text for a saved copy. You can still publish it.", 413)
        archive.writestr(MANIFEST, manifest)
    if output.tell() > MAX_COPY:
        raise StudioError("This portfolio exceeds the 64 MB saved-copy limit. You can still publish it.", 413)
    return output.getvalue()


def _read_manifest(archive):
    entries = archive.infolist()
    names = set(archive.namelist())
    if (len(entries) != len(names) or MANIFEST not in names or
            any(item.compress_type != ZIP_STORED or item.flag_bits & 1 or
                item.file_size != item.compress_size or item.file_size > MAX_UPLOAD for item in entries) or
            sum(item.file_size for item in entries) > MAX_COPY or
            archive.getinfo(MANIFEST).file_size > MAX_MANIFEST):
        raise ValueError
    manifest = json.loads(archive.read(MANIFEST))
    if not isinstance(manifest, dict) or manifest.get("format") != "dave-studio-1":
        raise ValueError
    photos = manifest.get("photos")
    if not isinstance(photos, dict) or any(
        not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", key) or not isinstance(value, str) or
        not re.fullmatch(r"[0-9a-f]{64}", value) for key, value in photos.items()
    ):
        raise ValueError
    if names != {MANIFEST, *(f"photos/{key}.jpg" for key in photos)}:
        raise ValueError
    draft = clean_snapshot(manifest.get("draft"), set(photos))
    if set(public_asset_ids(draft)) != set(photos):
        raise ValueError
    return draft, photos


def _remap_photos(draft, replacements):
    draft["home"] = replacements.get(draft["home"], draft["home"])
    for gallery in (draft["works"], *draft["galleries"].values()):
        for work in gallery:
            work["id"] = replacements.get(work["id"], work["id"])
    for blocks in draft["extras"].values():
        for block in blocks:
            if block["type"] == "image":
                block["id"] = replacements.get(block["id"], block["id"])


def open_copy(store, revision, data):
    written = []
    try:
        with ZipFile(BytesIO(data)) as archive, store._transaction(write=True) as db:
            row = store._workspace(db, revision)
            draft, photos = _read_manifest(archive)
            replacements = {}
            for asset, digest in photos.items():
                source = archive.read(f"photos/{asset}.jpg")
                if sha256(source).hexdigest() != digest:
                    raise ValueError
                if db.execute("SELECT 1 FROM assets WHERE id=?", (asset,)).fetchone():
                    if sha256(store.asset_path(asset).read_bytes()).hexdigest() == digest:
                        continue
                new_id = uuid4().hex
                rendered = _jpeg(source)
                written.append(store.images / (new_id + ".jpg"))
                store._insert_asset(db, new_id, source, rendered)
                replacements[asset] = new_id
            _remap_photos(draft, replacements)
            result = store._save(db, draft, row["draft"])
        written.clear()
        return result
    except (BadZipFile, ValueError, KeyError, UnicodeError, RecursionError):
        raise StudioError("Choose a complete saved copy downloaded from this Studio.") from None
    finally:
        for path in written:
            path.unlink(missing_ok=True)
