"""WSGI entry point for the public preview and private Studio."""

import hmac
import json
import logging
import os
import re
from html import escape
from http import HTTPStatus
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from urllib.parse import parse_qs, urlsplit

from .auth import Sessions, allowed_google_account, login_url
from .publish import PAGES, PublishError, publish_github, render_page, sync_published_history
from .store import Store, StudioError, public_asset_ids
from .working_copy import MAX_COPY, export_copy, open_copy


SITE = Path(__file__).resolve().parent.parent
UI = SITE / "studio" / "ui"
ASSETS = {"script.js": "text/javascript", "style.css": "text/css", "placeholder.svg": "image/svg+xml"}
UI_FILES = {"studio.js": "text/javascript", "studio.css": "text/css", "login.css": "text/css",
            "sections.js": "text/javascript", "sections.css": "text/css"}


def settings():
    names = {"origin": "STUDIO_PUBLIC_ORIGIN", "email": "STUDIO_ARTIST_EMAIL",
             "client": "STUDIO_GOOGLE_CLIENT_ID", "secret": "STUDIO_GOOGLE_CLIENT_SECRET",
             "directory": "STUDIO_DATA_DIR"}
    values = {key: os.environ.get(name, "").strip() for key, name in names.items()}
    mode = os.environ.get("STUDIO_PUBLISH_MODE", "standalone")
    missing = [name for key, name in names.items() if not values[key] and (key != "directory" or mode != "github")]
    if missing:
        raise ValueError("Missing Studio settings: " + ", ".join(missing))
    origin = urlsplit(values["origin"])
    if origin.scheme != "https" or not origin.hostname or origin.username or origin.password or origin.path not in ("", "/") or origin.query or origin.fragment:
        raise ValueError("STUDIO_PUBLIC_ORIGIN must be an HTTPS origin without a path.")
    values["origin"] = values["origin"].rstrip("/")
    directory = Path(values["directory"]) if values["directory"] else None
    if directory is not None and (not directory.is_absolute() or directory.resolve().is_relative_to(SITE)):
        raise ValueError("STUDIO_DATA_DIR must be an absolute private directory outside the checkout.")
    if mode not in {"standalone", "github"}:
        raise ValueError("STUDIO_PUBLISH_MODE must be standalone or github.")
    if mode == "github" and not all(os.environ.get(name) for name in (
            "STUDIO_GITHUB_REPOSITORY", "STUDIO_GITHUB_BRANCH", "STUDIO_GITHUB_TOKEN")):
        raise ValueError("GitHub publishing needs a repository, branch and server credential.")
    values.update(demo=False, mode=mode, directory=directory)
    return values


def from_env():
    if os.environ.get("STUDIO_PUBLISH_MODE") == "github" and not all(
        os.environ.get(key, "").strip() for key in
        ("STUDIO_GOOGLE_CLIENT_ID", "STUDIO_GOOGLE_CLIENT_SECRET", "STUDIO_GITHUB_TOKEN")
    ):
        # The OAuth client needs the host's assigned callback URL during setup.
        # Until its credentials exist, no editor, sessions or storage are opened.
        logging.warning("Studio is awaiting its Google or GitHub credentials.")
        return awaiting_setup
    return Studio(settings())


def awaiting_setup(environ, start_response):
    page = environ["REQUEST_METHOD"] in {"GET", "HEAD"} and environ.get("PATH_INFO") in {"/", "/studio", "/studio/"}
    message = (b'<!doctype html><html lang="en"><meta charset="utf-8">'
               b'<meta name="viewport" content="width=device-width, initial-scale=1">'
               b'<title>Artist studio | Dave Jaros</title><main><h1>Artist studio</h1>'
               b'<p>Sign-in will be available when setup is complete.</p>'
               b'<a href="https://davejaros.com/">View Dave Jaros\'s portfolio</a></main></html>'
               if page else b'Studio sign-in is unavailable.')
    start_response("200 OK" if page else "503 Service Unavailable", [
        ("Content-Type", "text/html; charset=utf-8" if page else "text/plain; charset=utf-8"),
        ("Cache-Control", "no-store"), ("X-Robots-Tag", "noindex, nofollow"),
        ("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'"),
        ("Content-Length", str(len(message)))])
    return [b"" if environ["REQUEST_METHOD"] == "HEAD" else message]


def sign_in_page(session, demo, image_url, message=""):
    if demo:
        action = f"""<form method="post" action="/studio/demo-login">
          <input type="hidden" name="csrf" value="{escape(session['csrf'], quote=True)}">
          <button class="entry" type="submit">Open local Studio <span aria-hidden="true">→</span></button>
        </form>"""
        explanation = "Open a private local copy to edit any page of the portfolio."
    else:
        action = '<a class="entry" href="/studio/sign-in">Sign in with Google <span aria-hidden="true">→</span></a>'
        explanation = "Sign in to edit your portfolio, preview your pages, and publish your changes."
    alert = f'<p class="error" role="alert">{escape(message)}</p>' if message else ""
    return f"""<!doctype html>
<html lang="en"><head>
  <meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="robots" content="noindex,nofollow"><title>Artist studio · Dave Jaros</title>
  <link rel="stylesheet" href="/studio/ui/login.css">
</head><body>
  <header><a class="signature" href="/">Dave Jaros</a>
    <a class="portfolio" href="/">View portfolio <span aria-hidden="true">↗</span></a></header>
  <main>
    <div class="plate"><img src="{escape(image_url, quote=True)}" alt="Featured work from Dave Jaros’s portfolio"></div>
    <section class="entry-panel" aria-labelledby="studio-title">
      <h1 id="studio-title">Artist studio</h1>
      <p>{explanation}</p>{alert}
      {action}
    </section>
  </main>
</body></html>"""


def payload(data, content_type="text/html; charset=utf-8", status=200, headers=()):
    if isinstance(data, str):
        data = data.encode("utf-8")
    return status, [("Content-Type", content_type), *headers], data


def json_response(data, status=200):
    return payload(json.dumps(data), "application/json", status)


def redirect(path, cookie=None):
    headers = [("Location", path)]
    if cookie:
        headers.append(("Set-Cookie", cookie))
    return payload("", status=303, headers=headers)


def body(environ, limit):
    if not environ.get("CONTENT_LENGTH"):
        raise StudioError("Request length is required.", 411)
    try:
        length = int(environ["CONTENT_LENGTH"])
    except ValueError:
        raise StudioError("Invalid request length.", 400) from None
    if length < 0 or length > limit:
        raise StudioError("This file or request is too large.", 413)
    data = environ["wsgi.input"].read(length)
    if len(data) != length:
        raise StudioError("The upload was interrupted.", 400)
    return data


def equal_token(candidate, expected):
    return isinstance(candidate, str) and hmac.compare_digest(candidate.encode(), expected.encode())


class Studio:
    def __init__(self, config):
        self.config = config
        self.host = urlsplit(config["origin"]).netloc.lower()
        self.demo = config["demo"]
        self.github = config["mode"] == "github" and not self.demo
        self.scratch = TemporaryDirectory(prefix="dave-studio-") if not config.get("directory") and self.github else None
        directory = Path(self.scratch.name if self.scratch else config["directory"])
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.store = Store(directory, SITE)
        self.sessions = Sessions(directory, config)
        self.refresh_lock = Lock()
        self.github_commit = sync_published_history(self.store) if self.github else None

    def __call__(self, environ, start_response):
        path = environ.get("PATH_INFO", "/")
        try:
            result = self.route(environ, path)
        except PublishError as error:
            result = json_response({"error": str(error), "operation": "publication"}, error.status)
        except StudioError as error:
            result = json_response({"error": str(error)}, error.status)
        except Exception:
            logging.exception("Studio request failed on %s", path.split("?")[0])
            result = json_response({"error": "The Studio could not complete this request."}, 500)
        status, headers, data = result
        headers.extend([
            ("Content-Length", str(len(data))), ("Cache-Control", "no-store"),
            ("Referrer-Policy", "strict-origin"), ("X-Content-Type-Options", "nosniff"),
            ("X-Frame-Options", "SAMEORIGIN"),
            ("Content-Security-Policy", "default-src 'self'; img-src 'self' blob: data:; "
             "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
             "font-src 'self' https://fonts.gstatic.com; frame-ancestors 'self'; "
             "base-uri 'self'; form-action 'self'; object-src 'none'"),
        ])
        start_response(f"{status} {HTTPStatus(status).phrase}", headers)
        return [b"" if environ["REQUEST_METHOD"] == "HEAD" else data]

    def state(self, session, data=None):
        return json_response({**(data or self.store.state()), "csrf": session["csrf"],
                              "mode": "github" if self.github else ("local" if self.demo else "standalone")})

    def route(self, env, path):
        if env.get("HTTP_HOST", "").lower() != self.host:
            raise StudioError("Unknown Studio address.", 400)
        method = env["REQUEST_METHOD"]
        read = method in {"GET", "HEAD"}
        if not read and method != "POST":
            raise StudioError("Method unavailable.", 405)
        session = self.sessions.read(env) if path.startswith("/studio") else None
        active = session is not None and session["authorized"]
        if not read and env.get("HTTP_ORIGIN") != self.config["origin"]:
            raise StudioError("Open the Studio at its configured address and try again.", 403)
        if path in {"/studio", "/studio/"} and read:
            if active:
                return payload((UI / "index.html").read_bytes())
            return self.login_screen(session)
        if path.startswith("/studio/ui/") and read:
            name = path.removeprefix("/studio/ui/")
            if name in UI_FILES:
                return payload((UI / name).read_bytes(), UI_FILES[name])
        if path == "/studio/demo-login" and self.demo and method == "POST" and session and not active:
            token = parse_qs(body(env, 2048).decode("ascii", "replace")).get("csrf", [""])[0]
            if equal_token(token, session["csrf"]) and self.sessions.consume(session):
                return redirect("/studio/", self.sessions.issue(True))
            raise StudioError("Your sign-in has expired. Open the Studio again.", 403)
        if path == "/studio/sign-in" and read and not self.demo:
            return redirect(login_url(self.config, session)) if session and not active else redirect("/studio/")
        if path == "/studio/callback" and read and not self.demo:
            fields = parse_qs(env.get("QUERY_STRING", ""))
            state = fields.get("state", [""])[0]
            code = fields.get("code", [""])[0]
            if session and not active and equal_token(state, session["csrf"]) and self.sessions.consume(session):
                try:
                    if code and allowed_google_account(self.config, session, code):
                        return redirect("/studio/", self.sessions.issue(True))
                except (OSError, ValueError, KeyError):
                    pass
            return self.login_screen(None, "Sign-in did not complete. Use the artist account and try again.")
        if path.startswith("/studio/"):
            if not active:
                raise StudioError("Your session has ended. Open the Studio and sign in.", 401)
            store = self.store
            prefix = "/studio"
            editing = re.fullmatch(r"/studio/edit/([a-f0-9]{32})(/.*)", path)
            if editing:
                store = self.store.edit_context(session["key"], editing[1])
                prefix += "/edit/" + editing[1]
                path = "/studio" + editing[2]
            if path == "/studio/api/state" and read:
                return self.state(session, store.state())
            if path.startswith("/studio/media/") and read:
                return self.image(path.removeprefix("/studio/media/"))
            if path.startswith("/studio/preview/") and read:
                return self.page(path.removeprefix("/studio/preview/"), private=True, store=store, prefix=prefix)
            archived = re.fullmatch(r"/studio/versions/([1-9][0-9]{0,9})/preview/([^/]+)", path)
            if archived and read:
                return self.page(archived[2], private=True, version=int(archived[1]), store=store, prefix=prefix)
            if method == "POST" and path.startswith("/studio/api/"):
                if not equal_token(env.get("HTTP_X_STUDIO_CSRF", ""), session["csrf"]):
                    raise StudioError("Reload the Studio before making more changes.", 403)
                return self.mutate(env, path.removeprefix("/studio/api/"), session, store)
        if read and path.startswith("/portfolio-media/"):
            asset = path.removeprefix("/portfolio-media/").removesuffix(".jpg")
            live = self.store.version()
            if asset in public_asset_ids(live):
                return self.image(asset)
        if read and not path.startswith("/studio"):
            return self.page(path.lstrip("/") or "index.html")
        raise StudioError("Page not found.", 404)

    def login_screen(self, session, message=""):
        headers = []
        if session is None:
            cookie = self.sessions.issue()
            session = self.sessions.read({"HTTP_COOKIE": cookie.split(";")[0]})
            headers.append(("Set-Cookie", cookie))
        hero = self.store.version()["home"]
        return payload(sign_in_page(session, self.demo, f"/portfolio-media/{hero}.jpg", message), headers=headers)

    def image(self, asset):
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", asset):
            raise StudioError("Photo not found.", 404)
        return payload(self.store.asset_path(asset).read_bytes(), "image/jpeg")

    def page(self, name, private=False, version=None, store=None, prefix="/studio"):
        if name in ASSETS:
            return payload((SITE / name).read_bytes(), ASSETS[name])
        if name not in PAGES:
            raise StudioError("Page not found.", 404)
        store = store or self.store
        snapshot = store.state()["draft"] if private and version is None else store.version(version)
        def media_url(asset):
            return f"{prefix}/media/{asset}" if private else f"/portfolio-media/{asset}.jpg"
        return payload(render_page(SITE, name, snapshot, media_url))

    def mutate(self, env, action, session, store):
        if action == "logout":
            self.sessions.consume(session)
            self.store.end_edits(session["key"])
            return payload('{"ok":true}', "application/json", headers=[("Set-Cookie", self.sessions.cookie())])
        if action == "start-edit" and not store.edit_id:
            if self.github:
                with self.refresh_lock:
                    self.github_commit = sync_published_history(store, known_commit=self.github_commit)
            tab = store.start_edit(session["key"], session["expires"])
            state = tab.state()
            state["editId"] = tab.edit_id
            earlier = store.state()
            if earlier["dirty"]:
                state["legacyDraftRevision"] = earlier["revision"]
            return self.state(session, state)
        if action in {"upload", "open-copy"}:
            query = parse_qs(env.get("QUERY_STRING", ""))
            revision = query.get("revision", [""])[0]
            if not revision.isascii() or not revision.isdigit() or len(revision) > 15:
                raise StudioError("Reload the Studio before uploading.", 400)
            if action == "open-copy":
                if not store.edit_id:
                    raise StudioError("Open a Studio editing window first.")
                result = open_copy(store, int(revision), body(env, MAX_COPY))
            else:
                result = store.upload(body(env, 32 * 1024 * 1024), "", int(revision),
                                      section=query.get("section", ["paintings"])[0],
                                      replace=query.get("replace", [None])[0],
                                      extra=query.get("extra", ["0"])[0] == "1")
            return self.state(session, result)
        if env.get("CONTENT_TYPE", "").split(";")[0] != "application/json":
            raise StudioError("Expected a JSON request.", 415)
        try:
            data = json.loads(body(env, 2 * 1024 * 1024))
        except (ValueError, UnicodeError):
            raise StudioError("Invalid JSON.", 400) from None
        if not isinstance(data, dict) or type(data.get("revision")) is not int:
            raise StudioError("Reload the Studio before making changes.", 400)
        revision = data["revision"]
        if action == "working-copy":
            return payload(export_copy(store, revision), "application/zip", headers=[
                ("Content-Disposition", 'attachment; filename="dave-portfolio.studio.zip"')])
        if action == "draft":
            result = store.save(data.get("draft"), revision)
        elif action == "restore" and type(data.get("version")) is int:
            result = store.restore(data["version"], revision)
        elif action == "publish":
            def send(snapshot, version):
                return publish_github(SITE, self.store, snapshot, version, expected_head=self.github_commit)
            try:
                result = store.publish(revision, send if self.github else None)
            except StudioError as error:
                if error.status == 409:
                    raise PublishError(str(error), 409) from error
                raise
        else:
            raise StudioError("Unknown Studio action.", 404)
        return self.state(session, result)
