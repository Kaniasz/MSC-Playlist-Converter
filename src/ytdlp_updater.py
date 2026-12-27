"""Keeps yt-dlp up to date inside the packaged executable.

PyInstaller freezes yt-dlp into the exe, so newer releases are downloaded from
PyPI into the user's AppData folder and imported ahead of the bundled copy.
"""
import hashlib
import io
import json
import logging
import os
import re
import shutil
import ssl
import sys
import threading
import urllib.request
import zipfile
from importlib import import_module, metadata

logger = logging.getLogger(__name__)

PYPI_URL = "https://pypi.org/pypi/{}/json"
TIMEOUT_SECONDS = 15
CACHE_DIR = os.path.join(
    os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"),
    "MSC-Playlist-Converter", "yt-dlp")


def _version_key(version):
    return tuple(int(part) for part in re.findall(r"\d+", version))


def _fetch(url):
    context = ssl.create_default_context()
    try:
        import certifi
        context.load_verify_locations(certifi.where())
    except ImportError:
        pass
    with urllib.request.urlopen(url, timeout=TIMEOUT_SECONDS, context=context) as response:
        return response.read()


def _download_wheel(package, version, folder):
    """Download a pure-Python wheel from PyPI and verify its SHA-256."""
    release = json.loads(_fetch(PYPI_URL.format(f"{package}/{version}")))
    wheel = next(f for f in release["urls"] if f["filename"].endswith("-py3-none-any.whl"))
    data = _fetch(wheel["url"])
    if hashlib.sha256(data).hexdigest() != wheel["digests"]["sha256"]:
        raise ValueError(f"Checksum mismatch for {wheel['filename']}")
    with open(os.path.join(folder, wheel["filename"]), "wb") as f:
        f.write(data)
    return data


def _cached_versions():
    """Return downloaded versions, newest first."""
    try:
        names = os.listdir(CACHE_DIR)
    except OSError:
        return []
    return sorted((n for n in names if re.fullmatch(r"[\d.]+", n)), key=_version_key, reverse=True)


def _download_latest(current):
    """Download the latest yt-dlp release if it is newer than `current`."""
    latest = json.loads(_fetch(PYPI_URL.format("yt-dlp")))["info"]["version"]
    if _version_key(latest) <= _version_key(current):
        logger.info(f"yt-dlp is up to date ({current})")
        return

    logger.info(f"Updating yt-dlp {current} -> {latest}")
    staging = os.path.join(CACHE_DIR, f"{latest}.partial")
    shutil.rmtree(staging, ignore_errors=True)
    os.makedirs(staging)
    data = _download_wheel("yt-dlp", latest, staging)

    # yt-dlp-ejs must be the exact version this yt-dlp release pins
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        name = next(n for n in archive.namelist() if n.endswith(".dist-info/METADATA"))
        pin = re.search(r"Requires-Dist: yt-dlp-ejs==([\d.]+)", archive.read(name).decode())
    if pin:
        _download_wheel("yt-dlp-ejs", pin.group(1), staging)

    os.replace(staging, os.path.join(CACHE_DIR, latest))


def _import_version(version):
    """Import yt-dlp from a downloaded version folder, or None if it fails."""
    folder = os.path.join(CACHE_DIR, version)
    original_path = list(sys.path)
    try:
        sys.path[:0] = [os.path.join(folder, n) for n in os.listdir(folder) if n.endswith(".whl")]
        module = import_module("yt_dlp")
        import_module("yt_dlp.YoutubeDL")
        return module
    except Exception as e:
        logger.error(f"Downloaded yt-dlp {version} failed to load, discarding it: {e}")
        sys.path[:] = original_path
        for name in [n for n in sys.modules if n.split(".")[0] in ("yt_dlp", "yt_dlp_ejs")]:
            del sys.modules[name]
        shutil.rmtree(folder, ignore_errors=True)
        return None


def _load():
    if not getattr(sys, "frozen", False):
        return import_module("yt_dlp")  # running from source: pip manages versions

    bundled = metadata.version("yt-dlp")
    cached = _cached_versions()
    newest = max([bundled, *cached[:1]], key=_version_key)
    try:
        _download_latest(newest)
    except Exception as e:
        logger.warning(f"yt-dlp update check failed: {e}")

    for version in _cached_versions():
        if _version_key(version) > _version_key(bundled):
            module = _import_version(version)
            if module:
                _remove_old_versions(keep=version)
                return module
        else:
            shutil.rmtree(os.path.join(CACHE_DIR, version), ignore_errors=True)
    return import_module("yt_dlp")


def _remove_old_versions(keep):
    for version in _cached_versions():
        if version != keep:
            shutil.rmtree(os.path.join(CACHE_DIR, version), ignore_errors=True)


class _LazyYtDlp:
    """Stands in for the yt_dlp module until the background update finishes."""

    def __init__(self):
        self._module = None
        self._thread = None

    def start(self):
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        try:
            self._module = _load()
            logger.info(f"Using yt-dlp {self._module.version.__version__}")
        except Exception as e:
            logger.error(f"Could not load yt-dlp: {e}")

    def __getattr__(self, name):
        self._thread.join()
        if self._module is None:
            raise RuntimeError("yt-dlp could not be loaded, see the log file")
        return getattr(self._module, name)


yt_dlp = _LazyYtDlp()
