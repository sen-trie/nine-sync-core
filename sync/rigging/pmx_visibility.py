"""Resolve PMM playback visibility from the source model."""

from collections import Counter
from functools import lru_cache
import os

from ...common.scene_utils import find_armature
from ...pmm import bone_track_moves
from ..mmd_tools_link import mmd_module
from ..motion import digest_values


SOURCE_VISIBILITY = "ninesync_source_pmx_visibility"


def bone_hidden(pose_bone):
    return bool(getattr(pose_bone, "hide", False) or pose_bone.bone.hide)


def file_stamp(path):
    stat = os.stat(path)
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)


def remember_visibility(root, model, path, stamp):
    """Capture the visibility MMD Tools just copied from the PMX."""
    if stamp is None or model.name_addressed or not path.lower().endswith(".pmx"):
        return
    armature = find_armature(root)
    if armature is None:
        return
    by_index = {}
    by_name = {}
    for bone in armature.pose.bones:
        metadata = getattr(bone, "mmd_bone", None)
        if metadata is not None and metadata.bone_id >= 0 and not getattr(bone, "is_mmd_shadow_bone", False):
            by_index[metadata.bone_id] = bone
            by_name[metadata.name_j] = bone
    if len(by_index) != len(model.bone_names):
        return
    hidden = []
    occurrences = Counter(model.bone_names)
    used = set()
    for index, name in enumerate(model.bone_names):
        # MMD Tools can reorder unique bones while preparing its IK rig.
        # Repeated names still require the original index.
        bone = by_name.get(name) if occurrences[name] == 1 else by_index.get(index)
        if bone is None or bone in used:
            return
        used.add(bone)
        actual = bone.mmd_bone.name_j
        if actual != name:
            stem, dot, suffix = actual.rpartition(".")
            if not (dot and suffix.isdigit() and stem == name):
                return
        if bone_hidden(bone):
            hidden.append(index)
    try:
        if file_stamp(path) != stamp:
            return
    except OSError:
        return
    root[SOURCE_VISIBILITY] = {
        "source": model.path,
        "path": os.path.normcase(os.path.abspath(path)),
        "stamp": repr(stamp),
        "layout": digest_values(model.bone_names),
        "hidden": ",".join(map(str, hidden)),
    }


@lru_cache(maxsize=32)
def read_visibility(path, stamp):
    # Older and manually imported rigs have no snapshot. Use the PMX itself,
    # keyed by filesystem identity so edits to the source refresh its flags.
    model = mmd_module("core.pmx").load(path)
    if file_stamp(path) != stamp:
        raise OSError("PMX changed while reading its bone visibility")
    return tuple(bone.name for bone in model.bones), tuple(
        index for index, bone in enumerate(model.bones) if not bone.visible
    )


def hidden_tracks(model, root, path, *, match_pmm=False):
    """Hidden FK tracks with motion or a saved pose that needs playback handling."""
    if (model.name_addressed and not match_pmm) or not model.path.lower().endswith(".pmx"):
        return ()
    saved = root.get(SOURCE_VISIBILITY)
    stamp_path = os.path.normcase(os.path.abspath(path)) if path else ""
    try:
        stamp = file_stamp(path) if path else None
    except OSError:
        stamp = None
    if (
        not model.name_addressed and hasattr(saved, "get")
        and saved.get("layout") == digest_values(model.bone_names)
        and ((saved.get("path") == stamp_path and saved.get("stamp") == repr(stamp))
             or (not path and saved.get("source") == model.path))
    ):
        value = saved.get("hidden")
        if isinstance(value, str):
            try:
                hidden = tuple(int(index) for index in value.split(",") if index)
            except ValueError:
                hidden = None
        else:
            hidden = None
    else:
        hidden = None
    if hidden is None and stamp is not None:
        try:
            names, hidden = read_visibility(path, stamp)
        except Exception:
            # PMX visibility is optional for legacy or manually linked rigs.
            return ()
        if model.name_addressed:
            counts = Counter(names)
            hidden_names = {names[index] for index in hidden if counts[names[index]] == 1}
            hidden = tuple(index for index, name in enumerate(model.bone_names) if name in hidden_names)
        elif names != tuple(model.bone_names):
            return ()
    if hidden is None:
        return ()
    ik = set(model.constraints)
    return tuple(index for index in hidden if index not in ik and 0 <= index < len(model.bones)
                 and (bone_track_moves(model.bones[index]) or index in model.saved_bone_poses))
