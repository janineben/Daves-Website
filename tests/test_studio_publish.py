import base64
import json
from io import BytesIO
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from PIL import Image

from studio import publish


ROOT = Path(__file__).resolve().parents[1]


class PublishingTests(TestCase):
    def setUp(self):
        self.work = {"id": "private-image-key", "title": "Two <figures>", "year": "2025",
                     "alt": 'Two "figures"', "caption": 'Ink & paper'}
        self.snapshot = {"works": [self.work], "home": self.work["id"]}

    def test_preview_preserves_site_and_escapes_artwork_text(self):
        image_url = lambda key: f"/studio/media/{key}"
        gallery = publish.render_page(ROOT, "paintings.html", self.snapshot, image_url)
        self.assertIn('class="nav-link active">Paintings', gallery)
        self.assertEqual(gallery.count('class="gallery-item"'), 1)
        self.assertIn('src="/studio/media/private-image-key" alt="Two &quot;figures&quot;"', gallery)
        self.assertIn('Two &lt;figures&gt;', gallery)
        self.assertIn('Ink &amp; paper', gallery)
        home = publish.render_page(ROOT, "index.html", self.snapshot, image_url)
        self.assertIn('class="hero"', home)
        self.assertIn('alt="Two &quot;figures&quot;"', home)
        with self.assertRaises(ValueError):
            publish.render_page(ROOT, "../.git/config", self.snapshot, image_url)
        for page in ("drawings.html", "bio.html", "cv.html", "contact.html"):
            self.assertEqual(publish.render_page(ROOT, page, self.snapshot, image_url),
                             (ROOT / page).read_text(encoding="utf-8"))

    def test_page_blocks_gallery_placeholders_and_current_contact(self):
        snapshot = {
            **self.snapshot, "homeCaption": "Installation <view>", "homeAlt": "Artist & light",
            "galleries": {"drawings": [{**self.work, "id": "placeholder-drawings-1"}]},
            "bio": "A short biography.\n\nSecond <paragraph>.",
            "cv": [{"title": "Education", "entries": [{"year": "2020", "description": "A & B"}]}],
            "contact": [{"label": "Gallery", "url": "https://example.org"},
                        {"label": "Instagram", "url": "https://www.instagram.com/newhandle"},
                        {"label": "Invalid archival address", "url": "javascript:example"}],
            "extras": {"bio": [
                {"type": "heading", "position": "before", "text": "A studio <view>"},
                {"type": "image", "position": "after", "id": "detail", "alt": "Detail", "caption": "Side & face"},
                {"type": "text", "position": "after", "text": "Closing words"},
                {"type": "link", "position": "after", "text": "See & hear", "url": "https://example.org/film"},
                {"type": "link", "position": "after", "text": "Unlinked", "url": ""},
            ]},
        }
        image_url = lambda key: f"/studio/media/{key}"
        drawings = publish.render_page(ROOT, "drawings.html", snapshot, image_url)
        self.assertIn('src="placeholder.svg"', drawings)
        self.assertIn('instagram.com/newhandle', drawings)
        self.assertNotIn('instagram.com/davejaros', drawings)
        contact = publish.render_page(ROOT, "contact.html", snapshot, image_url)
        self.assertNotIn("javascript:", contact)
        self.assertIn("Invalid archival address", contact)
        bio = publish.render_page(ROOT, "bio.html", snapshot, image_url)
        self.assertLess(bio.index('A studio &lt;view&gt;'), bio.index("A short biography."))
        self.assertLess(bio.index('Second &lt;paragraph&gt;.'), bio.index('src="/studio/media/detail"'))
        self.assertLess(bio.index("Side &amp; face"), bio.index("Closing words"))
        self.assertIn('href="https://example.org/film" target="_blank" rel="noopener">See &amp; hear</a>', bio)
        self.assertIn('<span>Unlinked</span>', bio)
        self.assertEqual(publish._render(bio, "bio.html", snapshot, image_url), bio)
        cv = publish.render_page(ROOT, "cv.html", snapshot, image_url)
        self.assertIn('class="cv-year">2020', cv)
        self.assertIn('class="cv-desc">A &amp; B', cv)
        home = publish.render_page(ROOT, "index.html", snapshot, image_url)
        self.assertIn('class="home-caption">Installation &lt;view&gt;', home)
        self.assertIn('alt="Artist &amp; light"', home)
        removed = publish._render(home, "index.html", {**snapshot, "contact": []}, image_url)
        self.assertNotIn("instagram.com", removed)
        self.assertIn('instagram.com/newhandle', publish._render(removed, "index.html", snapshot, image_url))

    def test_atomic_publish_preserves_remote_shell_and_retries_after_lost_reply(self):
        with TemporaryDirectory() as tmp:
            web_photo = Path(tmp) / "web.jpg"
            web_photo.write_bytes(b"sanitized web file")
            store = Mock()
            store.asset_path.return_value = web_photo
            digest = publish._blob_id(web_photo.read_bytes())
            web_path = f"images/studio/{digest}.jpg"
            old_digest = "a" * 40
            old_path = f"images/studio/{old_digest}.jpg"
            template = "<nav>Remote change</nav><main>old</main>"
            encoded_template = base64.b64encode(template.encode()).decode()
            files = {**dict.fromkeys(publish.PAGES, "template"), "unrelated.txt": "unrelated",
                     old_path: old_digest, "images/studio/notes.jpg": "custom", web_path: digest}
            github = Mock(branch="main")
            github.head.side_effect = ["old-head", "new-head"]
            writes = []

            def request(method, path, payload=None):
                if (method, path) == ("GET", "commits/old-head"):
                    return {"tree": {"sha": "old-tree"}}
                if (method, path) == ("GET", "trees/old-tree?recursive=1"):
                    return {"truncated": False, "tree": [
                        {"type": "blob", "path": key, "sha": value} for key, value in files.items()
                    ]}
                if (method, path) == ("GET", "blobs/template"):
                    return {"content": encoded_template}
                writes.append((method, path, payload))
                if (method, path) == ("POST", "trees"):
                    return {"sha": "new-tree"}
                if (method, path) == ("POST", "commits"):
                    return {"sha": "new-head"}
                if (method, path) == ("PATCH", "refs/heads/main"):
                    raise publish.PublishError("Connection interrupted.")
                self.fail(f"Unexpected API request {method} {path}")

            github.request.side_effect = request
            with patch.object(publish, "_GitHub", return_value=github):
                result = publish.publish_github(ROOT, store, self.snapshot, 2)
            self.assertEqual(result, "new-head")
            self.assertEqual(len(writes), 3)
            tree_payload = writes[0][2]
            self.assertEqual(tree_payload["base_tree"], "old-tree")
            changed = {entry["path"]: entry for entry in tree_payload["tree"]}
            self.assertEqual(set(changed), {"index.html", "paintings.html", old_path})
            self.assertIn("Remote change", changed["index.html"]["content"])
            self.assertIn(web_path, changed["paintings.html"]["content"])
            self.assertNotIn(self.work["id"], changed["paintings.html"]["content"])
            self.assertIsNone(changed[old_path]["sha"])
            self.assertEqual(writes[1][2]["parents"], ["old-head"])
            self.assertEqual(writes[2][2], {"sha": "new-head", "force": False})

            github.head.side_effect = ["old-head", "other-head"]
            with patch.object(publish, "_GitHub", return_value=github):
                with self.assertRaises(publish.PublishError):
                    publish.publish_github(ROOT, store, self.snapshot, 2)

    def test_publishing_requires_explicit_server_configuration(self):
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaises(publish.PublishError):
                publish._GitHub()

    def test_all_pages_and_only_the_selected_assets_publish_together(self):
        with TemporaryDirectory() as tmp:
            private_dir = Path(tmp)
            photos = ("front", "detail", "drawing")
            for key in (*photos, "unreleased"):
                (private_dir / key).write_bytes(("web copy of " + key).encode())
            store = Mock()
            store.asset_path.side_effect = lambda key: private_dir / key
            snapshot = {
                "works": [{**self.work, "id": "front"}], "home": "front", "homeAlt": "Featured",
                "homeCaption": "View", "bio": "New bio", "cv": [],
                "contact": [{"label": "IG", "url": "https://instagram.com/test"}],
                "galleries": {
                    "sculptures": [], "projects": [], "multimedia": [],
                    "drawings": [{**self.work, "id": "placeholder-drawings-1"}, {**self.work, "id": "drawing"}],
                },
                "extras": {"projects": [{"type": "image", "position": "after", "id": "detail",
                                          "alt": "Detail", "caption": "Uncropped"}]},
            }
            # Start from the existing static site and exercise a second, identical
            # send. A timed-out response at the application boundary must not create
            # a new public commit on retry.
            css = "/* A separate layout edit */\n"
            # Small public originals keep the test independent of the checked-in photo library.
            existing = {page: re.sub(rb'src="images/[^"]+"', b'src="images/example.jpg"',
                                     (ROOT / page).read_bytes()) for page in publish.PAGES}
            with BytesIO() as photo:
                Image.new("RGB", (4, 4), "blue").save(photo, format="JPEG")
                existing["images/example.jpg"] = photo.getvalue()
            existing["style.css"] = css.encode()
            blobs = {publish._blob_id(data): data for data in existing.values()}
            files = {path: publish._blob_id(data) for path, data in existing.items()}
            trees = []
            github = Mock(branch="main")
            github.head.return_value = "b" * 40

            def request(method, path, payload=None):
                if path.startswith("commits/") and method == "GET":
                    return {"tree": {"sha": "tree"}}
                if path.startswith("trees/") and method == "GET":
                    return {"truncated": False, "tree": [
                        {"type": "blob", "path": path, "sha": digest} for path, digest in files.items()
                    ]}
                if path.startswith("blobs/") and method == "GET":
                    return {"content": base64.b64encode(blobs[path.split("/")[1]]).decode("ascii")}
                if path == "blobs" and method == "POST":
                    data = base64.b64decode(payload["content"])
                    digest = publish._blob_id(data)
                    blobs[digest] = data
                    return {"sha": digest}
                if path == "trees" and method == "POST":
                    trees.append(payload["tree"])
                    return {"sha": "new-tree"}
                if path == "commits" and method == "POST":
                    return {"sha": "published"}
                if path == "refs/heads/main" and method == "PATCH":
                    self.assertIs(payload["force"], False)
                    for change in trees[-1]:
                        if "content" in change:
                            data = change["content"].encode()
                            digest = publish._blob_id(data)
                            blobs[digest] = data
                        else:
                            digest = change["sha"]
                        if digest is None:
                            del files[change["path"]]
                        else:
                            files[change["path"]] = digest
                    github.head.return_value = "published"
                    return {}
                self.fail(f"Unexpected API request {method} {path}")

            github.request.side_effect = request
            with patch.object(publish, "_GitHub", return_value=github):
                self.assertEqual(publish.publish_github(ROOT, store, snapshot, 2), "published")
                self.assertEqual(publish.publish_github(ROOT, store, snapshot, 2), "published")
            self.assertEqual(len(trees), 1)
            expected_photos = {f"images/studio/{publish._blob_id((private_dir / key).read_bytes())}.jpg"
                               for key in photos}
            manifest = json.loads(blobs[files[publish.MANIFEST]])
            original_photos = {f"images/studio/{sha}.jpg" for sha in manifest["original"]["assets"].values()}
            self.assertEqual({entry["path"] for entry in trees[0]}, set(publish.PAGES) | expected_photos | original_photos | {"style.css", publish.MANIFEST})
            self.assertEqual(set(manifest["assets"]), set(photos))
            self.assertEqual(manifest["baselineParent"], "b" * 40)
            self.assertEqual(manifest["version"], 2)
            self.assertIn(css.encode(), blobs[files["style.css"]])
            self.assertIn(b"placeholder.svg", blobs[files["drawings.html"]])
            self.assertNotIn("unreleased", [call.args[0] for call in store.asset_path.call_args_list])

            # A gallery-only edit must update an older managed stylesheet on a
            # portfolio with no extra blocks and no homepage caption.
            snapshot = {**snapshot, "homeCaption": "", "extras": {Path(page).stem: [] for page in publish.PAGES}}
            with patch.object(publish, "_GitHub", return_value=github):
                publish.publish_github(ROOT, store, snapshot, 3)
                before = b"body { color: #343434; }\n\n"
                after = b"\nfooter { padding: 1em; }\n"
                stale = before + b"/* Studio page additions */\n/* old rules */\n/* End Studio page additions */" + after
                files["style.css"] = publish._blob_id(stale)
                blobs[files["style.css"]] = stale
                snapshot["works"] = [{**snapshot["works"][0], "caption": "A longer gallery caption."}]
                publish.publish_github(ROOT, store, snapshot, 4)
            self.assertEqual({entry["path"] for entry in trees[-1]}, {"paintings.html", "style.css", publish.MANIFEST})
            updated_css = blobs[files["style.css"]]
            self.assertTrue(updated_css.startswith(before) and updated_css.endswith(after))
            self.assertNotIn(b"old rules", updated_css)
            self.assertIn(b".gallery-caption", updated_css)
            self.assertIn(b"overflow-wrap: anywhere", updated_css)
            self.assertRegex(updated_css, rb"\.gallery-caption \.artwork-caption\s*\{[^}]*white-space: pre-line")

            with patch.object(publish, "_GitHub", return_value=github):
                with self.assertRaisesRegex(publish.PublishError, "has changed"):
                    publish.publish_github(ROOT, store, {**snapshot, "bio": "Stale version"}, 4)
                edited_page = blobs[files["bio.html"]].replace(b"New bio", b"Edited outside Studio")
                files["bio.html"] = publish._blob_id(edited_page)
                blobs[files["bio.html"]] = edited_page
                with self.assertRaisesRegex(publish.PublishError, "outside Studio"):
                    publish.publish_github(ROOT, store, {**snapshot, "bio": "New version"}, 5)
