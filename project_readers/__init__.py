import os
import struct
from functools import lru_cache

from ..common.logger import log
from ..pmm import BoneTrackSnapshot, PmmError, SIGNATURE, copy_project
from .mmdx import MAX_MANIFEST, read_mmdx
from .mms import read_pmm_source, resolve_reference_paths
from .nanoem import MAX_PROJECT, read_nanoem


PROJECT_EXTENSIONS = (".pmm", ".mmdxproj", ".nmm", ".nma")
PROJECT_GLOB = ";".join("*" + ext for ext in PROJECT_EXTENSIONS)


def format_label(project):
    if project.version:
        return "%s v%d" % (project.producer, project.version)
    return project.producer


def read_external_project(path, data):
    suffix = os.path.splitext(path)[1].lower()
    if suffix == ".mmdxproj":
        return read_mmdx(path, data)
    if suffix in {".nmm", ".nma"}:
        return read_nanoem(path, data, archived=suffix == ".nma")
    if suffix == ".nanoem":
        raise PmmError("The macOS .nanoem project format is unsupported. Use an NMA export.")
    raise PmmError("Unsupported project format: %s" % (suffix or "unknown"))


def read_source(path):
    suffix = os.path.splitext(path)[1].lower()
    with open(path, "rb") as handle:
        header = handle.read(30)
        if header.startswith(SIGNATURE):
            tail = handle.read()
        else:
            limit = {".nmm": MAX_PROJECT, ".nma": 0}.get(suffix, MAX_MANIFEST)
            tail = handle.read(limit)
        return header + tail


@lru_cache(maxsize=1)
def _parsed_pmm(data):
    try:
        project = read_pmm_source(data)
        for model in project.models:
            model._bone_snapshot = BoneTrackSnapshot(tuple(model.bone_names), tuple(map(tuple, model.bones)))
        return project
    except (ValueError, IndexError, OverflowError, struct.error) as error:
        raise PmmError("malformed PMM: %s" % error) from error


def read_pmm(data):
    # PMM readers use only these bytes. Keep the unretimed snapshot private so
    # sync, preview and hooks can each work on their own project.
    return copy_project(_parsed_pmm(data))


def clear_pmm_cache():
    _parsed_pmm.cache_clear()


def read_project_file(path):
    data = read_source(path)
    log.debug("read %d bytes from %s", len(data), path)
    if data.startswith(SIGNATURE):
        project = read_pmm(data)
        resolve_reference_paths(project, path)
        return project
    return read_external_project(path, data)
