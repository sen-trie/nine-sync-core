import bpy
import hashlib
import os
import types
from bpy.app.translations import pgettext_iface as iface_, pgettext_n as n_

from ..common.scene_utils import model_key
from ..pmm import PmmError
from ..project_readers import format_label, read_project_file
from ..project_readers.mmdx import file_token
from .motion import summarize_model, track_range
from .plan import build_plan
from .retime import retime_factor, retime_project
from .scale import current_scale


_cache = {"result": None}


# Display hash for the sync log.
def content_digest(data):
    return hashlib.md5(data).hexdigest()[:12]


# Cheap fingerprint of every preview input, cheap enough to compare on each redraw. It
# cannot see a keyframe edit inside an action; a sync always replans, so that only
# means the preview can lag, never that a stale plan is executed.
def input_token(scene):
    settings = scene.mmd_bridge
    path = bpy.path.abspath(settings.filepath)
    try:
        stat = os.stat(path)
        file_state = (stat.st_size, stat.st_mtime_ns)
    except OSError:
        file_state = None
    rows = tuple(
        (
            row.key,
            row.enabled,
            row.target.name if row.target else "",
            row.clip.name if row.clip else "",
            row.shape_clip.name if row.shape_clip else "",
            row.rigify_clip.name if row.rigify_clip else "",
            row.physics_vmd,
            row.sync_record,
        )
        for row in settings.targets
    )
    return (
        path,
        file_state,
        rows,
        round(current_scale(settings), 6),
        round(retime_factor(scene, settings), 6),
        settings.uv_morphs,
        settings.use_physics_vmd,
        settings.sync_camera,
        settings.sync_light,
        settings.follow_camera,
        settings.follow_rotation,
        settings.sync_model_constraints,
        settings.sync_visibility,
        settings.scene_record,
        len(bpy.data.actions),
    )


# Reads the PMM and builds the summaries and plan. Source numbers are taken before
# retiming, so the inspector matches the PMM; the plan sees the scene's frames, as a
# sync would. Nothing in the scene or bpy.data is written.
def analyze(scene):
    settings = scene.mmd_bridge
    result = types.SimpleNamespace(
        token=input_token(scene), error="", summaries=[], plan=None, scene_tracks=[],
        dependencies=(), producer="", diagnostics=(),
    )
    _cache["result"] = result
    path = bpy.path.abspath(settings.filepath)
    if not settings.filepath:
        result.error = iface_("No PMM selected")
        return result
    try:
        project = read_project_file(path)
    except (PmmError, OSError) as error:
        result.error = iface_("Could not read the PMM: %s") % error
        return result
    result.dependencies = project.dependencies
    result.diagnostics = project.diagnostics
    if project.producer:
        result.producer = format_label(project)
    for model in project.models:
        summary = summarize_model(model)
        summary.key = model_key(model)
        result.summaries.append(summary)
    if project.scene_error:
        result.scene_tracks.append(iface_("Camera and light could not be read"))
    else:
        for name, keys in ((n_("Camera"), project.camera_keys), (n_("Light"), project.light_keys)):
            result.scene_tracks.append(describe_track(name, keys))
        if project.focus_keys:
            result.scene_tracks.append(describe_track(n_("Camera focus"), project.focus_keys))
    factor = retime_factor(scene, settings)
    if factor != 1.0:
        retime_project(project, factor)
    result.plan = build_plan(scene, project)
    return result


def describe_track(name, keys):
    span = track_range([keys])
    if span is None:
        return iface_("%s: no keys") % iface_(name)
    return iface_("%s: %d key(s), frames %d-%d") % (iface_(name), len(keys), span[0], span[1])


# The cached analysis, with .stale set when an input changed since it was built.
def current_analysis(scene):
    result = _cache["result"]
    if result is not None:
        result.stale = result.token != input_token(scene)
        if not result.stale:
            result.stale = any(dependency_changed(path, token) for path, token, _digest in result.dependencies)
    return result


def dependency_changed(path, previous):
    try:
        return file_token(path) != previous
    except OSError:
        return previous is not None


def clear_analysis():
    _cache["result"] = None
