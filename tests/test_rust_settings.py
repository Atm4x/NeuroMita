import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from src.rust_settings import stage_settings


class SettingsTransferTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="Мита test ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "Settings"
        self.engine = self.root / "TestTransition" / "Rust" / "neuromita.exe"
        self.engine.parent.mkdir(parents=True)
        self.engine.touch()
        self.tool = self.engine.with_name("stage_python_profile.exe")
        self.data = self.engine.parent.parent / "UserData"
        process = patch("src.rust_settings.subprocess.run")
        self.run = process.start()
        self.addCleanup(process.stop)

    def transfer(self):
        stage_settings(self.root, self.engine, self.data)

    def configured(self):
        self.tool.touch()
        self.source.mkdir()
        (self.source / "settings.json").write_text('{"LAST_API_PRESET_ID":18}')
        (self.source / "api_templates.json").write_text('{}')
        (self.source / "api_presets.json").write_text('{"presets":{"18":{"key":"dummy"}}}')

    def test_partial_profile_is_explicit_and_never_switches_provider(self):
        from src.rust_settings import stage_compatible_settings

        self.configured()
        settings = self.source / "settings.json"
        original = b'{"LAST_API_PRESET_ID":18,"LANGUAGE":"UK","CUSTOM":2}'
        settings.write_bytes(original)

        def stage(args, **kwargs):
            prefs = json.loads((Path(args[1]) / "settings.json").read_bytes())
            self.assertEqual(prefs["LAST_API_PRESET_ID"], 18)
            if "LANGUAGE" in prefs:
                return subprocess.CompletedProcess(args, 1, stderr=b'Error: "preferences_review_failed"')
            self.assertEqual(prefs["CUSTOM"], 2)
            profile = Path(args[2])
            profile.mkdir()
            for name in ("settings.json", "presets.json", "preset-credentials.json"):
                (profile / name).write_bytes(b'{"ok":1}')
            return subprocess.CompletedProcess(args, 0)

        self.run.side_effect = stage
        self.assertEqual(stage_compatible_settings(self.root, self.engine, self.data), ["language"])
        self.assertEqual(settings.read_bytes(), original)
        self.assertEqual(self.run.call_count, 2)

    def test_missing_catalog_is_reported_but_operational_errors_still_abort(self):
        from src.rust_settings import stage_compatible_settings

        self.configured()
        self.run.return_value = subprocess.CompletedProcess([], 1, stderr=b'Error: "settings_write_failed"')
        with self.assertRaises(RuntimeError):
            stage_compatible_settings(self.root, self.engine, self.data)
        (self.source / "api_presets.json").unlink()
        self.assertEqual(stage_compatible_settings(self.root, self.engine, self.data), ["profile_incomplete"])
        self.assertFalse(self.data.exists())

    def test_new_install_and_empty_catalog_need_no_tool(self):
        self.transfer()
        self.source.mkdir()
        (self.source / "settings.json").write_text('{"UPDATE_CONTOUR":"test"}')
        self.transfer()
        (self.source / "api_presets.json").write_text('{"presets":{},"order":[]}')
        self.transfer()
        self.run.assert_not_called()
        self.assertEqual(list(self.data.iterdir()), [])

    def test_packaged_paths_and_existing_world(self):
        self.configured()
        self.data.mkdir()
        (self.data / "timeline.sqlite3").write_bytes(b"world")
        expected = {"settings.json", "presets.json", "preset-credentials.json"}

        def stage(args, **kwargs):
            self.assertEqual(args[:2], [str(self.tool), str(self.source)])
            target = Path(args[2])
            self.assertTrue(target.is_absolute())
            self.assertFalse(target.exists())
            self.assertEqual(target.parent, Path(kwargs["cwd"]))
            target.mkdir()
            for name in expected:
                (target / name).write_text(json.dumps({"test": name}))
            return subprocess.CompletedProcess(args, 0)

        self.run.side_effect = stage
        self.transfer()
        self.assertEqual({p.name for p in self.data.iterdir()}, expected | {"timeline.sqlite3"})
        self.assertEqual((self.data / "timeline.sqlite3").read_bytes(), b"world")
        self.assertEqual((self.source / "settings.json").read_text(), '{"LAST_API_PRESET_ID":18}')
        with self.assertRaises(FileExistsError):
            self.transfer()
        self.run.assert_called_once()

    def test_incomplete_or_corrupt_input_is_not_clean(self):
        self.configured()
        catalog = self.source / "api_presets.json"
        for contents in ("bad", "[]", '{"presets":{}}', '{"presets":null}'):
            catalog.write_text(contents)
            with self.assertRaises(ValueError):
                self.transfer()
        catalog.unlink()
        with self.assertRaises(ValueError):
            self.transfer()
        self.run.assert_not_called()
        self.assertFalse(self.data.exists())

    def test_missing_tool_and_overlapping_source(self):
        self.configured()
        self.tool.unlink()
        with self.assertRaises(FileNotFoundError):
            self.transfer()
        with self.assertRaises(ValueError):
            stage_settings(self.root, self.engine, self.source / "new")
        self.run.assert_not_called()

    def test_failure_timeout_and_incomplete_output_are_private(self):
        self.configured()
        self.run.return_value = subprocess.CompletedProcess([], 1, stderr=b"dummy")
        with self.assertRaisesRegex(RuntimeError, "exit 1") as error:
            self.transfer()
        self.assertNotIn("dummy", str(error.exception))
        self.run.side_effect = subprocess.TimeoutExpired([], 60)
        with self.assertRaisesRegex(RuntimeError, "timed out"):
            self.transfer()

        def incomplete(args, **kwargs):
            target = Path(args[2])
            target.mkdir()
            (target / "settings.json").write_text('{"revision":1}')
            return subprocess.CompletedProcess(args, 0)

        self.run.side_effect = incomplete
        with self.assertRaisesRegex(RuntimeError, "presets.json"):
            self.transfer()
        self.assertEqual(list(self.data.parent.iterdir()), [self.engine.parent])


if __name__ == "__main__":
    unittest.main()
