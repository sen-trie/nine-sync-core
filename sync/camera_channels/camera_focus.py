import bpy

from ...common.animation import bind_slot, frame_span, remove_action, restore_points, rewrite_fcurve, snapshot_outside
from ...common.constants import CAMERA_FOCUS_TRACK, PMM_FPS
from ..clips import clear_empty_clip, find_bridge_clip, place_clip
from ..retime import retime_factor
from ..rigs import ensure_camera_rig
from ..scale import current_scale
from ..mmdx12.studio_focus import sample_focus


FOCUS_DISTANCE = "dof.focus_distance"
PREVIOUS_FOCUS_OBJECT = "ninesync_previous_focus_object"


def apply_focus_target(owner, manual):
    if manual:
        if owner.dof.focus_object is not None:
            owner[PREVIOUS_FOCUS_OBJECT] = owner.dof.focus_object
            owner.dof.focus_object = None
    elif PREVIOUS_FOCUS_OBJECT in owner:
        if owner.dof.focus_object is None:
            owner.dof.focus_object = owner[PREVIOUS_FOCUS_OBJECT]
        del owner[PREVIOUS_FOCUS_OBJECT]


def import_camera_focus(scene, project, settings, planned):
    _, camera = ensure_camera_rig(scene, settings, rebuild=False)
    owner = camera.data
    anim = owner.animation_data_create()
    before, before_slot = anim.action, anim.action_slot
    old_clip = find_bridge_clip(owner, CAMERA_FOCUS_TRACK)
    keys = project.focus_keys
    scale = current_scale(settings)
    if any(key.mode != "manual" for key in keys):
        low, high = planned.frame_range
        frames, values = sample_focus(scene, camera, project, settings, low, high, scale,
                                      PMM_FPS * retime_factor(scene, settings))
    else:
        frames = [key.frame for key in keys]
        values = [key.distance * scale for key in keys]
        low, high = frame_span(frames)
    saved_span = planned.before[1] if planned.before else None
    if not saved_span and old_clip is not None and not keys:
        saved_span = old_clip.frame_range
    if saved_span:
        low, high = min(low, saved_span[0]), max(high, saved_span[1])
    saved = snapshot_outside([owner], low, high, {owner.as_pointer(): old_clip})
    if not keys and not saved:
        clear_empty_clip(owner, old_clip, (CAMERA_FOCUS_TRACK,), before)
        if old_clip is not None and old_clip.users == 0:
            remove_action(old_clip)
        apply_focus_target(owner, False)
        return

    action = bpy.data.actions.new(CAMERA_FOCUS_TRACK)
    anim.action = action
    try:
        if keys:
            curve = action.fcurve_ensure_for_datablock(owner, FOCUS_DISTANCE, index=0)
            rewrite_fcurve(curve, frames, values)
        restore_points(saved)
        clip = place_clip(owner, old_clip, CAMERA_FOCUS_TRACK, CAMERA_FOCUS_TRACK, before)
        for track in anim.nla_tracks:
            if track.name == CAMERA_FOCUS_TRACK:
                for strip in track.strips:
                    if strip.action == clip:
                        strip.extrapolation = "HOLD"
        apply_focus_target(owner, bool(keys))
    finally:
        # The imported NLA clip is separate from any artist-authored active action.
        if anim.action != before:
            anim.action = before
        if before is not None and before_slot is not None:
            anim.action_slot = before_slot
        elif before is not None:
            bind_slot(owner, before)
