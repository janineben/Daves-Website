"""Render the public portfolio and submit one complete revision to GitHub Pages."""

import base64
from html import escape
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


from . import store as portfolio
from .store import _git_blob_sha as _blob_id


PAGES = ("index.html", "paintings.html", "drawings.html", "sculptures.html", "multimedia.html",
         "projects.html", "bio.html", "cv.html", "contact.html")
MEDIA_DIR = "images/studio"
MANIFEST = ".studio-published.json"


class PublishError(Exception):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


def _photo(asset_id, alt, media_url):
    url = "placeholder.svg" if asset_id.startswith("placeholder-") else media_url(asset_id)
    return f'<img src="{escape(url, quote=True)}" alt="{escape(alt, quote=True)}" />'


def _gallery(works, media_url):
    items = []
    for work in works:
        image = _photo(work["id"], work["alt"] or work["title"], media_url)
        fields = [f'<span class="title">{escape(work["title"])}</span>']
        if work["year"]:
            fields.append(f'<span class="year">{escape(work["year"])}</span>')
        if work["caption"]:
            fields.append(f'<p class="artwork-caption">{escape(work["caption"])}</p>')
        caption = "\n          ".join(fields)
        items.append(f'      <div class="gallery-item">\n        {image}\n'
                     f'        <div class="gallery-caption">\n          {caption}\n'
                     '        </div>\n      </div>')
    return '    <div class="gallery">\n' + "\n\n".join(items) + '\n    </div>'


def _homepage(snapshot, media_url):
    featured = snapshot["home"]
    galleries = [snapshot.get("works", []), *snapshot.get("galleries", {}).values()]
    alt = snapshot.get("homeAlt")
    if alt is None:
        alt = next((w["alt"] or w["title"] for works in galleries for w in works if w["id"] == featured),
                   "Dave Jaros")
    image = _photo(featured, alt, media_url)
    if snapshot.get("homeCaption"):
        caption = escape(snapshot["homeCaption"])
        image = f'<figure>{image}<figcaption class="home-caption">{caption}</figcaption></figure>'
    return f'    <div class="hero">\n      {image}\n    </div>'


def _cv(sections):
    result = []
    for section in sections:
        entries = []
        for row in section["entries"]:
            year, description = escape(row["year"]), escape(row["description"])
            entries.append(f'<div class="cv-entry"><span class="cv-year">{year}</span>'
                           f'<span class="cv-desc">{description}</span></div>')
        title = escape(section["title"])
        result.append(f'<div class="cv-section"><h2 class="cv-section-title">{title}</h2>'
                      f'<div class="cv-entries">{"".join(entries)}</div></div>')
    return "\n".join(result)


def _link(text, url):
    label = escape(text)
    if not url or not portfolio.safe_contact_url(url):
        return f'<span>{label}</span>'
    external = ' target="_blank" rel="noopener"' if urlsplit(url).scheme != "mailto" else ""
    return f'<a href="{escape(url, quote=True)}"{external}>{label}</a>'


def _contact(items):
    links = [_link(item["label"], item["url"]) for item in items]
    return '<div class="contact-content">\n' + "\n".join(links) + '\n</div>'


_INSTAGRAM_SLOT = '<!-- studio Instagram link -->'
_INSTAGRAM_ANCHOR = re.compile(r'<a\b(?=[^>]*\bclass=["\'][^"\']*\bnav-instagram\b)[^>]*>.*?</a>', re.S | re.I)
_INSTAGRAM_ICON = ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5"'
                   ' stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="2" width="20" height="20"'
                   ' rx="5" ry="5"/><circle cx="12" cy="12" r="4"/><circle cx="17.5" cy="6.5" r="0.5"'
                   ' fill="currentColor" stroke="none"/></svg>')


def _social_navigation(template, contacts):
    nav = re.search(r"<nav\b[^>]*>.*?</nav\s*>", template, re.I | re.S)
    if nav is None:
        return template
    fragment = nav[0]
    anchor = _INSTAGRAM_ANCHOR.search(fragment)
    slot = anchor[0] if anchor else _INSTAGRAM_SLOT
    if slot not in fragment:
        return template
    updated = _INSTAGRAM_SLOT
    for item in contacts:
        url = item["url"]
        if url and portfolio.safe_contact_url(url) and urlsplit(url).hostname in {"instagram.com", "www.instagram.com"}:
            if anchor:
                updated = re.sub(r'\bhref\s*=\s*("[^"]*"|\'[^\']*\')',
                                 lambda _: f'href="{escape(url, quote=True)}"', slot, count=1, flags=re.I)
            else:
                updated = (f'<a href="{escape(url, quote=True)}" target="_blank" rel="noopener"'
                           f' class="nav-instagram" aria-label="Instagram">{_INSTAGRAM_ICON}</a>')
            break
    return template[:nav.start()] + fragment.replace(slot, updated, 1) + template[nav.end():]


def _block(block, media_url):
    kind, position = block["type"], block["position"]
    if position not in {"before", "after"} or kind not in {"image", "text", "heading", "link"}:
        raise PublishError("Unknown portfolio block.", 400)
    if kind == "image":
        image = _photo(block["id"], block["alt"], media_url)
        caption = f'<figcaption>{escape(block["caption"])}</figcaption>' if block["caption"] else ""
        content = f"<figure>{image}{caption}</figure>"
    elif kind == "link":
        content = _link(block["text"], block["url"])
    else:
        tag = "h2" if kind == "heading" else "p"
        content = f'<{tag}>{escape(block["text"])}</{tag}>'
    return f'<section class="portfolio-block" data-studio-block="{kind}" data-position="{position}">{content}</section>'


def _page_content(stem, snapshot, media_url):
    if stem == "index" and "home" in snapshot:
        return _homepage(snapshot, media_url)
    if stem == "paintings" and "works" in snapshot:
        return _gallery(snapshot["works"], media_url)
    if stem in snapshot.get("galleries", {}):
        return _gallery(snapshot["galleries"][stem], media_url)
    if stem == "bio" and "bio" in snapshot:
        paragraphs = re.split(r"\n\s*\n", snapshot["bio"].strip())
        html = "\n".join(f"<p>{escape(p)}</p>" for p in paragraphs if p)
        return f'<div class="bio-content">\n{html}\n</div>'
    if stem == "cv" and "cv" in snapshot:
        return _cv(snapshot["cv"])
    if stem == "contact" and "contact" in snapshot:
        return _contact(snapshot["contact"])
    return None


def _render(template, page, snapshot, media_url):
    if "contact" in snapshot:
        template = _social_navigation(template, snapshot["contact"])
    stem = Path(page).stem
    body = _page_content(stem, snapshot, media_url)
    extras = snapshot.get("extras", {}).get(stem)
    if body is None and extras is None:
        return template
    main = re.search(r"(<main\b[^>]*>)(.*?)(</main\s*>)", template, re.S | re.I)
    if not main:
        raise PublishError("The portfolio page template needs a main element.")
    if body is None:
        body = re.sub(r'<section class="portfolio-block" data-studio-block=.*?</section>',
                      "", main[2], flags=re.S).strip()
    blocks = {"before": [], "after": []}
    for block in extras or []:
        html = _block(block, media_url)
        blocks[block["position"]].append(html)
    content = "\n".join([*blocks["before"], body, *blocks["after"]])
    return f"{template[:main.start(2)]}\n{content}\n  {template[main.end(2):]}"


def render_page(site_dir, page, snapshot, media_url):
    if page not in PAGES:
        raise ValueError("Unknown Studio page")
    template = (Path(site_dir) / page).read_text(encoding="utf-8")
    return _render(template, page, snapshot, media_url)


class _NoRedirect(HTTPRedirectHandler):
    # A repository transfer needs an explicit configuration update. Keep the
    # server-side token at the configured API endpoint for every request.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _GitHub:
    def __init__(self):
        repo = os.environ.get("STUDIO_GITHUB_REPOSITORY", "")
        branch = os.environ.get("STUDIO_GITHUB_BRANCH", "")
        token = os.environ.get("STUDIO_GITHUB_TOKEN", "")
        if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repo) or not branch or not token:
            raise PublishError("Configure the Studio publishing repository, branch, and credential.", 503)
        self.base = f"https://api.github.com/repos/{repo}/"
        self.branch = quote(branch, safe="")
        self.headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "Dave-Jaros-Studio",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        self.opener = build_opener(_NoRedirect())

    def request(self, method, path, payload=None):
        return self.repo_request(method, "git/" + path, payload)

    def repo_request(self, method, path, payload=None):
        data = json.dumps(payload).encode() if payload is not None else None
        request = Request(self.base + path, data=data, headers=self.headers, method=method)
        try:
            with self.opener.open(request, timeout=25) as response:
                return json.load(response)
        except HTTPError as error:
            if error.code in (409, 422):
                raise PublishError("GitHub declined the update. Check the branch for new changes or publishing rules, then retry.", 409) from None
            if error.code in (401, 403, 404):
                raise PublishError("GitHub could not authorize this publication. Check the Studio repository, branch, and publishing credential.", 503) from None
            raise PublishError("GitHub could not complete this request. The publication can be retried.") from None
        except (OSError, URLError, HTTPException, ValueError):
            raise PublishError("The connection to GitHub was interrupted. The publication can be retried.") from None

    def head(self):
        return self.request("GET", f"ref/heads/{self.branch}")["object"]["sha"]


def publish_github(site_dir, store, snapshot, version_id, expected_head=None):
    """Submit the selected pages/web images as one fast-forward commit.

    On retry, a matching remote tree counts as success, including after a lost
    response to the final branch update. Public originals never come from this
    publisher. The store supplies the metadata-stripped web JPEGs.
    """
    github = _GitHub()
    head = github.head()
    tree_sha = github.request("GET", f"commits/{head}")["tree"]["sha"]
    tree = github.request("GET", f"trees/{tree_sha}?recursive=1")
    if tree["truncated"]:
        raise PublishError("The repository file listing is too large to verify this publication.")
    existing = {entry["path"]: entry["sha"] for entry in tree["tree"] if entry["type"] == "blob"}

    sources = {}
    urls = {}
    for asset_id in portfolio.public_asset_ids(snapshot):
        path = store.asset_path(asset_id)
        digest = _blob_id(path.read_bytes())
        relative_path = f"{MEDIA_DIR}/{digest}.jpg"
        urls[asset_id] = relative_path
        sources[relative_path] = (digest, path)

    changes = []
    retained = set(sources)

    def remote_text(path):
        blob = github.request("GET", f"blobs/{existing[path]}")
        return base64.b64decode(blob["content"]).decode("utf-8")

    previous = None
    archive_images = {}
    if MANIFEST in existing and "galleries" not in snapshot:
        raise PublishError("Reopen Studio to publish this portfolio version.", 409)
    if "galleries" in snapshot:
        from .github_history import decode_manifest, encode_manifest, read_baseline

        previous = decode_manifest(remote_text(MANIFEST)) if MANIFEST in existing else None
        first_parent = previous["baselineParent"] if previous else head
        assets = {key: sources[path][0] for key, path in urls.items()}
        if not previous and version_id != 2:
            raise PublishError("The branch is missing its previous Studio publications. Verify its history before publishing.", 409)
        original = previous.get("original") if previous and previous["version"] == version_id else None
        if not previous:
            if expected_head is not None and expected_head != head:
                raise PublishError("The public website changed since Studio opened. Reopen Studio before publishing.", 409)
            original, archive_images = read_baseline(github, site_dir, existing)
            # Capture this exact edition and its web JPEGs once. Git keeps them
            # reachable even when a later publication removes those photos.
            if any(original["assets"][asset] != assets[asset] for asset in original["assets"].keys() & assets.keys()):
                raise PublishError("An original portfolio photo changed. Reopen Studio before publishing.", 409)
        if original:
            retained.update(f"{MEDIA_DIR}/{sha}.jpg" for sha in original["assets"].values())
        record = encode_manifest(snapshot, assets, version_id, first_parent, original)
        if previous:
            if any(existing.get(f"{MEDIA_DIR}/{sha}.jpg") != sha for sha in previous["assets"].values()):
                raise PublishError("A published photo changed outside Studio. Verify the branch before publishing.", 409)
            if previous != record and previous["version"] != version_id - 1:
                raise PublishError("The published portfolio has changed. Reopen Studio before publishing.", 409)
            for asset, sha in previous["assets"].items():
                if asset in assets and assets[asset] != sha:
                    raise PublishError("A previously published photo has changed. Reopen Studio before publishing.", 409)
        snapshot = record["snapshot"]
        if previous != record:
            content = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
            changes.append({"path": MANIFEST, "mode": "100644", "type": "blob", "content": content})

    for page in PAGES:
        if page not in existing:
            raise PublishError(f"The publishing branch is missing {page}.", 409)
        # Use the current remote page shell so a separate navigation or header
        # edit already on this branch survives a Studio publish.
        template = remote_text(page)
        if previous:
            def previous_url(key):
                return f"{MEDIA_DIR}/{previous['assets'][key]}.jpg"
            if _render(template, page, previous["snapshot"], previous_url) != template:
                raise PublishError(f"{page} was edited outside Studio. Review that change before publishing.", 409)
        html = _render(template, page, snapshot, urls.__getitem__)
        # Legacy snapshots leave some static pages untouched. Keep any managed
        # JPEGs those pages (or the surrounding site navigation) still reference.
        retained.update(re.findall(r"images/studio/[0-9a-f]{40}\.jpg", html))
        if html != template:
            changes.append({"path": page, "mode": "100644", "type": "blob", "content": html})

    if "galleries" in snapshot or snapshot.get("homeCaption") or any(snapshot.get("extras", {}).values()):
        # Current Studio pages share these rules even without extra page blocks.
        # Keep the remote stylesheet outside the managed block intact.
        css = (Path(site_dir) / "style.css").read_text(encoding="utf-8")
        marker = r"/\* Studio page additions \*/.*?/\* End Studio page additions \*/"
        additions = re.search(marker, css, re.S)
        if additions is None:
            raise PublishError("The Studio's page layout stylesheet is missing.", 500)
        additions = additions[0]
        original = remote_text("style.css") if "style.css" in existing else ""
        if not original:
            updated = css
        elif re.search(marker, original, re.S):
            updated = re.sub(marker, lambda _: additions, original, count=1, flags=re.S)
        else:
            separator = "\n" if original.endswith("\n") else "\n\n"
            updated = original + separator + additions + "\n"
        if updated != original:
            changes.append({"path": "style.css", "mode": "100644", "type": "blob", "content": updated})

    for digest in archive_images:
        relative_path = f"{MEDIA_DIR}/{digest}.jpg"
        if relative_path in retained:
            sources.setdefault(relative_path, (digest, None))
    for relative_path, (digest, path) in sources.items():
        if existing.get(relative_path) == digest:
            continue
        data = path.read_bytes() if path is not None else archive_images[digest]
        content = base64.b64encode(data).decode("ascii")
        blob = github.request("POST", "blobs", {"content": content, "encoding": "base64"})
        if blob["sha"] != digest:
            raise PublishError("The uploaded image did not match its Studio copy. Retry publishing.")
        changes.append({"path": relative_path, "mode": "100644", "type": "blob", "sha": digest})

    # Only retire content-addressed images generated by this publisher.
    # Restoring an earlier version re-exports those images from private storage.
    for path, digest in existing.items():
        if path == f"{MEDIA_DIR}/{digest}.jpg" and path not in retained:
            changes.append({"path": path, "mode": "100644", "type": "blob", "sha": None})

    if not changes:
        return head
    new_tree = github.request("POST", "trees", {"base_tree": tree_sha, "tree": changes})["sha"]
    commit = github.request("POST", "commits", {
        "message": f"Publish portfolio version {version_id} from Studio",
        "tree": new_tree,
        "parents": [head],
    })["sha"]
    try:
        github.request("PATCH", f"refs/heads/{github.branch}", {"sha": commit, "force": False})
    except PublishError:
        if github.head() != commit:
            raise
    return commit


def sync_published_history(store, known_commit=None):
    """Recover a cold Studio from the branch and return a refresh cursor."""
    from .github_history import sync

    return sync(_GitHub(), store, known_commit)
