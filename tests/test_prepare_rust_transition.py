import ast
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import py7zr

from scripts import prepare_rust_transition as pack


class PrepareTransitionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.build = self.root / "Python"
        self.build.mkdir()
        (self.build / "Launcher.exe").write_bytes(b"launcher")
        self.launcher = Path(pack.__file__).with_name("run.py").read_bytes()
        (self.build / "run.py").write_bytes(self.launcher)
        with ZipFile(self.build / "NeuroMita.pyz", "w") as archive:
            archive.writestr("__main__.py", b"pass")
            archive.writestr("rust_transition.py", b"_RELEASE = None")
            archive.writestr("ui/test.svg", b"icon")
        self.rust = self.root / "Rust"
        self.files = ["neuromita.exe", "stage_python_profile.exe", "history.exe",
                      "Prompts/Мита/test.script", "licenses/earshot/LICENSE-MIT"]
        for name in self.files:
            path = self.rust / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"test")
        self.unity = self.root / "Unity.zip"
        self.password = "synthetic-only"
        self.environment = patch.dict(os.environ, NEUROMITA_ARCHIVE_PASSWORD=self.password)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.output = self.root / "prepared"
        self.args = dict(python_build=self.build, rust_dir=self.rust, unity_zip=self.unity,
                         rust_url="https://example.invalid/Rust.zip",
                         unity_url="https://example.invalid/Unity.zip",
                         output=self.output, history_tool="history.exe")

    def unity_archive(self, encrypted=True, private=False):
        options = dict(password=self.password, header_encryption=True) if encrypted else {}
        with py7zr.SevenZipFile(self.unity, "w", **options) as archive:
            archive.writestr(b"game", "Build/NeuroMita.exe")
            archive.writestr(b"resources", "Build/NeuroMita_Data/test")
            if private:
                archive.writestr(b"private", "Build/Histories/world.db")

    def test_offline_roundtrip_and_launcher_digest(self):
        self.unity_archive()
        pack.prepare(**self.args)
        self.assertEqual({p.name for p in self.output.iterdir()}, {"Rust.zip", "run.py", "NeuroMita.pyz"})
        with ZipFile(self.output / "NeuroMita.pyz") as pyz:
            self.assertEqual(pyz.read("ui/test.svg"), b"icon")
            self.assertEqual(pyz.namelist().count("rust_transition.py"), 1)
            self.assertIn("rust_settings.py", pyz.namelist())
            module = pyz.read("rust_transition.py")
            self.assertNotIn(self.password.encode(), module)
            release = ast.literal_eval(next(n.value for n in ast.parse(module).body
                                            if isinstance(n, ast.Assign) and n.targets[0].id == "_RELEASE"))
        pair = self.root / "pair"
        with ZipFile(self.output / "Rust.zip") as archive:
            self.assertEqual(set(archive.namelist()), set(self.files))
            archive.extractall(pair / "Rust")
        with py7zr.SevenZipFile(self.unity, password=self.password) as archive:
            archive.extractall(pair)
        (pair / "Build").rename(pair / "Unity")
        launcher = ast.parse((self.output / "run.py").read_bytes())
        launcher.body = [n for n in launcher.body if (
            isinstance(n, ast.FunctionDef) and n.name in {"_transition_path", "_package_digest"}
            or isinstance(n, ast.AnnAssign) and getattr(n.target, "id", None) == "_TEST_PACKAGE_SHA256")]
        env = dict(json=json, hashlib=hashlib, os=os, Path=Path)
        exec(compile(launcher, "run.py", "exec"), env)
        self.assertEqual(env["_package_digest"](pair), release["package_sha256"])
        self.assertEqual(env["_TEST_PACKAGE_SHA256"], release["package_sha256"])
        self.assertEqual((self.build / "run.py").read_bytes(), self.launcher)
        for name, path in (("Unity", self.unity), ("Rust", self.output / "Rust.zip")):
            self.assertEqual(release[name], dict(size=path.stat().st_size,
                sha256=hashlib.sha256(path.read_bytes()).hexdigest(), url=self.args[name.lower() + "_url"]))
        self.assertEqual(release["disk_bytes"], release["Unity"]["size"] + release["Rust"]["size"]
                         + 4 * len(self.files) + len(b"gameresources") + 4)
        with self.assertRaises(ValueError):
            pack.prepare(**self.args)

    def test_unsafe_inputs_leave_no_output(self):
        self.unity_archive()
        with patch.dict(os.environ, NEUROMITA_ARCHIVE_PASSWORD=""):
            with self.assertRaisesRegex(ValueError, "PASSWORD"):
                pack.prepare(**self.args)
        with self.assertRaisesRegex(ValueError, "HTTPS"):
            pack.prepare(**dict(self.args, unity_url="http://example.invalid/game"))
        with patch.object(pack, "ASSET_LIMIT", self.unity.stat().st_size):
            with self.assertRaisesRegex(ValueError, "GiB"):
                pack.prepare(**self.args)
        (self.rust / "Prompts/settings.json").write_bytes(b"private")
        with self.assertRaisesRegex(ValueError, "private"):
            pack.prepare(**self.args)
        self.assertFalse(self.output.exists())

    def test_rejects_unencrypted_or_private_unity(self):
        self.unity_archive(encrypted=False)
        with self.assertRaisesRegex(ValueError, "encrypted"):
            pack.prepare(**self.args)
        self.unity_archive(private=True)
        with self.assertRaisesRegex(ValueError, "private"):
            pack.prepare(**self.args)
        self.assertFalse(self.output.exists())

    def test_missing_pin_is_not_silently_accepted(self):
        self.unity_archive()
        (self.build / "run.py").write_bytes(b"pass")
        with self.assertRaisesRegex(ValueError, "pin"):
            pack.prepare(**self.args)
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
