from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from hashlib import sha1
from io import BytesIO
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from PIL import Image

from studio.store import Store, StudioError, public_asset_ids


def sample_photo():
    output = BytesIO()
    exif = Image.Exif()
    exif[274] = 6
    exif[272] = "private camera model"
    Image.new("RGB", (20, 10), "tomato").save(output, "JPEG", exif=exif)
    return output.getvalue()


class PortfolioStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.site = Path(self.temp.name, "site")
        self.site.mkdir()
        self.source = sample_photo()
        (self.site / "test.jpg").write_bytes(self.source)
        (self.site / "home.jpg").write_bytes(self.source)
        (self.site / "index.html").write_text('<main><img src="home.jpg"></main>')
        (self.site / "paintings.html").write_text(
            '<main><div class="gallery-item"><img src="test.jpg" alt="The painting">'
            '<span class="title">My painting</span><span class="year">2024</span>'
            '<p class="artwork-caption">First exhibited in 2024.</p></div></main>'
        )
        self.data = Path(self.temp.name, "private")
        self.store = Store(self.data, self.site)

    def test_draft_upload_is_private_rendered_and_untitled(self):
        state = self.store.upload(self.source, "personal address.jpg", 1)
        new_work = state["draft"]["works"][-1]
        self.assertEqual(new_work["title"], "Untitled")
        self.assertNotIn(new_work, self.store.version()["works"])
        rendered = self.store.asset_path(new_work["id"])
        with Image.open(rendered) as image:
            self.assertEqual(image.size, (10, 20))
            self.assertFalse(image.getexif())
        self.assertNotIn(b"private camera model", rendered.read_bytes())
        rendered.unlink()
        self.assertTrue(self.store.asset_path(new_work["id"]).is_file())
        self.assertEqual(state["draft"]["works"][0]["caption"], "First exhibited in 2024.")
        self.assertTrue(state["dirty"])
        self.assertEqual(state["summary"], "1 artwork added")
        self.assertEqual(Store(self.data, self.site).state(), state)

    def test_restore_is_private_until_republished_and_survives_undo(self):
        initial = self.store.version(1)
        state = self.store.upload(self.source, "new.jpg", 1)
        draft = state["draft"]
        draft["works"].reverse()
        draft["works"][0].update(title="New photo", caption="New caption", year="2025")
        draft["home"] = draft["works"][0]["id"]
        state = self.store.save(draft, state["revision"])
        self.assertEqual(self.store.version(), initial)

        def failed_publish(snapshot, version):
            raise RuntimeError("temporary publishing outage")

        with self.assertRaises(RuntimeError):
            self.store.publish(state["revision"], failed_publish)
        self.assertEqual(self.store.state(), state)
        callbacks = []

        def publish(snapshot, version):
            callbacks.append((version, self.store.asset_path(snapshot["home"]).is_file()))

        state = self.store.publish(state["revision"], publish)
        self.assertEqual(callbacks, [(2, True)])
        self.assertEqual(self.store.version(), draft)
        self.assertFalse(state["dirty"])
        self.assertEqual(state["summary"], "")
        self.assertEqual(state["versions"][0]["count"], 2)
        self.assertEqual(state["versions"][0]["covers"], [work["id"] for work in draft["works"]])
        self.assertEqual(state["versions"][1]["label"], "Original portfolio")
        self.assertEqual(state["versions"][1]["covers"], [initial["works"][0]["id"]])
        self.assertEqual(self.store.publish(state["revision"], publish), state)
        self.assertEqual(len(callbacks), 1)
        state = self.store.restore(1, state["revision"])
        self.assertTrue(state["dirty"])
        self.assertEqual(state["draft"], initial)
        self.assertEqual(self.store.version(), draft)
        state = self.store.publish(state["revision"])
        self.assertEqual([v["id"] for v in state["versions"]], [3, 2, 1])
        self.assertEqual(state["versions"][0]["label"], "Restored version 1")
        self.assertEqual(state["versions"][0]["covers"], state["versions"][-1]["covers"])
        self.assertEqual(self.store.version(), initial)
        self.assertEqual(self.store.version(2), draft)

    def test_history_limits_covers_to_two_and_handles_empty_galleries(self):
        state = self.store.upload(self.source, "second.jpg", 1)
        state = self.store.upload(self.source, "third.jpg", state["revision"])
        state = self.store.publish(state["revision"])
        head = state["versions"][0]
        self.assertEqual(head["count"], 3)
        self.assertEqual(head["covers"], [work["id"] for work in state["draft"]["works"][:2]])
        state = self.store.save({"works": [], "home": state["originalHome"]}, state["revision"])
        self.assertEqual(state["summary"], "3 artworks removed")
        state = self.store.publish(state["revision"])
        self.assertEqual(state["versions"][0]["count"], 0)
        self.assertEqual(state["versions"][0]["covers"], [])

    def test_invalid_input_cannot_corrupt_or_overwrite_a_draft(self):
        with self.assertRaises(StudioError):
            self.store.upload(b"This is not an image", "example.jpg", 1)
        state = self.store.state()
        for item in (
            {"works": [], "home": [["invalid"]]},
            {"works": state["draft"]["works"] * 2, "home": state["originalHome"]},
            {"works": [{"id": "unknown"}], "home": state["originalHome"]},
        ):
            with self.assertRaises(StudioError):
                self.store.save(item, 1)
        with self.assertRaises(StudioError):
            self.store.asset_path("../home.jpg")
        self.assertEqual(state, self.store.state())

    def test_concurrent_edits_cannot_overwrite_each_other(self):
        def change_title(title):
            draft = self.store.version(1)
            draft["works"][0]["title"] = title
            try:
                self.store.save(draft, 1)
                return 200
            except StudioError as exc:
                return exc.status

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(change_title, ["First choice", "Second choice"]))
        self.assertCountEqual(results, [200, 409])
        self.assertEqual(self.store.state()["revision"], 2)

    def test_complete_pages_are_seeded_preserved_and_restored(self):
        (self.site / "drawings.html").write_text(
            '<main><div class="gallery-item"><img src="placeholder.svg"><span class="title">Study</span>'
            '<span class="year">2025</span></div></main>')
        (self.site / "bio.html").write_text(
            '<main><section data-studio-block="heading" data-position="before"><h2>Early work</h2></section>'
            '<div class="bio-content"><p>First paragraph.</p><p>Second paragraph.</p></div></main>')
        (self.site / "cv.html").write_text(
            '<main><div class="cv-section"><h2 class="cv-section-title">Shows</h2>'
            '<div class="cv-entry"><span class="cv-year">1987</span>'
            '<span class="cv-desc">Student show</span></div></div></main>')
        (self.site / "contact.html").write_text(
            '<main><div class="contact-content"><a href="mailto:artist@example.org">Email</a>'
            '<span>Gallery inquiries</span></div></main>')
        store = Store(self.data / "expanded", self.site)
        baseline = store.version()
        self.assertEqual(baseline["galleries"]["drawings"][0]["id"], "placeholder-drawings-1")
        self.assertEqual(baseline["extras"]["bio"][0]["text"], "Early work")
        self.assertEqual(baseline["bio"], "First paragraph.\n\nSecond paragraph.")
        self.assertEqual(baseline["cv"][0]["entries"][0], {"description": "Student show", "year": "1987"})
        self.assertEqual(baseline["contact"][1], {"label": "Gallery inquiries", "url": ""})
        drawing = store.upload(self.source, "test.jpeg", 1, section="drawings", replace="placeholder-drawings-1")
        work = drawing["draft"]["galleries"]["drawings"][0]
        self.assertEqual(work["title"], "Study")
        self.assertEqual(work["year"], "2025")
        self.assertIn("Drawings", drawing["summary"])
        self.assertNotIn(work["id"], public_asset_ids(baseline))

        updated = store.save({"works": [], "home": work["id"], "homeAlt": "A study.", "homeCaption": "Studio."},
                             drawing["revision"])
        updated = store.upload(self.source, "replacement.png", updated["revision"], "drawings", replace=work["id"])
        featured = updated["draft"]["home"]
        self.assertEqual(featured, updated["draft"]["galleries"]["drawings"][0]["id"])
        self.assertNotEqual(featured, work["id"])
        self.assertEqual(updated["draft"]["bio"], baseline["bio"])
        self.assertEqual(updated["draft"]["galleries"]["drawings"][0]["title"], "Study")
        self.assertEqual(updated["draft"]["homeCaption"], "Studio.")

        updated = store.upload(self.source, "block.png", updated["revision"], "bio", extra=True)
        block = updated["draft"]["extras"]["bio"][-1]
        block.update(alt="Painted face", caption="Detail", position="before")
        old_block_id = block["id"]
        updated = store.save(updated["draft"], updated["revision"])
        updated = store.upload(self.source, "block2.png", updated["revision"], "bio", replace=old_block_id, extra=True)
        new_block = updated["draft"]["extras"]["bio"][-1]
        self.assertEqual(new_block, {**block, "id": new_block["id"]})
        self.assertNotEqual(new_block["id"], old_block_id)
        updated = store.upload(self.source, "new home.png", updated["revision"], "index")
        self.assertEqual((updated["draft"]["homeAlt"], updated["draft"]["homeCaption"]), ("", ""))
        self.assertEqual(updated["draft"]["works"], [])
        published = store.publish(updated["revision"])
        self.assertEqual(set(public_asset_ids(store.version())), {featured, updated["draft"]["home"], new_block["id"]})
        self.assertEqual(published["versions"][0]["count"], 1)
        self.assertEqual(published["versions"][0]["covers"], [featured])
        restored = store.restore(1, published["revision"])
        self.assertEqual(restored["draft"], baseline)
        store.publish(restored["revision"])
        self.assertEqual(store.version(2), updated["draft"])
        self.assertEqual(store.version(), baseline)

    def test_legacy_database_upgrade_preserves_live_draft_and_history(self):
        initial = self.store.version()
        changed = self.store.upload(self.source, "new.jpg", 1)
        published = self.store.publish(changed["revision"])
        (self.site / "bio.html").write_text("<main><div class='bio-content'><p>Imported from site.</p></div></main>")
        # Model both the old workspace and its full published history before the schema extension.
        def legacy(snapshot):
            return json.dumps({key: snapshot[key] for key in ("works", "home")})

        with closing(sqlite3.connect(self.store.database)) as db, db:
            db.execute("PRAGMA user_version=0")
            db.execute("UPDATE versions SET snapshot=? WHERE id=1", (legacy(initial),))
            db.execute("UPDATE versions SET snapshot=? WHERE id=2", (legacy(published["draft"]),))
            db.execute("UPDATE workspace SET draft=?", (legacy(initial),))
        upgraded = Store(self.data, self.site)
        state = upgraded.state()
        self.assertTrue(state["dirty"])
        self.assertEqual(state["revision"], published["revision"])
        self.assertEqual(state["draft"]["bio"], "Imported from site.")
        self.assertEqual(upgraded.version(2)["works"], published["draft"]["works"])
        self.assertEqual(upgraded.version(1), state["draft"])
        restored = upgraded.publish(state["revision"])
        self.assertEqual(restored["versions"][0]["label"], "Restored version 1")
        self.assertFalse(Store(self.data, self.site).state()["dirty"])

    def published_history(self):
        photo = BytesIO()
        Image.new("RGB", (30, 20), "navy").save(photo, "PNG")
        state = self.store.upload(photo.getvalue(), "draft filename.png", 1)
        new_id = state["draft"]["works"][-1]["id"]
        state = self.store.save({"home": new_id, "homeCaption": "At the studio"}, state["revision"])
        state = self.store.publish(state["revision"])
        state = self.store.restore(1, state["revision"])
        self.store.publish(state["revision"])
        records, blobs = [], {}
        for version in reversed(self.store.state()["versions"]):
            snapshot = self.store.version(version["id"])
            assets = {}
            for asset in public_asset_ids(snapshot):
                jpeg = self.store.asset_path(asset).read_bytes()
                sha = sha1(f"blob {len(jpeg)}\0".encode() + jpeg, usedforsecurity=False).hexdigest()
                assets[asset] = sha
                blobs[sha] = jpeg
            records.append({**version, "snapshot": snapshot, "assets": assets})
        return records, blobs

    def test_fresh_studio_recovers_original_and_published_editions_and_exact_photos(self):
        records, blobs = self.published_history()
        # A deployment after publishing seeds the database from different public HTML.
        (self.site / "index.html").write_text('<main><img src="test.jpg"></main>')
        cold_dir = self.data / "cold"
        cold = Store(cold_dir, self.site)
        self.assertNotEqual(cold.state()["originalHome"], records[0]["snapshot"]["home"])
        requests = []

        def fetch(sha):
            requests.append(sha)
            return blobs[sha]

        state = cold.import_publications(records, fetch)
        self.assertFalse(state["dirty"])
        self.assertEqual(state["originalHome"], records[0]["snapshot"]["home"])
        self.assertEqual(state["versions"], self.store.state()["versions"])
        self.assertEqual(state["draft"], records[-1]["snapshot"])
        self.assertEqual(state["live"], 3)
        self.assertEqual(len(requests), 1)  # The initial JPEG is already in the checkout.
        self.assertEqual(cold.import_publications(records, self.fail), state)
        for record in records:
            self.assertEqual(cold.version(record["id"]), record["snapshot"])
            for asset, sha in record["assets"].items():
                self.assertEqual(cold.asset_path(asset).read_bytes(), blobs[sha])

        photo = records[1]["snapshot"]["home"]
        cold.asset_path(photo).unlink()
        cold = Store(cold_dir, self.site)
        self.assertEqual(cold.asset_path(photo).read_bytes(), self.store.asset_path(photo).read_bytes())
        restored = cold.restore(2, state["revision"])
        self.assertEqual(cold.version(), records[2]["snapshot"])
        next_state = cold.publish(restored["revision"])
        self.assertEqual(next_state["live"], 4)
        self.assertEqual(next_state["versions"][0]["label"], "Restored version 2")
        self.assertEqual(cold.version(), records[1]["snapshot"])

    def test_failed_import_is_retryable_and_preserves_local_private_work(self):
        records, blobs = self.published_history()
        cold = Store(self.data / "cold", self.site)
        private = cold.upload(self.source, "unpublished.jpg", 1)
        with self.assertRaises(StudioError):
            cold.import_publications(records, lambda sha: b"wrong bytes")
        tagged = deepcopy(records)
        photo = tagged[1]["snapshot"]["home"]
        tagged[1]["assets"][photo] = sha1(f"blob {len(self.source)}\0".encode() + self.source).hexdigest()
        with self.assertRaises(StudioError):
            cold.import_publications(tagged, lambda sha: self.source)
        self.assertEqual(cold.state(), private)
        with self.assertRaises(StudioError):
            cold.asset_path(records[1]["snapshot"]["home"])
        synced = cold.import_publications(records, blobs.__getitem__)
        self.assertEqual(synced["draft"], private["draft"])
        self.assertTrue(synced["dirty"])
        self.assertEqual(synced["live"], 3)
        self.assertEqual(cold.version(), records[-1]["snapshot"])

        different = deepcopy(records)
        different[1]["snapshot"]["homeCaption"] = "A conflicting version."
        for invalid in (different, records[:-1], [records[0], records[2]], []):
            with self.assertRaises(StudioError) as error:
                cold.import_publications(invalid, self.fail)
            self.assertEqual(error.exception.status, 409)
            self.assertEqual(cold.state(), synced)

    def test_link_blocks_and_invalid_input_do_not_discard_existing_fields(self):
        links = [{"text": "Watch", "type": "link", "url": "https://example.org/movie", "position": "after"}]
        state = self.store.save({"extras": {"multimedia": links}}, 1)
        self.assertEqual(state["draft"]["extras"]["multimedia"], links)
        self.assertIn("Multimedia", state["summary"])
        state = self.store.save({"works": [], "home": state["draft"]["home"]}, state["revision"])
        self.assertEqual(links, state["draft"]["extras"]["multimedia"])
        for invalid in (
            {"contact": [{"label": "No", "url": "javascript:foo"}]},
            {"contact": [{"label": "No", "url": "https://[bad"}]},
            {"extras": {"multimedia": [{**links[0], "url": "data:text/plain,example"}]}},
            {"extras": {"bio": [{"type": "image", "id": "placeholder-drawings-1", "position": "after"}]}},
            {"extras": {"bio": [{"type": [], "position": "before"}]}}, {"galleries": []},
            {"extras": {"missing": []}}, {"cv": [{}]}, {"bio": None},
        ):
            with self.subTest(payload=invalid):
                with self.assertRaises(StudioError):
                    self.store.save(invalid, state["revision"])
                self.assertEqual(self.store.state(), state)
