"""Archive layout written by nanoem v34.10.0's Archive.cc."""

import hashlib
import os
import shutil
import stat
import tempfile
import zipfile
from pathlib import Path, PureWindowsPath

import bpy

from ..pmm import PmmError


MAX_ENTRY = 256 * 1024 * 1024
MAX_TOTAL = 4 * 1024 * 1024 * 1024
WINDOWS_CACHE_PATH_LIMIT = 240  # UTF-16 code units, leaving room for temporary names.


def cache_root():
    path = bpy.utils.user_resource("DATAFILES", path="ninesync/nanoem-assets")
    if not path:
        raise PmmError("Blender did not return a nanoem asset cache directory")
    return Path(path)


def extended_windows_path(path):
    value = os.path.abspath(path)
    if value.startswith("\\\\?\\"):
        return Path(value)
    if value.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + value[2:])
    return Path("\\\\?\\" + value)


def member_name(name):
    parts = name.replace("\\", "/").split("/")
    if any(
        not part or part in (".", "..") or part.endswith((".", " "))
        or any(ord(char) < 32 or char in ':*?"<>|' for char in part)
        or PureWindowsPath(part).is_reserved()
        for part in parts
    ):
        raise PmmError("Invalid nanoem archive path '%s'" % name)
    return "/".join(parts)


class Archive:
    def __init__(self, source, archive):
        self.archive = archive
        self.entries = {}
        seen = set()
        total = 0
        for item in archive.infolist():
            name = member_name(item.orig_filename.rstrip("/") if item.is_dir() else item.orig_filename)
            folded = name.casefold()
            if folded in seen or stat.S_ISLNK(item.external_attr >> 16) or item.flag_bits & 1:
                raise PmmError("Unsupported or duplicate nanoem archive entry '%s'" % name)
            seen.add(folded)
            if not item.is_dir():
                self.entries[name] = item
                total += item.file_size
                if item.file_size > MAX_ENTRY or total > MAX_TOTAL:
                    raise PmmError("nanoem archive exceeds the extraction limit")
        files = {name.casefold() for name in self.entries}
        for name in self.entries:
            parts = name.casefold().split("/")
            if any("/".join(parts[:i]) in files for i in range(1, len(parts))):
                raise PmmError("Conflicting nanoem archive path '%s'" % name)
        assets = [
            (name, entry.CRC, entry.file_size) for name, entry in self.entries.items()
            if name.startswith(("Model/", "Accessory/", "Wav/"))
        ]
        cache_id = hashlib.sha256(repr((str(source), sorted(assets))).encode("utf-8")).hexdigest()
        self.cache = cache_root() / cache_id
        # Keep ordinary cache paths stable. Allow room for temporary siblings and
        # Windows' lower directory creation limit before using the extended namespace.
        if os.name == "nt" and any(
            len(os.path.abspath(self.cache / name).encode("utf-16-le")) // 2 >= WINDOWS_CACHE_PATH_LIMIT
            for name, _, _ in assets
        ):
            self.cache = extended_windows_path(self.cache)

    def read(self, name):
        if name not in self.entries:
            raise PmmError("Missing nanoem archive entry '%s'" % name)
        return self.archive.read(self.entries[name])

    def asset(self, name):
        name = member_name(name)
        if name not in self.entries:
            raise PmmError("Missing nanoem archive asset '%s'" % name)
        return str(self.cache / name)

    def extract_assets(self):
        root = self.cache.resolve()
        for name, entry in self.entries.items():
            if not name.startswith(("Model/", "Accessory/", "Wav/")):
                continue
            path = self.cache / name
            if not path.resolve().is_relative_to(root):
                raise PmmError("Invalid nanoem asset cache path")
            if path.is_file() and path.stat().st_size == entry.file_size:
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
                temp_path = Path(temporary.name)
                try:
                    with self.archive.open(entry) as source:
                        shutil.copyfileobj(source, temporary)
                    temporary.close()
                    os.replace(temp_path, path)
                finally:
                    temporary.close()
                    temp_path.unlink(missing_ok=True)
