import base64
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from PIL import Image

from studio import github_history, publish
from studio.store import Store, public_asset_ids


class GitRepository:
    branch = "main"
    date = "2026-01-02T12:00:00Z"

    def __init__(self, files):
        self.blobs, self.trees, self.commits = {}, {}, {}
        self.tip = self.commit(self.tree({path: self.blob(data) for path, data in files.items()}), [])

    def blob(self, data):
        sha = publish._blob_id(data)
        self.blobs[sha] = data
        return sha

    def tree(self, files):
        sha = publish._blob_id(json.dumps(files, sort_keys=True).encode())
        self.trees[sha] = files
        return sha

    def commit(self, tree, parents):
        sha = publish._blob_id((tree + "".join(parents)).encode())
        self.commits[sha] = {"tree": {"sha": tree}, "parents": [{"sha": p} for p in parents],
                             "committer": {"date": self.date}}
        return sha

    def head(self):
        return self.tip

    def files(self, ref):
        return self.trees[self.commits[ref]["tree"]["sha"]]

    def repo_request(self, method, path):
        assert method == "GET" and path.startswith(f"commits?sha={self.tip}&path={publish.MANIFEST}&")
        entries, ref = [], self.tip
        while self.commits[ref]["parents"]:
            commit = self.commits[ref]
            parent = commit["parents"][0]["sha"]
            if self.files(ref).get(publish.MANIFEST) != self.files(parent).get(publish.MANIFEST):
                entries.append({"sha": ref, "commit": commit, "parents": commit["parents"]})
            ref = parent
        return entries

    def request(self, method, path, payload=None):
        if method == "GET":
            kind, sha = path.split("/")
            if kind == "blobs":
                return {"content": base64.b64encode(self.blobs[sha]).decode()}
            if kind == "commits":
                return self.commits[sha]
            if kind == "trees":
                files = self.trees[sha.split("?")[0]]
                return {"truncated": False, "tree": [
                    {"type": "blob", "path": p, "sha": s} for p, s in files.items()]}
        if method == "POST" and path == "blobs":
            return {"sha": self.blob(base64.b64decode(payload["content"]))}
        if method == "POST" and path == "trees":
            files = self.trees[payload["base_tree"]].copy()
            for item in payload["tree"]:
                if "content" in item:
                    files[item["path"]] = self.blob(item["content"].encode())
                elif item["sha"] is None:
                    del files[item["path"]]
                else:
                    files[item["path"]] = item["sha"]
            return {"sha": self.tree(files)}
        if method == "POST" and path == "commits":
            return {"sha": self.commit(payload["tree"], payload["parents"])}
        if method == "PATCH" and path == "refs/heads/main":
            assert not payload["force"] and self.commits[payload["sha"]]["parents"] == [{"sha": self.tip}]
            self.tip = payload["sha"]
            return {}
        raise AssertionError((method, path))


class GitHubHistoryTests(TestCase):
    def test_cold_checkout_recovers_original_and_published_edition_then_restores(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp) / "site"
            (site / "images").mkdir(parents=True)
            with BytesIO() as image:
                exif = Image.Exif()
                exif[272] = "private camera model"
                Image.new("RGB", (6, 4), "blue").save(image, "JPEG", exif=exif)
                photo = image.getvalue()
            files = dict.fromkeys(publish.PAGES, b"<main></main>")
            files.update({"index.html": b'<main><img src="images/home.jpg" alt="Artist"></main>',
                          "images/home.jpg": photo, "style.css": b"/* Studio page additions */\n/* End Studio page additions */"})
            for name, data in files.items():
                (site / name).write_bytes(data)
            git = GitRepository(files)
            with patch.object(publish, "_GitHub", return_value=git):
                studio = Store(Path(tmp) / "studio", site)
                initial = publish.sync_published_history(studio)
                original = studio.version(1)
                new = studio.upload(photo, "unpublished-filename.jpg", studio.state()["revision"])
                private = studio.upload(photo, "unpublished-only.jpg", new["revision"])
                draft = private["draft"]
                unselected = draft["works"].pop()["id"]
                draft["home"] = draft["works"][0]["id"]
                new = studio.save(draft, private["revision"])
                with self.assertRaisesRegex(publish.PublishError, "changed since Studio opened"):
                    publish.publish_github(site, studio, new["draft"], 2, expected_head="1" * 40)
                studio.publish(new["revision"], lambda snap, v: publish.publish_github(site, studio, snap, v, initial))
                new_head = git.head()
                self.assertNotEqual(new_head, initial)
                manifest = git.blobs[git.files(new_head)[publish.MANIFEST]]
                self.assertNotIn(unselected.encode(), manifest)
                self.assertNotIn(b"unpublished-filename", manifest)
                self.assertNotIn(b"private camera", manifest)
                # A later deployment can start at the edited site, without
                # the prior database, private uploads or cached image files.
                for name, sha in git.files(new_head).items():
                    path = site / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(git.blobs[sha])
                cold = Store(Path(tmp) / "cold", site)
                with patch.object(github_history, "read_baseline", side_effect=AssertionError("re-encoded archive")):
                    self.assertEqual(publish.sync_published_history(cold), new_head)
                self.assertEqual(cold.version(1), original)
                self.assertEqual(cold.version(2), studio.version(2))
                for asset in set(public_asset_ids(original) + public_asset_ids(studio.version(2))):
                    data = cold.asset_path(asset).read_bytes()
                    self.assertEqual(data, studio.asset_path(asset).read_bytes())
                    self.assertNotIn(b"private camera", data)
                restored = cold.restore(1, cold.state()["revision"])
                self.assertEqual(git.head(), new_head)
                cold.publish(restored["revision"], lambda snap, v: publish.publish_github(site, cold, snap, v, new_head))
                self.assertNotEqual(publish.sync_published_history(cold, new_head), new_head)
                self.assertEqual(cold.state()["versions"][0]["label"], "Restored version 1")
                self.assertEqual(cold.version(3), original)

    def test_pagination_uses_the_same_commit_for_every_page(self):
        git = Mock()
        git.repo_request.side_effect = [list(range(100)), [100]]
        head = "f" * 40
        self.assertEqual(list(github_history._changes(git, head)), list(range(101)))
        self.assertEqual([c.args[1] for c in git.repo_request.call_args_list],
                         [f"commits?sha={head}&path={publish.MANIFEST}&per_page=100&page={p}" for p in (1, 2)])
