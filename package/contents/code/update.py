#!/usr/bin/env python3
"""Check GitHub for a newer release of this widget and install it on request.

  update.py --check                   print {ok, installed, latest, newer, asset, page}
  update.py --install URL VERSION     download that release's .plasmoid and upgrade to it

Used by the widget's "Check for Updates" button; only runs when the button is
clicked. Output is one JSON object either way ({ok: false, error} on failure). The
installed version is read from this package's own metadata.json, and a download is
only installed if it is this widget (same plugin Id) at the version that was offered.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

REPO = "xmerik/claude-usage-plasmoid"
LATEST_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
# Release assets are served from here (GitHub then redirects to its CDN).
ASSET_PREFIX = f"https://github.com/{REPO}/releases/download/"
METADATA = Path(__file__).resolve().parent.parent.parent / "metadata.json"
USER_AGENT = "claude-usage-plasmoid-updater"


def read_metadata(path=METADATA):
    plugin = json.loads(Path(path).read_text())["KPlugin"]
    return plugin["Id"], plugin["Version"]


def parse_version(text):
    """'v1.4.10' -> (1, 4, 10). Raises ValueError for anything else."""
    m = re.fullmatch(r"v?(\d+(?:\.\d+)*)", str(text).strip())
    if not m:
        raise ValueError(f"not a version: {text!r}")
    return tuple(int(p) for p in m.group(1).split("."))


def is_newer(latest, installed):
    a, b = parse_version(latest), parse_version(installed)
    width = max(len(a), len(b))  # 1.5 == 1.5.0
    return a + (0,) * (width - len(a)) > b + (0,) * (width - len(b))


def http_get(url, timeout, accept=None):
    headers = {"User-Agent": USER_AGENT}
    if accept:
        headers["Accept"] = accept
    req = urllib.request.Request(url, headers=headers)
    return urllib.request.urlopen(req, timeout=timeout)  # noqa: S310 (fixed https URLs)


def check():
    _, installed = read_metadata()
    with http_get(LATEST_URL, 15, "application/vnd.github+json") as res:
        release = json.loads(res.read())
    tag = release.get("tag_name") or ""
    latest = ".".join(map(str, parse_version(tag)))
    asset = next(
        (
            a.get("browser_download_url")
            for a in release.get("assets") or []
            if str(a.get("name", "")).endswith(".plasmoid")
            and str(a.get("browser_download_url", "")).startswith(ASSET_PREFIX)
        ),
        None,
    )
    newer = is_newer(latest, installed)
    if newer and not asset:
        raise RuntimeError(f"release {tag} has no .plasmoid file to install")
    return {
        "ok": True,
        "installed": installed,
        "latest": latest,
        "newer": newer,
        "asset": asset,
        "page": release.get("html_url") or f"https://github.com/{REPO}/releases/latest",
    }


def verify_package(path, plugin_id, version):
    """The archive must be a widget package for this plugin at the offered version."""
    with zipfile.ZipFile(path) as z:
        meta = json.loads(z.read("metadata.json"))
    plugin = meta.get("KPlugin") or {}
    if plugin.get("Id") != plugin_id:
        raise RuntimeError(f"download is not this widget (Id {plugin.get('Id')!r})")
    if parse_version(plugin.get("Version", "")) != parse_version(version):
        raise RuntimeError(f"download is version {plugin.get('Version')}, expected {version}")


def install(url, version):
    if not url.startswith(ASSET_PREFIX) or not url.endswith(".plasmoid"):
        raise RuntimeError("refusing to download from outside this widget's GitHub releases")
    plugin_id, installed = read_metadata()
    if not is_newer(version, installed):
        raise RuntimeError(f"{version} is not newer than the installed {installed}")
    fd, tmp = tempfile.mkstemp(prefix="claude-usage-", suffix=".plasmoid")
    try:
        with os.fdopen(fd, "wb") as out, http_get(url, 60) as res:
            while chunk := res.read(1 << 16):
                out.write(chunk)
        verify_package(tmp, plugin_id, version)
        res = subprocess.run(
            ["kpackagetool6", "-t", "Plasma/Applet", "-u", tmp],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if res.returncode != 0:
            lines = (res.stderr or res.stdout).strip().splitlines()
            raise RuntimeError(lines[-1] if lines else f"kpackagetool6 exited {res.returncode}")
    finally:
        Path(tmp).unlink(missing_ok=True)
    return {"ok": True, "installed": version}


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--install", nargs=2, metavar=("URL", "VERSION"))
    args = ap.parse_args()
    try:
        out = check() if args.check else install(*args.install)
    except urllib.error.HTTPError as e:
        out = {"ok": False, "error": f"GitHub returned HTTP {e.code}"}
    except urllib.error.URLError as e:
        out = {"ok": False, "error": f"can't reach GitHub ({e.reason})"}
    except FileNotFoundError as e:
        name = Path(e.filename or "").name
        out = {"ok": False, "error": f"{name or 'a file'} not found"}
    except Exception as e:  # noqa: BLE001 (the settings page shows any failure)
        out = {"ok": False, "error": str(e) or type(e).__name__}
    json.dump(out, sys.stdout)


if __name__ == "__main__":
    main()
