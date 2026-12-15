"""One-artist sessions and Google sign-in for the hosted Studio."""

import base64
import hashlib
import hmac
import json
import secrets
import sqlite3
import time
from contextlib import closing
from http.cookies import CookieError, SimpleCookie
from urllib.parse import urlencode
from urllib.request import Request, urlopen


class Sessions:
    def __init__(self, directory, config):
        self.path = directory / "sessions.sqlite3"
        self.demo = config["demo"]
        self.cookie_name = "studio_demo" if self.demo else "__Host-studio"
        # A reused volume can belong to a new hosted origin or artist. Keep the
        # original local-demo keys while binding every hosted login to its owner.
        self.key_prefix = b""
        if not self.demo:
            scope = (config["origin"], config["client"], config["email"].casefold())
            self.key_prefix = json.dumps(scope).encode("utf-8") + b"\0"
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS sessions (
                key TEXT PRIMARY KEY, authorized INTEGER, csrf TEXT,
                verifier TEXT, expires REAL)""")
            db.commit()

    def _session_key(self, token):
        return hashlib.sha256(self.key_prefix + token.encode("ascii")).hexdigest()

    def issue(self, authorized=False):
        token = secrets.token_urlsafe(32)
        age = 8 * 3600 if authorized else 600
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("DELETE FROM sessions WHERE expires <= ?", (time.time(),))
            db.execute("INSERT INTO sessions VALUES (?,?,?,?,?)", (
                self._session_key(token), int(authorized), secrets.token_urlsafe(32),
                secrets.token_urlsafe(48), time.time() + age,
            ))
            db.commit()
        return self.cookie(token, age)

    def cookie(self, token="", age=0):
        secure = "" if self.demo else "; Secure"
        return f"{self.cookie_name}={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={age}{secure}"

    def read(self, environ):
        jar = SimpleCookie()
        try:
            jar.load(environ.get("HTTP_COOKIE", ""))
        except CookieError:
            return None
        item = jar.get(self.cookie_name)
        if not item or not item.value.isascii() or len(item.value) > 128:
            return None
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            return db.execute("SELECT * FROM sessions WHERE key=? AND expires>?",
                              (self._session_key(item.value), time.time())).fetchone()

    def consume(self, session):
        with closing(sqlite3.connect(self.path)) as db:
            changed = db.execute("DELETE FROM sessions WHERE key=?", (session["key"],)).rowcount
            db.commit()
            return bool(changed)


def login_url(config, session):
    hashed = hashlib.sha256(session["verifier"].encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(hashed).decode("ascii").rstrip("=")
    return "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode({
        "client_id": config["client"], "redirect_uri": config["origin"] + "/studio/callback",
        "response_type": "code", "scope": "openid email", "state": session["csrf"],
        "code_challenge": challenge, "code_challenge_method": "S256", "prompt": "select_account",
    })


def allowed_google_account(config, session, code):
    post = urlencode({
        "client_id": config["client"], "client_secret": config["secret"], "code": code,
        "code_verifier": session["verifier"], "grant_type": "authorization_code",
        "redirect_uri": config["origin"] + "/studio/callback",
    }).encode("ascii")
    with urlopen("https://oauth2.googleapis.com/token", data=post, timeout=12) as response:
        token = json.load(response)["access_token"]
    request = Request("https://openidconnect.googleapis.com/v1/userinfo",
                      headers={"Authorization": "Bearer " + token})
    with urlopen(request, timeout=12) as response:
        info = json.load(response)
    email = info.get("email", "")
    return bool(info.get("email_verified") is True and isinstance(email, str) and
                hmac.compare_digest(email.casefold().encode(), config["email"].casefold().encode()))
