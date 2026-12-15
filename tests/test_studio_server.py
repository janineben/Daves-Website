import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlencode
from wsgiref.util import setup_testing_defaults

from studio.server import SITE, Studio, from_env


class StudioHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.origin = "http://127.0.0.1:8765"
        cls.app = Studio({"origin": cls.origin, "directory": Path(cls.temp.name),
                          "mode": "local", "demo": True})

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def request(self, path, method="GET", cookie="", origin=None, token="", body=b"", host="127.0.0.1:8765"):
        env = {}
        setup_testing_defaults(env)
        route, _, query = path.partition("?")
        env.update({"REQUEST_METHOD": method, "PATH_INFO": route, "QUERY_STRING": query,
                    "HTTP_HOST": host, "HTTP_ORIGIN": origin or self.origin, "HTTP_COOKIE": cookie,
                    "HTTP_X_STUDIO_CSRF": token, "CONTENT_TYPE": "application/json",
                    "CONTENT_LENGTH": str(len(body)), "wsgi.input": io.BytesIO(body)})
        response = {}
        def start(status, headers):
            response.update(status=int(status[:3]), headers=dict(headers))
        response["body"] = b"".join(self.app(env, start))
        return response

    def login(self):
        guest = self.request("/studio/")["headers"]["Set-Cookie"].split(";")[0]
        csrf = self.app.sessions.read({"HTTP_COOKIE": guest})["csrf"]
        login = self.request("/studio/demo-login", "POST", guest, body=urlencode({"csrf": csrf}).encode())
        self.assertEqual(login["status"], 303)
        cookie = login["headers"]["Set-Cookie"].split(";")[0]
        return cookie, json.loads(self.request("/studio/api/state", cookie=cookie)["body"])

    def test_api_requires_artist_session_and_same_origin_edits(self):
        self.assertEqual(self.request("/studio/api/state")["status"], 401)
        self.assertEqual(self.request("/studio/preview/paintings.html")["status"], 401)
        self.assertEqual(self.request("/studio/versions/1/preview/paintings.html")["status"], 401)
        self.assertEqual(self.request("/", host="unrecognized.test")["status"], 400)
        cookie, state = self.login()
        body = json.dumps({"revision": state["revision"]}).encode()
        self.assertEqual(self.request("/studio/api/publish", "POST", cookie, body=body)["status"], 403)
        self.assertEqual(self.request("/studio/api/publish", "POST", cookie,
                                      "https://another.test", state["csrf"], body)["status"], 403)
        self.assertEqual(self.request("/studio/api/logout", "POST", cookie, token=state["csrf"])["status"], 200)
        self.assertEqual(self.request("/studio/api/state", cookie=cookie)["status"], 401)

    def test_hosted_setup_exposes_only_a_closed_landing_page(self):
        with patch.dict("os.environ", {"STUDIO_PUBLISH_MODE": "github"}, clear=True):
            self.app = from_env()
        landing = self.request("/studio/")
        self.assertIn(b"Sign-in will be available", landing["body"])
        self.assertNotIn("Set-Cookie", landing["headers"])
        for path in ("/studio/api/state", "/studio/demo-login", "/studio/sign-in", "/studio/api/publish"):
            self.assertEqual(self.request(path, "POST")["status"], 503)

    def test_originals_and_unpublished_photos_are_private(self):
        cookie, state = self.login()
        data = (SITE / "images/paintings/painting_ghost.JPG").read_bytes()
        response = self.request("/studio/api/upload?revision=" + str(state["revision"]),
                                "POST", cookie, token=state["csrf"], body=data)
        self.assertEqual(response["status"], 200)
        updated = json.loads(response["body"])
        image = updated["draft"]["works"][-1]["id"]
        self.assertEqual(self.request("/studio/media/" + image)["status"], 401)
        self.assertEqual(self.request("/portfolio-media/" + image + ".jpg")["status"], 404)
        self.assertEqual(self.request("/images/paintings/painting_ghost.JPG")["status"], 404)
        private = self.request("/studio/media/" + image, cookie=cookie)
        self.assertEqual(private["status"], 200)
        self.assertNotEqual(private["body"], data)
        self.assertEqual(private["headers"]["Cache-Control"], "no-store")
        self.assertEqual(self.request("/studio/preview/style.css", cookie=cookie)["status"], 200)
        archived = self.request("/studio/versions/1/preview/paintings.html", cookie=cookie)
        self.assertEqual(archived["status"], 200)
        self.assertNotIn(image.encode(), archived["body"])
        self.assertEqual(self.request("/studio/versions/99999/preview/index.html", cookie=cookie)["status"], 404)

    def test_tab_isolation_portable_photo_copy_and_publication(self):
        cookie, session = self.login()
        def post(path, data, mime_json=True):
            body = json.dumps(data).encode() if mime_json else data
            return self.request(path, "POST", cookie, token=session["csrf"], body=body)
        def start():
            result = post("/studio/api/start-edit", {})
            self.assertEqual(result["status"], 200)
            state = json.loads(result["body"])
            return "/studio/edit/" + state["editId"], state
        tab, state = start()
        live = state["live"]
        self.assertFalse(state["dirty"])
        image = (SITE / "images/paintings/painting_ghost.JPG").read_bytes()
        upload = post(tab + "/api/upload?section=index&revision=1", image, False)
        self.assertEqual(upload["status"], 200)
        state = json.loads(upload["body"])
        draft = state["draft"]
        draft["homeCaption"] = "Working copy for Tuesday"
        state = json.loads(post(tab + "/api/draft", {"draft": draft, "revision": state["revision"]})["body"])
        self.assertIn((tab + "/media/" + draft["home"]).encode(),
                      self.request(tab + "/preview/index.html", cookie=cookie)["body"])
        self.assertNotIn(b"Working copy for Tuesday", self.request("/")["body"])
        second, blank = start()
        self.assertNotIn(draft["home"], json.dumps(blank["draft"]))
        other_cookie, _ = self.login()
        self.assertEqual(self.request(tab + "/api/state", cookie=other_cookie)["status"], 410)
        copy = post(tab + "/api/working-copy", {"revision": state["revision"]})
        self.assertEqual(copy["headers"]["Content-Type"], "application/zip")
        self.assertEqual(post("/studio/api/logout", {})["status"], 200)
        cookie, session = self.login()
        self.assertEqual(self.request(tab + "/api/state", cookie=cookie)["status"], 410)
        tab, state = start()
        self.assertFalse(state["dirty"])
        url = tab + "/api/open-copy?revision=1"
        self.assertEqual(post(url, b"invalid file", False)["status"], 400)
        opened = post(url, copy["body"], False)
        self.assertEqual(opened["status"], 200, opened["body"][:300])
        state = json.loads(opened["body"])
        self.assertEqual(state["draft"]["homeCaption"], draft["homeCaption"])
        self.assertEqual(state["live"], live)
        self.assertEqual(len(state["versions"]), len(blank["versions"]))
        home = state["draft"]["home"]
        self.assertEqual(self.request(tab + "/media/" + home, cookie=cookie)["status"], 200)
        self.assertEqual(self.request("/portfolio-media/" + home + ".jpg")["status"], 404)
        competing, older = start()
        published = post(tab + "/api/publish", {"revision": state["revision"]})
        self.assertEqual(json.loads(published["body"])["live"], live + 1)
        self.assertIn(b"Working copy for Tuesday", self.request("/")["body"])
        self.assertEqual(post(competing + "/api/publish", {"revision": older["revision"]})["status"], 409)
        self.assertEqual(post(competing + "/api/working-copy", {"revision": older["revision"]})["status"], 200)
        self.assertNotIn(b"Working copy for Tuesday",
                         self.request(tab + f"/versions/{live}/preview/index.html", cookie=cookie)["body"])

    def test_hosted_login_checks_google_identity_and_rotates_cookie(self):
        self.app = Studio({"origin": "https://studio.example", "directory": Path(self.temp.name),
                           "mode": "standalone", "demo": False, "client": "client",
                           "secret": "secret", "email": "artist@example.com"})
        def hosted(path, cookie=""):
            return self.request(path, cookie=cookie, host="studio.example")
        guest = hosted("/studio/")["headers"]["Set-Cookie"]
        self.assertIn("; Secure", guest)
        guest = guest.split(";")[0]
        state = self.app.sessions.read({"HTTP_COOKIE": guest})["csrf"]
        self.assertIn("code_challenge_method=S256", hosted("/studio/sign-in", guest)["headers"]["Location"])
        google_responses = [io.BytesIO(b'{"access_token":"example"}'),
                            io.BytesIO(b'{"email_verified":true,"email":"Artist@Example.com"}')]
        with patch("studio.auth.urlopen", side_effect=google_responses) as google:
            done = hosted("/studio/callback?code=test&state=" + state, guest)
            self.assertEqual(google.call_count, 2)
            self.assertIn(b"code_verifier=", google.call_args_list[0].kwargs["data"])
            self.assertEqual(google.call_args_list[1].args[0].get_header("Authorization"), "Bearer example")
        cookie = done["headers"]["Set-Cookie"].split(";")[0]
        self.assertNotEqual(cookie, guest)
        self.assertEqual(hosted("/studio/api/state", guest)["status"], 401)
        self.assertEqual(hosted("/studio/api/state", cookie)["status"], 200)
        self.assertEqual(hosted("/studio/demo-login", guest)["status"], 401)
        self.app = Studio(self.app.config)
        self.assertEqual(hosted("/studio/api/state", cookie)["status"], 200)
        self.app = Studio({**self.app.config, "email": "another.artist@example.com"})
        self.assertEqual(hosted("/studio/api/state", cookie)["status"], 401)

    def test_hosted_sign_in_requires_the_configured_verified_artist(self):
        self.app = Studio({"origin": "https://studio.example", "directory": Path(self.temp.name),
                           "mode": "standalone", "demo": False, "client": "client",
                           "secret": "secret", "email": "artist@example.com"})
        for email, verified in (("visitor@example.com", True), ("artist@example.com", False)):
            with self.subTest(email=email, verified=verified):
                guest = self.request("/studio/", host="studio.example")["headers"]["Set-Cookie"].split(";")[0]
                state = self.app.sessions.read({"HTTP_COOKIE": guest})["csrf"]
                responses = [io.BytesIO(b'{"access_token":"example"}'), io.BytesIO(json.dumps(
                    {"email": email, "email_verified": verified}).encode())]
                with patch("studio.auth.urlopen", side_effect=responses):
                    result = self.request("/studio/callback?code=test&state=" + state, cookie=guest,
                                          host="studio.example")
                self.assertIn(b"Sign-in did not complete", result["body"])
                new_guest = result["headers"]["Set-Cookie"].split(";")[0]
                self.assertEqual(self.request("/studio/api/state", cookie=new_guest,
                                              host="studio.example")["status"], 401)

    def test_homepage_photo_publish_restore_and_restart(self):
        cookie, state = self.login()
        first_version = state["live"]
        source = (SITE / "images/paintings/painting_ghost.JPG").read_bytes()
        upload = self.request("/studio/api/upload?section=index&revision=" + str(state["revision"]),
                              "POST", cookie, token=state["csrf"], body=source)
        self.assertEqual(upload["status"], 200)
        state = json.loads(upload["body"])
        asset = state["draft"]["home"]
        public_path = "/portfolio-media/" + asset + ".jpg"
        self.assertEqual(self.request(public_path)["status"], 404)
        self.assertIn(asset.encode(), self.request("/studio/preview/index.html", cookie=cookie)["body"])

        def action(kind, **params):
            response = self.request("/studio/api/" + kind, "POST", cookie, token=state["csrf"],
                                    body=json.dumps({"revision": state["revision"], **params}).encode())
            self.assertEqual(response["status"], 200)
            return json.loads(response["body"])

        state = action("publish")
        self.assertIn(public_path.encode(), self.request("/")["body"])
        public = self.request(public_path)
        self.assertEqual(public["status"], 200)
        self.assertEqual(public["body"], self.app.store.asset_path(asset).read_bytes())
        self.assertNotEqual(public["body"], source)
        self.app = Studio(self.app.config)
        self.assertEqual(self.request("/")["status"], 200)
        self.assertIn(public_path.encode(), self.request("/")["body"])
        self.assertEqual(self.request("/studio/api/state", cookie=cookie)["status"], 200)
        state = action("restore", version=first_version)
        self.assertIn(public_path.encode(), self.request("/")["body"])
        self.assertNotIn(asset.encode(), self.request("/studio/preview/index.html", cookie=cookie)["body"])
        state = action("publish")
        self.assertNotIn(public_path.encode(), self.request("/")["body"])
        self.assertEqual(self.request(public_path)["status"], 404)
        self.assertIn(asset.encode(), self.request(
            f"/studio/versions/{first_version + 1}/preview/index.html", cookie=cookie)["body"])


if __name__ == "__main__":
    unittest.main()
