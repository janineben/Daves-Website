"""Private drafts, artwork images, and immutable published portfolio versions."""

from contextlib import contextmanager
from copy import copy
from datetime import datetime, timezone
from hashlib import sha1, sha256
from html.parser import HTMLParser
from io import BytesIO
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from tempfile import NamedTemporaryFile
from urllib.parse import unquote, urlsplit
from uuid import uuid4
import warnings
from xml.etree.ElementTree import Element, SubElement

from PIL import Image, ImageCms, ImageOps, UnidentifiedImageError


MAX_UPLOAD = 32 * 1024 * 1024
MAX_PIXELS = 40_000_000
MAX_WORKS = 2000
FIELD_LIMITS = {"title": 250, "year": 60, "caption": 3000, "alt": 1000}
OTHER_GALLERIES = ("drawings", "sculptures", "multimedia", "projects")
GALLERIES = ("paintings", *OTHER_GALLERIES)
SECTIONS = ("index", "bio", *GALLERIES, "cv", "contact")
MAX_BLOCKS = 300


class StudioError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


class _PortfolioParser(HTMLParser):
    """Collect just the page's main element. The site header includes SVG and links."""

    def __init__(self):
        super().__init__()
        self.root = Element("main")
        self.stack = []

    def handle_starttag(self, tag, attrs):
        if tag == "main":
            self.stack = [self.root]
        elif self.stack:
            element = SubElement(self.stack[-1], tag, dict(attrs))
            if tag not in ("area", "base", "br", "col", "embed", "hr", "img", "input",
                           "link", "meta", "param", "source", "track", "wbr"):
                self.stack.append(element)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        if self.stack:
            element = self.stack[-1]
            if len(element):
                element[-1].tail = (element[-1].tail or "") + data
            else:
                element.text = (element.text or "") + data


def _content(element):
    return "".join(element.itertext()).strip() if element is not None else ""


def _by_class(element, cls):
    return [child for child in element.iter() if cls in child.get("class", "").split()]


def _class_text(element, cls):
    return _content(next(iter(_by_class(element, cls)), None))


def safe_contact_url(value):
    """Accept inline public contact links and a blank link while Dave drafts a row."""
    if not isinstance(value, str):
        return False
    if not value:
        return True
    if "\\" in value or any(char.isspace() for char in value):
        return False
    if any(ord(char) < 32 or ord(char) == 127 for char in unquote(value)):
        return False
    try:
        parsed = urlsplit(value)
        if parsed.scheme == "mailto":
            return not parsed.netloc and bool(re.fullmatch(r"[^@\s]+@[^@\s]+", parsed.path))
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None:
            return False
        return parsed.port is None or 0 < parsed.port <= 65535
    except ValueError:
        return False


def public_asset_ids(snapshot):
    """Identify the photos referenced by the complete current publication."""
    assets = [snapshot["home"]]
    for gallery in (snapshot["works"], *snapshot.get("galleries", {}).values()):
        assets.extend(work["id"] for work in gallery)
    for blocks in snapshot.get("extras", {}).values():
        assets.extend(block["id"] for block in blocks if block["type"] == "image")
    return list(dict.fromkeys(asset for asset in assets if not asset.startswith("placeholder-")))


def _text(value, label, limit):
    if not isinstance(value, str) or len(value) > limit or "\x00" in value:
        raise StudioError(f"Use up to {limit} characters for the {label}.")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise StudioError(f"The {label} contains an unsupported character.") from exc
    return value.strip()


def _records(value, label, limit):
    if not isinstance(value, list) or len(value) > limit or any(not isinstance(item, dict) for item in value):
        raise StudioError(f"Provide up to {limit} {label}.")
    return value


def _valid_gallery(entries, section, asset_ids):
    works = []
    used = set()
    for entry in _records(entries, "gallery entries", MAX_WORKS):
        key = entry.get("id")
        if not isinstance(key, str) or key in used:
            raise StudioError("Each gallery entry needs a distinct photo.")
        if key not in asset_ids and not re.fullmatch(rf"placeholder-{section}-[1-9][0-9]{{0,3}}", key):
            raise StudioError("Choose a photo in the Studio library.")
        used.add(key)
        work = {field: _text(entry.get(field, ""), field, limit) for field, limit in FIELD_LIMITS.items()}
        work["title"] = work["title"] or "Untitled"
        works.append({"id": key, **work})
    return works


def _valid_blocks(entries, asset_ids):
    blocks = []
    for entry in _records(entries, "page blocks", MAX_BLOCKS):
        kind = entry.get("type")
        position = entry.get("position")
        if position not in ("before", "after"):
            raise StudioError("Choose a position before or after the main page content.")
        block = {"type": kind, "position": position}
        if kind in ("heading", "text"):
            limit = 250 if kind == "heading" else 20000
            block["text"] = _text(entry.get("text", ""), "page text", limit)
        elif kind == "link":
            block["text"] = _text(entry.get("text", ""), "link label", 250)
            block["url"] = _contact_link(entry.get("url", ""))
        elif kind == "image":
            asset = entry.get("id")
            if not isinstance(asset, str) or asset not in asset_ids:
                raise StudioError("Choose an available page image.")
            block.update(id=asset, alt=_text(entry.get("alt", ""), "image description", 1000),
                         caption=_text(entry.get("caption", ""), "caption", 3000))
        else:
            raise StudioError("Choose a heading, text, link, or image block.")
        blocks.append(block)
    return blocks


def _valid_cv(groups):
    cv = []
    for group in _records(groups, "CV sections", 100):
        entries = [
            {"year": _text(row.get("year", ""), "year", 60),
             "description": _text(row.get("description", ""), "description", 3000)}
            for row in _records(group.get("entries"), "CV entries", MAX_WORKS)
        ]
        cv.append({"title": _text(group.get("title", ""), "CV section title", 250), "entries": entries})
    return cv


def _contact_link(value):
    url = _text(value, "URL", 2048)
    if not safe_contact_url(url):
        raise StudioError("Use a full http, https, or mailto link.")
    return url


def _valid_contacts(entries):
    return [{"label": _text(entry.get("label", ""), "contact label", 250),
             "url": _contact_link(entry.get("url", ""))}
            for entry in _records(entries, "contact links", 100)]


def clean_snapshot(data, ids, previous=None):
    """Validate a published snapshot or merge a partial editor update."""
    if not isinstance(data, dict):
        raise StudioError("Choose the portfolio content to save.")
    data = {**(previous or {}), **data}
    required = {"home", "homeAlt", "homeCaption", "works", "bio", "cv", "contact", "galleries", "extras"}
    if not required.issubset(data):
        raise StudioError("The portfolio version is missing page information.")
    home = data["home"]
    if not isinstance(home, str) or home not in ids:
        raise StudioError("Choose an available homepage photo.")
    for group, sections in (("galleries", OTHER_GALLERIES), ("extras", SECTIONS)):
        if not isinstance(data[group], dict) or any(key not in sections for key in data[group]):
            raise StudioError(f"Choose valid portfolio sections for {group}.")
        data[group] = {**(previous[group] if previous else {}), **data[group]}
        if set(data[group]) != set(sections):
            raise StudioError(f"The portfolio version is missing sections in {group}.")
    return {
        "works": _valid_gallery(data["works"], "paintings", ids), "home": home,
        "galleries": {s: _valid_gallery(data["galleries"][s], s, ids) for s in OTHER_GALLERIES},
        "bio": _text(data["bio"], "bio", 100000), "cv": _valid_cv(data["cv"]),
        "contact": _valid_contacts(data["contact"]),
        "homeAlt": _text(data["homeAlt"], "homepage description", 1000),
        "homeCaption": _text(data["homeCaption"], "homepage caption", 3000),
        "extras": {s: _valid_blocks(data["extras"][s], ids) for s in SECTIONS},
    }


def _jpeg(source):
    if not isinstance(source, bytes) or not 0 < len(source) <= MAX_UPLOAD:
        raise StudioError("Choose a photo no larger than 32 MB.", 413)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(source), formats=("JPEG", "PNG", "WEBP")) as original:
                if original.width * original.height > MAX_PIXELS:
                    raise StudioError("Choose a photo under 40 megapixels.", 413)
                # Phone JPEGs may include an auxiliary HDR gain map in a second MPO frame.
                if original.format != "MPO" and getattr(original, "is_animated", False):
                    raise StudioError("Choose a still photo for the gallery.")
                picture = ImageOps.exif_transpose(original)
                picture.thumbnail((2000, 2000), Image.Resampling.LANCZOS)
                if picture.has_transparency_data:
                    rgba = picture.convert("RGBA")
                    background = Image.new("RGB", picture.size, "white")
                    background.paste(rgba, mask=rgba.getchannel("A"))
                    picture = background
                profile = original.info.get("icc_profile")
                if profile:
                    try:
                        picture = ImageCms.profileToProfile(
                            picture, BytesIO(profile), ImageCms.createProfile("sRGB"), outputMode="RGB"
                        )
                    except (ImageCms.PyCMSError, ValueError, OSError):
                        pass
                # Supply pixels alone to the encoder, excluding EXIF, ICC, XMP and comments.
                clean = Image.new("RGB", picture.size)
                clean.paste(picture.convert("RGB"))
                output = BytesIO()
                clean.save(output, format="JPEG", quality=88, optimize=True)
                return output.getvalue()
    except (Image.DecompressionBombWarning, Image.DecompressionBombError) as exc:
        raise StudioError("Choose a photo under 40 megapixels.", 413) from exc
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as exc:
        raise StudioError("This photo could not be read. Choose a JPEG, PNG, or WebP file.") from exc


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _pack(snapshot):
    return json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _git_blob_sha(content):
    return sha1(f"blob {len(content)}\0".encode("ascii") + content, usedforsecurity=False).hexdigest()


def _verify_published_jpeg(data, expected_sha):
    error = StudioError("A published JPEG could not be verified. Try loading the history again.", 502)
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_UPLOAD or _git_blob_sha(data) != expected_sha:
        raise error
    try:
        with Image.open(BytesIO(data), formats=("JPEG",)) as photo:
            if (photo.format != "JPEG" or max(photo.size) > 2000 or
                    any(marker != "APP0" for marker, _ in photo.applist)):
                raise error
            photo.load()
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError) as exc:
        raise error from exc


def _publication_records(records):
    versions, media = [], {}
    previous_id = 0
    for record in records:
        if not isinstance(record, dict):
            raise StudioError("The published version record is incomplete.", 502)
        version, assets = record.get("id"), record.get("assets")
        if type(version) is not int or not previous_id < version <= 9999999999 or not isinstance(assets, dict):
            raise StudioError("The published version history is out of order or incomplete.", 502)
        previous_id = version
        for asset, sha in assets.items():
            if not isinstance(asset, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", asset):
                raise StudioError("The published version has an invalid photo identifier.", 502)
            if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
                raise StudioError("The published version has an invalid photo reference.", 502)
            if media.setdefault(asset, sha) != sha:
                raise StudioError("A published photo identifier refers to two different files.", 409)
        snapshot = clean_snapshot(record.get("snapshot"), assets)
        if set(public_asset_ids(snapshot)) != set(assets):
            raise StudioError("The published version includes photos outside its pages.", 502)
        created = _text(record.get("created"), "publication date", 64)
        try:
            if datetime.fromisoformat(created.replace("Z", "+00:00")).tzinfo is None:
                raise ValueError
        except ValueError:
            raise StudioError("The published version has an invalid date.", 502) from None
        label = _text(record.get("label"), "publication description", 2000)
        versions.append((version, created, label, snapshot))
    return versions, media


def _gallery_changes(previous, current):
    old = {work["id"]: work for work in previous}
    new = {work["id"]: work for work in current}
    changes = []
    for amount, action in ((len(new.keys() - old.keys()), "added"), (len(old.keys() - new.keys()), "removed")):
        if amount:
            changes.append(f"{amount} {'artwork' if amount == 1 else 'artworks'} {action}")
    if [key for key in old if key in new] != [key for key in new if key in old]:
        changes.append("gallery reordered")
    if any(old[key] != new[key] for key in old.keys() & new.keys()):
        changes.append("artwork details edited")
    return changes


def _change_label(previous, current):
    changes = _gallery_changes(previous["works"], current["works"])
    if previous["home"] != current["home"]:
        changes.append("homepage photo changed")
    if any(previous[field] != current[field] for field in ("homeAlt", "homeCaption")):
        changes.append("homepage photo details edited")
    for section in OTHER_GALLERIES:
        detail = _gallery_changes(previous["galleries"][section], current["galleries"][section])
        if detail:
            changes.append(f"{section.title()} ({', '.join(detail)})")
    for section, label in (("bio", "Bio"), ("cv", "CV"), ("contact", "Contact")):
        if previous[section] != current[section]:
            changes.append(f"{label} edited")
    for section in SECTIONS:
        if previous["extras"][section] != current["extras"][section]:
            label = {"index": "Homepage", "cv": "CV"}.get(section, section.title())
            changes.append(f"{label} page blocks edited")
    summary = ", ".join(changes)
    return summary[:1].upper() + summary[1:]


class Store:
    def __init__(self, data_dir: Path, site_dir: Path):
        self.edit_id = None
        self.edit_owner = None
        self.data_dir = Path(data_dir).resolve()
        self.site_dir = Path(site_dir).resolve()
        self.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.images = self.data_dir / "rendered"
        self.images.mkdir(mode=0o700, exist_ok=True)
        self.database = self.data_dir / "studio.sqlite3"
        with self._transaction(write=True) as db:
            db.execute("CREATE TABLE IF NOT EXISTS assets (id TEXT PRIMARY KEY, original BLOB NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS published_blobs (sha TEXT PRIMARY KEY, jpeg BLOB NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS published_media (asset TEXT PRIMARY KEY, sha TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS imported_publications (version INTEGER PRIMARY KEY)")
            db.execute("""CREATE TABLE IF NOT EXISTS versions (
                id INTEGER PRIMARY KEY, created TEXT NOT NULL, label TEXT NOT NULL, snapshot TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS version_previews (
                version INTEGER PRIMARY KEY, artwork_count INTEGER NOT NULL, covers TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS workspace (
                id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL,
                draft TEXT NOT NULL, original_home TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS edits (
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, expires REAL NOT NULL,
                base_version INTEGER NOT NULL, revision INTEGER NOT NULL, draft TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS temporary_photos (
                asset TEXT PRIMARY KEY, edit TEXT NOT NULL)""")
            if not db.execute("SELECT 1 FROM workspace").fetchone():
                self._seed(db)
                db.execute("PRAGMA user_version=1")
            elif db.execute("PRAGMA user_version").fetchone()[0] < 1:
                self._upgrade(db)
                db.execute("PRAGMA user_version=1")
            for row in db.execute("""SELECT id, snapshot FROM versions
                                     WHERE id NOT IN (SELECT version FROM version_previews)"""):
                self._preview_record(db, row["id"], json.loads(row["snapshot"]))

    @contextmanager
    def _transaction(self, write=False):
        db = sqlite3.connect(self.database, timeout=15, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except sqlite3.OperationalError as exc:
            db.rollback()
            if getattr(exc, "sqlite_errorcode", None) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise StudioError("The Studio is finishing another change. Please try again.", 503) from exc
            raise
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def _write_rendered(self, asset_id, rendered):
        staged_path = None
        try:
            with NamedTemporaryFile(dir=self.images, delete=False) as staged:
                staged_path = Path(staged.name)
                staged.write(rendered)
                staged.flush()
                os.fsync(staged.fileno())
            os.replace(staged_path, self.images / (asset_id + ".jpg"))
        finally:
            if staged_path is not None:
                staged_path.unlink(missing_ok=True)

    def _insert_asset(self, db, asset_id, original, rendered):
        # Publish the complete derivative before making its id visible in SQLite.
        self._write_rendered(asset_id, rendered)
        db.execute("INSERT INTO assets(id,original) VALUES (?,?)", (asset_id, original))
        if self.edit_id:
            db.execute("INSERT INTO temporary_photos VALUES (?,?)", (asset_id, self.edit_id))

    def _import_asset(self, db, local_src, occurrence=0):
        path = (self.site_dir / unquote(local_src).lstrip("/")).resolve()
        if not path.is_relative_to(self.site_dir):
            raise StudioError("The portfolio contains an invalid image path.")
        identity = path.relative_to(self.site_dir).as_posix()
        if occurrence:
            identity += f"\x00{occurrence}"
        asset_id = sha256(identity.encode()).hexdigest()[:32]
        if not db.execute("SELECT 1 FROM assets WHERE id=?", (asset_id,)).fetchone():
            original = path.read_bytes()
            self._insert_asset(db, asset_id, original, _jpeg(original))
        return asset_id

    def _page(self, db, section):
        parser = _PortfolioParser()
        path = self.site_dir / (section + ".html")
        if path.is_file():
            parser.feed(path.read_text(encoding="utf-8"))
            parser.close()
        blocks = []
        for container in list(parser.root.iter()):
            for element in list(container):
                kind = element.get("data-studio-block")
                if kind not in ("text", "heading", "link", "image"):
                    continue
                block = {"type": kind, "position": element.get("data-position", "after")}
                if kind == "image":
                    photo = element.find(".//img")
                    if photo is None:
                        continue
                    block.update(id=self._import_asset(db, photo.get("src")), alt=photo.get("alt", ""),
                                 caption=_content(element.find(".//figcaption")))
                else:
                    block["text"] = _content(element)
                    if kind == "link":
                        link = element.find(".//a")
                        url = link.get("href", "") if link is not None else ""
                        block["url"] = url if safe_contact_url(url) else ""
                blocks.append(block)
                container.remove(element)
        return parser.root, blocks

    def _read_gallery(self, db, root, section):
        works = []
        occurrences = {}
        for entry in _by_class(root, "gallery-item"):
            photo = entry.find(".//img")
            if photo is None or not photo.get("src"):
                continue
            src = photo.get("src")
            occurrence = occurrences.get(src, 0)
            if src.lstrip("./") == "placeholder.svg":
                asset_id = f"placeholder-{section}-{len(works) + 1}"
            else:
                asset_id = self._import_asset(db, src, occurrence)
            occurrences[src] = occurrence + 1
            works.append({
                "id": asset_id, "title": _class_text(entry, "title") or photo.get("alt") or "Untitled",
                "year": _class_text(entry, "year"), "caption": _class_text(entry, "artwork-caption"),
                "alt": photo.get("alt", ""),
            })
        return works

    def _baseline(self, db):
        pages = {}
        extras = {}
        for section in SECTIONS:
            pages[section], extras[section] = self._page(db, section)
        home_image = pages["index"].find(".//img")
        if home_image is None:
            raise StudioError("The homepage needs an image before the Studio can be initialized.")
        cv = []
        for group in _by_class(pages["cv"], "cv-section"):
            entries = [{"year": _class_text(entry, "cv-year"), "description": _class_text(entry, "cv-desc")}
                       for entry in _by_class(group, "cv-entry")]
            cv.append({"title": _class_text(group, "cv-section-title"), "entries": entries})
        contact = []
        groups = _by_class(pages["contact"], "contact-content")
        for group in groups or [pages["contact"]]:
            for link in group:
                if link.tag in ("a", "span"):
                    url = link.get("href", "")
                    contact.append({"label": _content(link), "url": url if safe_contact_url(url) else ""})
        return {
            "works": self._read_gallery(db, pages["paintings"], "paintings"),
            "galleries": {section: self._read_gallery(db, pages[section], section) for section in OTHER_GALLERIES},
            "home": self._import_asset(db, home_image.get("src")), "homeAlt": home_image.get("alt", ""),
            "homeCaption": _class_text(pages["index"], "home-caption"),
            "bio": "\n\n".join(_content(p) for p in pages["bio"].iter("p")), "cv": cv,
            "contact": contact, "extras": extras,
        }

    def _seed(self, db):
        baseline = self._baseline(db)
        snapshot = _pack(baseline)
        db.execute("INSERT INTO workspace VALUES (1,1,?,?)", (snapshot, baseline["home"]))
        db.execute("INSERT INTO versions VALUES (1,?,?,?)", (_now(), "Original portfolio", snapshot))

    def _preview_record(self, db, version, draft):
        count = 0
        covers = []
        for works in (draft["works"], *(draft["galleries"][section] for section in OTHER_GALLERIES)):
            for work in works:
                asset = work["id"]
                if not asset.startswith("placeholder-"):
                    count += 1
                    if len(covers) < 2 and asset not in covers:
                        covers.append(asset)
        db.execute("INSERT OR REPLACE INTO version_previews VALUES (?,?,?)", (version, count, _pack(covers)))

    def _upgrade(self, db):
        baseline = self._baseline(db)

        def expand(packed):
            old = json.loads(packed)
            expanded = {**baseline, **old}
            if "homeAlt" not in old and old["home"] != baseline["home"]:
                expanded["homeAlt"] = next((w["alt"] or w["title"] for w in old["works"]
                                            if w["id"] == old["home"]), "Dave Jaros")
            return _pack(expanded)

        for row in db.execute("SELECT id,snapshot FROM versions ORDER BY id"):
            db.execute("UPDATE versions SET snapshot=? WHERE id=?", (expand(row["snapshot"]), row["id"]))
        draft = db.execute("SELECT draft FROM workspace").fetchone()[0]
        db.execute("UPDATE workspace SET draft=? WHERE id=1", (expand(draft),))
        db.execute("DELETE FROM version_previews")

    def edit_context(self, owner, edit_id):
        scoped = copy(self)
        scoped.edit_id, scoped.edit_owner = edit_id, owner
        with scoped._transaction() as db:
            scoped._current_workspace(db)
        return scoped

    def start_edit(self, owner, expires):
        edit_id = uuid4().hex
        with self._transaction(write=True) as db:
            self._forget_edits(db)
            db.execute("""INSERT INTO edits SELECT ?, ?, ?, id, 1, snapshot
                        FROM versions ORDER BY id DESC LIMIT 1""", (edit_id, owner, expires))
        return self.edit_context(owner, edit_id)

    def _forget_edits(self, db, owner=None):
        db.execute("DELETE FROM edits WHERE expires <= ? OR owner=?", (time.time(), owner))
        orphaned = {row[0] for row in db.execute(
            "SELECT asset FROM temporary_photos WHERE edit NOT IN (SELECT id FROM edits)")}
        if not orphaned:
            return
        for row in db.execute("SELECT snapshot FROM versions UNION ALL SELECT draft FROM edits UNION ALL SELECT draft FROM workspace"):
            orphaned.difference_update(public_asset_ids(json.loads(row[0])))
        for asset in orphaned:
            db.execute("DELETE FROM assets WHERE id=?", (asset,))
            db.execute("DELETE FROM temporary_photos WHERE asset=?", (asset,))
            (self.images / (asset + ".jpg")).unlink(missing_ok=True)

    def end_edits(self, owner):
        with self._transaction(write=True) as db:
            self._forget_edits(db, owner)

    def _current_workspace(self, db):
        if self.edit_id is None:
            return db.execute("SELECT * FROM workspace WHERE id=1").fetchone()
        row = db.execute("""SELECT e.*, w.original_home FROM edits e CROSS JOIN workspace w
                            WHERE e.id=? AND e.owner=? AND e.expires>?""",
                         (self.edit_id, self.edit_owner, time.time())).fetchone()
        if row is None:
            raise StudioError("This editing session has ended. Open the Studio again.", 410)
        return row

    def _state(self, db):
        workspace = self._current_workspace(db)
        # Saving a draft should not scan the contents of every earlier version.
        history = db.execute("""
            SELECT v.id, v.created, v.label, p.artwork_count, p.covers
            FROM versions v JOIN version_previews p ON p.version=v.id ORDER BY v.id DESC""")
        versions = [
            {"id": version, "created": created, "label": label, "count": count, "covers": json.loads(covers)}
            for version, created, label, count, covers in history
        ]
        base_version = workspace["base_version"] if self.edit_id else versions[0]["id"]
        latest = db.execute("SELECT snapshot FROM versions WHERE id=?", (base_version,)).fetchone()
        draft = json.loads(workspace["draft"])
        dirty = workspace["draft"] != latest["snapshot"]
        return {
            "draft": draft, "revision": workspace["revision"],
            "versions": versions, "live": versions[0]["id"], "originalHome": workspace["original_home"],
            "dirty": dirty, "summary": _change_label(json.loads(latest["snapshot"]), draft) if dirty else "",
        }

    def state(self):
        with self._transaction() as db:
            return self._state(db)

    def _workspace(self, db, revision):
        row = self._current_workspace(db)
        if type(revision) is not int or revision != row["revision"]:
            raise StudioError("The draft changed in another window. Reload the Studio before editing.", 409)
        return row

    def _save(self, db, draft, previous):
        packed = _pack(draft)
        if packed != previous:
            if self.edit_id:
                db.execute("UPDATE edits SET draft=?, revision=revision+1 WHERE id=?", (packed, self.edit_id))
            else:
                db.execute("UPDATE workspace SET draft=?, revision=revision+1 WHERE id=1", (packed,))
        return self._state(db)

    def _validate(self, db, draft, previous):
        ids = {row[0] for row in db.execute("SELECT id FROM assets")}
        return clean_snapshot(draft, ids, previous)

    def save(self, draft, revision):
        with self._transaction(write=True) as db:
            row = self._workspace(db, revision)
            validated = self._validate(db, draft, json.loads(row["draft"]))
            return self._save(db, validated, row["draft"])

    def upload(self, image_bytes, filename, revision, section="paintings", replace=None, extra=False):
        # A filename can contain a location or a private note. Dave supplies the public title.
        if section not in SECTIONS or type(extra) is not bool:
            raise StudioError("Choose an existing portfolio page.")
        if replace is not None and (not isinstance(replace, str) or (not extra and section not in GALLERIES)):
            raise StudioError("Choose a gallery artwork to replace.")
        if not extra and section not in ("index", *GALLERIES):
            raise StudioError("Choose a page image block for this upload.")
        rendered = _jpeg(image_bytes)
        with self._transaction(write=True) as db:
            row = self._workspace(db, revision)
            draft = json.loads(row["draft"])
            asset_id = uuid4().hex
            if extra:
                blocks = draft["extras"][section]
                if replace is not None:
                    block = next((b for b in blocks if b.get("id") == replace), None)
                    if block is None:
                        raise StudioError("That image is no longer on this page.", 404)
                    block["id"] = asset_id
                else:
                    if len(blocks) >= MAX_BLOCKS:
                        raise StudioError(f"A page can have up to {MAX_BLOCKS} blocks.")
                    blocks.append({"type": "image", "position": "after", "id": asset_id, "alt": "", "caption": ""})
            elif section == "index":
                draft.update(home=asset_id, homeAlt="", homeCaption="")
            else:
                gallery = draft["works"] if section == "paintings" else draft["galleries"][section]
                if replace is not None:
                    work = next((w for w in gallery if w["id"] == replace), None)
                    if work is None:
                        raise StudioError("That artwork is no longer in this gallery.", 404)
                    work["id"] = asset_id
                    if draft["home"] == replace:
                        draft["home"] = asset_id
                else:
                    if len(gallery) >= MAX_WORKS:
                        raise StudioError(f"A gallery can contain up to {MAX_WORKS} artworks.")
                    gallery.append({"id": asset_id, "title": "Untitled", "year": "", "caption": "", "alt": ""})
            self._insert_asset(db, asset_id, image_bytes, rendered)
            return self._save(db, draft, row["draft"])

    def asset_path(self, id):
        with self._transaction() as db:
            if not isinstance(id, str) or not db.execute("SELECT 1 FROM assets WHERE id=?", (id,)).fetchone():
                raise StudioError("Photo not found.", 404)
            remote = db.execute("SELECT sha FROM published_media WHERE asset=?", (id,)).fetchone()
            if remote:
                filename = "published-" + remote["sha"]
                path = self.images / (filename + ".jpg")
                if not path.is_file():
                    data = db.execute("SELECT jpeg FROM published_blobs WHERE sha=?", (remote["sha"],)).fetchone()[0]
                    self._write_rendered(filename, data)
                return path
            path = self.images / (id + ".jpg")
            if not path.is_file():
                # Restoring the database alone also restores every source photo.
                source = db.execute("SELECT original FROM assets WHERE id=?", (id,)).fetchone()[0]
                self._write_rendered(id, _jpeg(source))
        return path

    def _version(self, db, version_id):
        if version_id is None:
            row = db.execute("SELECT snapshot FROM versions ORDER BY id DESC LIMIT 1").fetchone()
        elif type(version_id) is int:
            row = db.execute("SELECT snapshot FROM versions WHERE id=?", (version_id,)).fetchone()
        else:
            row = None
        if not row:
            raise StudioError("Portfolio version not found.", 404)
        return json.loads(row["snapshot"])

    def version(self, id=None):
        with self._transaction() as db:
            return self._version(db, id)

    def _cache_publication_photos(self, media, fetch_blob):
        # Fetch each immutable JPEG once. Network operations happen outside the
        # workspace transaction. An interrupted read leaves only reusable bytes,
        # and cannot expose a partial edition or change Dave's work.
        with self._transaction() as db:
            cached = {row[0] for row in db.execute("SELECT sha FROM published_blobs")}
        missing = {}
        for asset, sha in media.items():
            if sha not in cached:
                missing.setdefault(sha, []).append(asset)
        for sha, assets in missing.items():
            for asset in assets:
                local = self.images / (asset + ".jpg")
                if local.is_file():
                    data = local.read_bytes()
                    if _git_blob_sha(data) == sha:
                        break
            else:
                data = fetch_blob(sha)
            _verify_published_jpeg(data, sha)
            with self._transaction(write=True) as db:
                db.execute("INSERT OR IGNORE INTO published_blobs(sha,jpeg) VALUES (?,?)", (sha, data))

    def import_publications(self, records, fetch_blob):
        """Recover published editions and web JPEGs, retaining an existing private edit."""
        versions, media = _publication_records(records)
        self._cache_publication_photos(media, fetch_blob)
        with self._transaction(write=True) as db:
            latest = db.execute("SELECT id,snapshot FROM versions ORDER BY id DESC LIMIT 1").fetchone()
            imported = db.execute("SELECT MAX(version) FROM imported_publications").fetchone()[0]
            if not versions:
                if imported is not None:
                    raise StudioError("The previously imported GitHub history is missing.", 409)
                return self._state(db)
            remote_ids = {record[0] for record in versions}
            local_ids = {row[0] for row in db.execute("SELECT id FROM versions")}
            if versions[0][0] != 1 or not local_ids.issubset(remote_ids):
                raise StudioError("The published history does not match this Studio's versions.", 409)
            workspace = db.execute("SELECT draft,original_home FROM workspace WHERE id=1").fetchone()
            original_home = workspace["original_home"]
            for asset, sha in media.items():
                old = db.execute("SELECT sha FROM published_media WHERE asset=?", (asset,)).fetchone()
                if old is not None and old["sha"] != sha:
                    raise StudioError("A previously published photo has changed on GitHub.", 409)
                db.execute("INSERT OR IGNORE INTO assets(id,original) VALUES (?,X'')", (asset,))
                db.execute("INSERT OR IGNORE INTO published_media(asset,sha) VALUES (?,?)", (asset, sha))
            for version, created, label, snapshot in versions:
                packed = _pack(snapshot)
                old = db.execute("SELECT created,label,snapshot FROM versions WHERE id=?", (version,)).fetchone()
                # Initializing from a checkout made after the first publication
                # seeds its current HTML as v1. The genuine original supersedes
                # that local starting point on the first history import only.
                seed = imported is None and latest["id"] == version == 1
                if old is not None and old["snapshot"] != packed and not seed:
                    raise StudioError("A local and a GitHub version have conflicting content.", 409)
                if version == 1:
                    original_home = snapshot["home"]
                if old is None or tuple(old) != (created, label, packed):
                    db.execute("INSERT OR REPLACE INTO versions VALUES (?,?,?,?)", (version, created, label, packed))
                    self._preview_record(db, version, snapshot)
                db.execute("INSERT OR IGNORE INTO imported_publications(version) VALUES (?)", (version,))
            live = versions[-1]
            new_snapshot = _pack(live[3])
            if latest["snapshot"] != new_snapshot or latest["id"] != live[0] or original_home != workspace["original_home"]:
                draft = new_snapshot if workspace["draft"] == latest["snapshot"] else workspace["draft"]
                db.execute("UPDATE workspace SET draft=?,original_home=?,revision=revision+1 WHERE id=1",
                           (draft, original_home))
            return self._state(db)

    def restore(self, version, revision):
        with self._transaction(write=True) as db:
            row = self._workspace(db, revision)
            return self._save(db, self._version(db, version), row["draft"])

    def publish(self, revision, callback=None):
        with self._transaction(write=True) as db:
            row = self._workspace(db, revision)
            live = db.execute("SELECT id,snapshot FROM versions ORDER BY id DESC LIMIT 1").fetchone()
            if self.edit_id and row["base_version"] != live["id"]:
                raise StudioError("A newer version was published. Save a copy of your edits and reopen the Studio.", 409)
            if row["draft"] != live["snapshot"]:
                next_id = live["id"] + 1
                draft = json.loads(row["draft"])
                matching = db.execute(
                    "SELECT id FROM versions WHERE snapshot=? ORDER BY id DESC LIMIT 1", (row["draft"],)
                ).fetchone()
                if matching:
                    label = f"Restored version {matching['id']}"
                else:
                    label = _change_label(json.loads(live["snapshot"]), draft)
                if callback:
                    callback(draft, next_id)
                db.execute("INSERT INTO versions VALUES (?,?,?,?)", (next_id, _now(), label, row["draft"]))
                self._preview_record(db, next_id, draft)
                if self.edit_id:
                    db.execute("UPDATE edits SET base_version=?, revision=revision+1 WHERE id=?", (next_id, self.edit_id))
                    db.execute("UPDATE workspace SET draft=?, revision=revision+1 WHERE id=1 AND draft=?",
                               (row["draft"], live["snapshot"]))
                else:
                    db.execute("UPDATE workspace SET revision=revision+1 WHERE id=1")
                db.executemany("DELETE FROM temporary_photos WHERE asset=?",
                               ((asset,) for asset in public_asset_ids(draft)))
            return self._state(db)
