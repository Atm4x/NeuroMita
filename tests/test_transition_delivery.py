"""Offline release checks. No token, remote Git operations or application startup."""
import io
import hashlib
import json
import itertools
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "src"))
import transition_release as delivery
from services.release_catalog import build_release_manifest, parse_release_manifest
from utils.release_assets import find_latest_python_full, find_latest_unity_asset, parse_release


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        plan = delivery.config()
        self.expected = {k: plan["pins"][k] for k in ("Rust", "Unity")}
        self.expected["Python"] = dict(sha256="0" * 64, size=1, url=delivery.url("Python"))
        self.files = [
            dict(name=delivery.asset(k), browser_download_url=pin["url"], state="uploaded",
                 size=pin["size"], digest="sha256:" + pin["sha256"])
            for k, pin in self.expected.items()
        ]
        self.item = dict(tag_name=delivery.tag(), name="NeuroMita " + delivery.tag(),
                         draft=True, prerelease=False, assets=self.files)

    def test_all_orders_and_published_catalog(self):
        for order in itertools.permutations(self.files):
            item = dict(self.item, assets=list(order))
            delivery.check_assets(item, self.expected)
            item.update(draft=False, published_at="2026-01-01T00:00:00Z")
            manifest = build_release_manifest(delivery.REPO, [item], stable_tag=delivery.tag())
            self.assertEqual(manifest["channels"]["stable"], delivery.python_tag())
            entries = parse_release_manifest(manifest, expected_repository=delivery.REPO)
            releases = [parse_release(e) for e in entries]
            for kind, pick in (("Unity", find_latest_unity_asset), ("Python", find_latest_python_full)):
                self.assertEqual(pick(releases, "stable")[1].url, delivery.url(kind))

    def test_public_downloads_and_corruption(self):
        class Download(io.BytesIO):
            def geturl(self):
                return "https://example.org/asset"

        data = {}
        for file in self.files:
            payload = file["name"].encode()
            file.update(size=len(payload), digest="sha256:" + hashlib.sha256(payload).hexdigest())
            data[file["browser_download_url"]] = payload
        expected = {kind: dict(url=delivery.url(kind), size=len(data[delivery.url(kind)]),
                              sha256=hashlib.sha256(data[delivery.url(kind)]).hexdigest())
                    for kind in delivery.PARTS}
        self.item.update(draft=False, published_at="2026-01-01T00:00:00Z")
        manifest = build_release_manifest(delivery.REPO, [self.item], stable_tag=delivery.tag())
        self.files.append(dict(name="releases-manifest.json"))
        def fetch(url, timeout):
            if url.endswith("/releases-manifest.json"):
                return Download(json.dumps(manifest).encode())
            return Download(data[url])

        with patch.object(delivery, "local", return_value=expected), \
                patch.object(delivery, "public_release", return_value=self.item), \
                patch("urllib.request.urlopen", side_effect=fetch):
            delivery.verify_public(ROOT)
            data[delivery.url("Rust")] = b"x"
            with self.assertRaisesRegex(ValueError, "Public download mismatch"):
                delivery.verify_public(ROOT)

    def test_incomplete_duplicate_and_unexpected(self):
        for assets in (self.files[:-1], self.files + self.files[:1],
                       self.files + [dict(name="profile.zip")]):
            with self.assertRaises(ValueError):
                delivery.check_assets(dict(self.item, assets=assets), self.expected)

    def test_unfinished_and_changed_attachments(self):
        for field in ("size", "digest", "state"):
            for file in self.files:
                with patch.dict(file, {field: None}), self.assertRaises(ValueError):
                    delivery.check_assets(self.item, self.expected)

    def test_wrong_published_url(self):
        self.item.update(draft=False)
        self.files[0]["browser_download_url"] += ".bak"
        with self.assertRaises(ValueError):
            delivery.check_assets(self.item, self.expected)

    def test_private_files_rejected(self):
        for path in ("Settings/settings.json", "Histories/world.db", "../key", "TestTransition/file"):
            with ZipFile(io.BytesIO(), "w") as archive:
                archive.writestr(path, b"x")
                with self.assertRaisesRegex(ValueError, "Unexpected entry"):
                    delivery.payload_hash(archive)

    def test_retry_visibility_but_refuse_different_target(self):
        item = dict(self.item, id=1, target_commitish="a" * 40)
        with patch.object(delivery, "head", return_value="b" * 40), \
                patch.object(delivery.time, "sleep"), \
                patch.object(delivery, "api", side_effect=[[], [item], item]):
            with self.assertRaisesRegex(ValueError, "Wrong release target"):
                delivery.release()

    def test_draft_with_lost_tag_cannot_be_duplicated(self):
        item = dict(self.item, tag_name="untagged-fixture")
        with patch.object(delivery, "api", return_value=[item]):
            with self.assertRaisesRegex(ValueError, "lost its tag"):
                delivery.release(optional=True)

    def test_revision_requires_a_newer_build_of_the_same_base(self):
        plan = dict(tag="v2026.01.01", revision=dict(build="v2026.01.01.2",
                    previous="v2026.01.01.1", previous_id=42, previous_sha256="b" * 64,
                    tag_commit="a" * 40, release_id=11))
        with patch.object(delivery, "python_tag", return_value=plan["revision"]["build"]):
            delivery.validate_revision(plan)
            for stale in ("v2026.01.01.2", "v2026.01.01.3", "v2025.12.31", "invalid"):
                with patch.dict(plan["revision"], previous=stale), self.assertRaises(ValueError):
                    delivery.validate_revision(plan)

    def test_revision_recovery_protects_previous_python(self):
        plan = dict(revision=dict(previous="v2025.01.01", previous_id=70, release_id=88,
                                  previous_sha256="1" * 64))
        previous = dict(name="PythonBuild-v2025.01.01.zip", id=70, digest="sha256:" + "1" * 64,
                        state="uploaded")
        pending = dict(self.files[-1], name=delivery.pending_name(), id=71)
        immutable = self.files[:-1]
        item = dict(self.item, draft=False, id=88, assets=immutable + [previous, pending])
        self.assertEqual(delivery.revision_files(item, plan, self.expected), (previous, pending, None))
        with patch.dict(previous, id=80), self.assertRaisesRegex(ValueError, "Previous Python"):
            delivery.revision_files(item, plan, self.expected)
        with patch.dict(pending, digest="bad"), self.assertRaises(ValueError):
            delivery.revision_files(item, plan, self.expected)
        with patch.dict(immutable[0], size=0), self.assertRaises(ValueError):
            delivery.revision_files(item, plan, self.expected)
        promoted = dict(self.files[-1], id=71)
        for assets in (immutable + [previous, promoted], immutable + [promoted]):
            self.assertEqual(delivery.revision_files(dict(item, assets=assets), plan, self.expected)[2], promoted)
        with self.assertRaises(ValueError):
            delivery.revision_files(dict(item, assets=item["assets"] + [promoted]), plan, self.expected)

    def test_cannot_publish_from_staging_branch(self):
        with patch.dict(delivery.os.environ, {"GITHUB_REF": "refs/heads/codex/test"}), \
                patch.object(delivery, "api") as api, self.assertRaises(ValueError):
            delivery.publish_ci()
        api.assert_not_called()


if __name__ == "__main__":
    unittest.main()
