import bpy
import os

from ..common.constants import ACTION_PREFIX, CLIP_TRACK_NAME
from ..common.logger import log
from .clips import clear_empty_clip, find_bridge_clip, place_clip, release_stash
from .mmd_tools_link import run_importer
from .scale import model_scale


def physics_track_name(label):
    suffix = "_physics"
    stem = (CLIP_TRACK_NAME + "_" + label).encode("utf-8")[:63 - len(suffix)]
    return stem.decode("utf-8", "ignore") + suffix


def clear_physics_clip(armature, label):
    track = physics_track_name(label)
    while clip := find_bridge_clip(armature, track):
        clear_empty_clip(armature, clip, (track,), None)
        log.info("removed baked physics clip '%s' from '%s'", clip.name, armature.name)


# Experimental. Layers a baked physics VMD above the PMM clip on its own NLA track.
# The rigid body world is left alone: mmd_tools has its own physics toggle.
def import_physics_clip(item, armature, settings, label):
    path = bpy.path.abspath(item.physics_vmd) if item.physics_vmd else ""
    if not path:
        return False
    if not os.path.isfile(path):
        log.warning("physics VMD not found: %s", path)
        return False
    anim = armature.animation_data or armature.animation_data_create()
    active_before = anim.action
    stash = {
        armature.as_pointer(): (
            armature,
            active_before,
            active_before.use_fake_user if active_before else False,
        )
    }
    if active_before is not None:
        active_before.use_fake_user = True
    track = physics_track_name(label)
    existing = find_bridge_clip(armature, track)
    placed = False
    try:
        anim.action = None
        run_importer(
            path,
            model_scale(settings, armature),
            [armature],
            ACTION_PREFIX + label + "_physics",
            False,
        )
        place_clip(
            armature,
            existing,
            track,
            ACTION_PREFIX + label + "_physics_clip",
            active_before,
        )
        placed = True
    finally:
        release_stash(stash, restore=not placed)
    log.info("baked physics VMD applied as a clip above the PMM clip: %s", path)
    return True
