"""Rebuild Studio's published editions from the configured GitHub branch."""

import base64
import binascii
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
from tempfile import TemporaryDirectory
from urllib.parse import unquote

from . import store as portfolio
from .publish import MANIFEST, MEDIA_DIR, PAGES, PublishError, _blob_id


def _invalid():
    return PublishError("GitHub's published portfolio history could not be verified.", 409)


def _sha(value):
    if not isinstance(value, str) or not re.fullmatch("[a-f0-9]{40}", value):
        raise _invalid()
    return value


def _edition(snapshot, assets):
    if not isinstance(assets, dict):
        raise _invalid()
    for asset, sha in assets.items():
        if not isinstance(asset, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", asset):
            raise _invalid()
        _sha(sha)
    # Earlier callers supplied only sections with extra blocks. Missing
    # sections mean no additions; unknown fields are never serialized.
    snapshot = dict(snapshot)
    snapshot["extras"] = {**dict.fromkeys(portfolio.SECTIONS, []), **snapshot["extras"]}
    clean = portfolio.clean_snapshot(snapshot, assets)
    if set(portfolio.public_asset_ids(clean)) != set(assets):
        raise _invalid()
    return {"snapshot": clean, "assets": assets}


def encode_manifest(snapshot, assets, version, baseline_parent, original=None):
    if type(version) is not int or not 2 <= version <= 9999999999:
        raise _invalid()
    record = {"schema": 1, "version": version, "baselineParent": _sha(baseline_parent),
              **_edition(snapshot, assets)}
    if original is not None:
        if version != 2:
            raise _invalid()
        record["original"] = _edition(original["snapshot"], original["assets"])
    return record


def decode_manifest(raw):
    try:
        data = json.loads(raw)
        if data["schema"] != 1:
            raise _invalid()
        clean = encode_manifest(data["snapshot"], data["assets"], data["version"], data["baselineParent"], data.get("original"))
        if clean != data:
            raise _invalid()
        return clean
    except (KeyError, TypeError, ValueError, portfolio.StudioError):
        raise _invalid() from None


def _decode_blob(blob, sha):
    try:
        data = base64.b64decode("".join(blob["content"].split()), validate=True)
    except (ValueError, KeyError, TypeError, binascii.Error):
        raise _invalid() from None
    if _blob_id(data) != _sha(sha):
        raise _invalid()
    return data


def _blob(github, sha):
    return _decode_blob(github.request("GET", f"blobs/{_sha(sha)}"), sha)


def _tree(github, commit):
    info = github.request("GET", f"commits/{_sha(commit)}")
    tree = github.request("GET", f"trees/{_sha(info['tree']['sha'])}?recursive=1")
    if tree["truncated"]:
        raise _invalid()
    return info, {f["path"]: f["sha"] for f in tree["tree"] if f["type"] == "blob"}


class _Baseline(portfolio.Store):
    """Use the ordinary HTML importer against an immutable public Git tree."""

    def __init__(self, github, checkout, files, temp_dir):
        self.github = github
        self.checkout = checkout
        self.files = files
        self.site_dir = Path(temp_dir)
        self.assets = {}
        self.derivatives = {}
        self.rendered = {}

    def file(self, relative):
        sha = self.files.get(relative)
        if sha is None:
            raise _invalid()
        path = (self.checkout / relative).resolve()
        if path.is_relative_to(self.checkout) and path.is_file():
            data = path.read_bytes()
            if _blob_id(data) == sha:
                return data
        return _blob(self.github, sha)

    def snapshot(self):
        for page in PAGES:
            (self.site_dir / page).write_bytes(self.file(page))
        return self._baseline(None)

    def _import_asset(self, db, local_src, occurrence=0):
        if not isinstance(local_src, str):
            raise _invalid()
        relative = PurePosixPath(unquote(local_src).lstrip("/"))
        if (not relative.parts or relative.parts[0] != "images" or ".." in relative.parts or
                "\\" in str(relative) or ":" in str(relative)):
            raise _invalid()
        relative = relative.as_posix()
        original_sha = self.files.get(relative)
        if original_sha not in self.rendered:
            data = self.file(relative)
            if relative == f"{MEDIA_DIR}/{original_sha}.jpg":
                portfolio._verify_published_jpeg(data, original_sha)
            else:
                data = portfolio._jpeg(data)
            sha = _blob_id(data)
            self.rendered[original_sha] = sha
            self.derivatives[sha] = data
        # Store uses the relative source path and gallery occurrence for IDs.
        identity = relative + (f"\x00{occurrence}" if occurrence else "")
        asset = hashlib.sha256(identity.encode()).hexdigest()[:32]
        self.assets[asset] = self.rendered[original_sha]
        return asset


def _changes(github, head):
    """List changes at a fixed Git head so pagination cannot skip a version."""
    page = 1
    while True:
        entries = github.repo_request("GET", f"commits?sha={head}&path={MANIFEST}&per_page=100&page={page}")
        if not isinstance(entries, list):
            raise _invalid()
        yield from entries
        if len(entries) < 100:
            return
        page += 1


def read_baseline(github, checkout, files):
    with TemporaryDirectory() as temp:
        baseline = _Baseline(github, Path(checkout).resolve(), files, temp)
        snapshot = baseline.snapshot()
    return {"snapshot": snapshot, "assets": baseline.assets}, baseline.derivatives


def sync(github, store, known_commit=None):
    head = _sha(github.head())
    if head == known_commit:
        return head
    changes = list(_changes(github, head))
    info, files = _tree(github, head)
    if bool(changes) != (MANIFEST in files):
        raise _invalid()
    editions = []
    for change in reversed(changes):
        commit = _sha(change["sha"])
        # The contents endpoint omits large files. Git Data blobs support all
        # snapshot sizes the editor accepts. Read the paths at the actual commit.
        version_files = files if commit == head else _tree(github, commit)[1]
        if MANIFEST not in version_files:
            raise _invalid()
        entry = decode_manifest(_blob(github, version_files[MANIFEST]))
        if (not editions and entry["version"] != 2 or
                editions and (entry["version"] != editions[-1][0]["version"] + 1 or
                              entry["baselineParent"] != editions[0][0]["baselineParent"])):
            raise _invalid()
        if not editions and [p["sha"] for p in change["parents"]] != [entry["baselineParent"]]:
            raise _invalid()
        selected = set(entry["assets"].values()) | set(entry.get("original", {}).get("assets", {}).values())
        if any(version_files.get(f"{MEDIA_DIR}/{sha}.jpg") != sha for sha in selected):
            raise _invalid()
        editions.append((entry, change["commit"]["committer"]["date"]))

    if editions:
        first = editions[0][0]
        info = github.request("GET", f"commits/{first['baselineParent']}")
        original = first.get("original")
        if not original:
            raise _invalid()
        derivatives = {}
    else:
        original, derivatives = read_baseline(github, store.site_dir, files)
    records = [{"id": 1, **original, "label": "Original portfolio", "created": info["committer"]["date"]}]
    by_snapshot = {portfolio._pack(original["snapshot"]): 1}
    for entry, date in editions:
        snapshot = entry["snapshot"]
        packed = portfolio._pack(snapshot)
        match = by_snapshot.get(packed)
        label = f"Restored version {match}" if match else portfolio._change_label(records[-1]["snapshot"], snapshot)
        records.append({"id": entry["version"], "snapshot": snapshot, "assets": entry["assets"],
                        "label": label, "created": date})
        by_snapshot[packed] = entry["version"]

    def fetch(sha):
        return derivatives[sha] if sha in derivatives else _blob(github, sha)

    store.import_publications(records, fetch)
    return head
