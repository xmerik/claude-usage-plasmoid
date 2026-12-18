"""Tests for package/contents/code/update.py (no network: GitHub is stubbed).

Run from the repo root:  python3 -m unittest discover -s tests -v
The install test runs the real kpackagetool6 against a temp XDG_DATA_HOME, and is
skipped where kpackagetool6 isn't installed.
"""

import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
UPDATE = REPO / "package" / "contents" / "code" / "update.py"
PLUGIN_ID = "local.claudeusage"


def load_updater():
    spec = importlib.util.spec_from_file_location("update_under_test", UPDATE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def release(tag, assets=None):
    if assets is None:
        name = f"claude-usage-{tag.lstrip('v')}.plasmoid"
        assets = [{"name": name, "browser_download_url":
                   f"https://github.com/xmerik/claude-usage-plasmoid/releases/download/{tag}/{name}"}]
    return {"tag_name": tag, "html_url": f"https://github.com/x/releases/tag/{tag}", "assets": assets}


def build_package(dest, version, plugin_id=PLUGIN_ID):
    """A .plasmoid made from this repo's package/ with its metadata version changed."""
    with zipfile.ZipFile(dest, "w") as z:
        for f in (REPO / "package").rglob("*"):
            if f.is_file() and "__pycache__" not in f.parts:
                rel = f.relative_to(REPO / "package").as_posix()
                if rel == "metadata.json":
                    meta = json.loads(f.read_text())
                    meta["KPlugin"]["Version"] = version
                    meta["KPlugin"]["Id"] = plugin_id
                    z.writestr(rel, json.dumps(meta))
                else:
                    z.write(f, rel)
    return dest


class TestVersions(unittest.TestCase):
    def setUp(self):
        self.u = load_updater()

    def test_compare(self):
        self.assertTrue(self.u.is_newer("v1.4.10", "1.4.9"))
        self.assertTrue(self.u.is_newer("2", "1.9.9"))
        self.assertFalse(self.u.is_newer("1.5", "1.5.0"))
        self.assertFalse(self.u.is_newer("v1.4.1", "1.4.1"))
        self.assertFalse(self.u.is_newer("1.4.0", "1.4.1"))
        with self.assertRaises(ValueError):
            self.u.parse_version("1.5-beta")

    def test_reads_own_metadata(self):
        meta = json.loads((REPO / "package" / "metadata.json").read_text())["KPlugin"]
        self.assertEqual(self.u.read_metadata(), (meta["Id"], meta["Version"]))


class TestCheck(unittest.TestCase):
    def setUp(self):
        self.u = load_updater()
        self.u.read_metadata = lambda path=None: (PLUGIN_ID, "1.4.1")

    def run_check(self, rel):
        body = json.dumps(rel).encode()
        with mock.patch.object(self.u, "http_get", return_value=FakeResponse(body)):
            return self.u.check()

    def test_newer(self):
        out = self.run_check(release("v1.5.0"))
        self.assertTrue(out["newer"])
        self.assertEqual(out["latest"], "1.5.0")
        self.assertTrue(out["asset"].endswith("/v1.5.0/claude-usage-1.5.0.plasmoid"))

    def test_current(self):
        out = self.run_check(release("v1.4.1"))
        self.assertFalse(out["newer"])
        self.assertEqual(out["installed"], "1.4.1")

    def test_newer_without_package_is_an_error(self):
        with self.assertRaisesRegex(RuntimeError, "no .plasmoid"):
            self.run_check(release("v1.5.0", assets=[{"name": "notes.txt"}]))

    def test_asset_outside_releases_is_ignored(self):
        evil = [{"name": "x.plasmoid", "browser_download_url": "https://evil.example/x.plasmoid"}]
        with self.assertRaisesRegex(RuntimeError, "no .plasmoid"):
            self.run_check(release("v1.5.0", assets=evil))


class TestInstall(unittest.TestCase):
    URL = "https://github.com/xmerik/claude-usage-plasmoid/releases/download/v1.9.0/claude-usage-1.9.0.plasmoid"

    def setUp(self):
        self.u = load_updater()
        self.u.read_metadata = lambda path=None: (PLUGIN_ID, "1.4.1")
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def serve(self, pkg):
        return mock.patch.object(self.u, "http_get", return_value=FakeResponse(pkg.read_bytes()))

    def test_refuses_other_urls_and_old_versions(self):
        with self.assertRaisesRegex(RuntimeError, "outside"):
            self.u.install("https://evil.example/claude-usage-1.9.0.plasmoid", "1.9.0")
        with self.assertRaisesRegex(RuntimeError, "not newer"):
            self.u.install(self.URL, "1.4.1")

    def test_refuses_wrong_package(self):
        for pkg, msg in (
            (build_package(self.root / "a.plasmoid", "1.9.0", "someone.else"), "not this widget"),
            (build_package(self.root / "b.plasmoid", "1.8.0"), "expected 1.9.0"),
        ):
            with self.serve(pkg), mock.patch.object(self.u.subprocess, "run") as run:
                with self.assertRaisesRegex(RuntimeError, msg):
                    self.u.install(self.URL, "1.9.0")
                run.assert_not_called()
        self.assertEqual(list(Path(tempfile.gettempdir()).glob("claude-usage-*.plasmoid")), [])

    @unittest.skipUnless(shutil.which("kpackagetool6"), "kpackagetool6 not installed")
    def test_upgrades_with_kpackagetool(self):
        data = self.root / "data"
        env = {**os.environ, "XDG_DATA_HOME": str(data)}
        old = build_package(self.root / "old.plasmoid", "1.4.1")
        subprocess.run(["kpackagetool6", "-t", "Plasma/Applet", "-i", str(old)],
                       env=env, check=True, capture_output=True)
        new = build_package(self.root / "new.plasmoid", "1.9.0")
        with self.serve(new), mock.patch.dict(os.environ, {"XDG_DATA_HOME": str(data)}):
            self.assertEqual(self.u.install(self.URL, "1.9.0"), {"ok": True, "installed": "1.9.0"})
        meta = data / "plasma" / "plasmoids" / PLUGIN_ID / "metadata.json"
        self.assertEqual(json.loads(meta.read_text())["KPlugin"]["Version"], "1.9.0")


class TestMain(unittest.TestCase):
    def test_errors_are_json(self):
        r = subprocess.run([sys.executable, "-I", str(UPDATE), "--install",
                            "https://evil.example/x.plasmoid", "9"],
                           capture_output=True, text=True, check=False, timeout=30)
        self.assertEqual(json.loads(r.stdout)["ok"], False)


if __name__ == "__main__":
    unittest.main()
