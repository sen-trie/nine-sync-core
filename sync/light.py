import bpy
import numpy as np
from mathutils import Vector

from ..common.animation import CONSTANT_INTERPOLATION, LINEAR_INTERPOLATION, iter_fcurves
from ..common.constants import ACTION_PREFIX
from ..common.logger import log
from .rigs import ensure_light_rig


def write_light_curves(owner, path, frames, values, interpolation):
    # Seed the curves through Blender to get the normal slot and key defaults.
    setattr(owner, path, values[0])
    owner.keyframe_insert(path, frame=frames[0])
    anim = owner.animation_data
    for curve in iter_fcurves(anim.action, anim.action_slot):
        points = curve.keyframe_points
        seed = points[0]
        defaults = {}
        for field in ("handle_left_type", "handle_right_type", "type", "easing", "interpolation"):
            default = np.empty(1, dtype=np.int32)
            points.foreach_get(field, default)
            defaults[field] = default[0]
        for field in ("amplitude", "back", "period"):
            defaults[field] = getattr(seed, field)

        points.add(len(frames) - 1)
        coordinates = np.empty((len(frames), 2), dtype=np.float32)
        coordinates[:, 0] = frames
        coordinates[:, 1] = values[:, curve.array_index]
        for field in ("co", "handle_left", "handle_right"):
            points.foreach_set(field, coordinates.ravel())
        for field, default in defaults.items():
            points.foreach_set(field, np.full(len(frames), default))
        for field in ("select_control_point", "select_left_handle", "select_right_handle"):
            points.foreach_set(field, np.ones(len(frames), dtype=np.bool_))
        curve.update()
        points.foreach_set("interpolation", interpolation)
    setattr(owner, path, values[-1])


def key_light_bulk(data, light, ordered, frames):
    # Read back the assigned properties so the bulk path uses Blender's RNA values.
    colors = np.empty((len(ordered), 3), dtype=np.float32)
    locations = np.empty_like(colors)
    for index, key in enumerate(ordered):
        data.color = key.color
        light.location = Vector(key.direction).xzy * -1
        colors[index] = data.color
        locations[index] = light.location
    interpolation = np.full(len(frames), LINEAR_INTERPOLATION, dtype=np.int32)
    holds = (frames[:-1] >= 0) & (np.diff(frames) <= 1)
    interpolation[:-1][holds] = CONSTANT_INTERPOLATION
    write_light_curves(data, "color", frames, colors, interpolation)
    write_light_curves(light, "location", frames, locations, interpolation)


# Keys the light directly instead of through a VMD. Keys one frame apart are held
# constant so a cut does not blend; other segments are linear.
def import_light(scene, project, settings):
    root, light = ensure_light_rig(scene, settings)
    ordered = sorted(project.light_keys, key=lambda k: k.frame)
    data = light.data
    # Keying both IDs with no action makes Blender share one between them. Separate
    # actions match what mmd_tools builds for a light.
    for owner, label in ((data, "Light_color"), (light, "Light_loc")):
        anim = owner.animation_data or owner.animation_data_create()
        anim.action = bpy.data.actions.new(ACTION_PREFIX + label)
    # At small counts ordinary insertion is cheap. It also handles replacement
    # semantics when multiple source frames land on the same Blender key.
    frames = np.asarray([key.frame for key in ordered], dtype=np.float32)
    if len(frames) >= 128 and np.all(np.diff(frames) >= 1):
        key_light_bulk(data, light, ordered, frames)
        for owner, label in ((data, "Light_color"), (light, "Light_loc")):
            describe_light_action(owner, label)
        return

    for key in ordered:
        data.color = key.color
        data.keyframe_insert("color", frame=key.frame)
        light.location = Vector(key.direction).xzy * -1
        light.keyframe_insert("location", frame=key.frame)
    for owner, label in ((data, "Light_color"), (light, "Light_loc")):
        anim = owner.animation_data
        action = anim.action if anim else None
        if action is None:
            log.warning("light: '%s' has no action after keying", owner.name)
            continue
        for fcurve in iter_fcurves(action, anim.action_slot):
            points = sorted(fcurve.keyframe_points, key=lambda p: p.co[0])
            for index, point in enumerate(points):
                point.interpolation = "LINEAR"
                if (
                    index + 1 < len(points)
                    and point.co[0] >= 0
                    and points[index + 1].co[0] - point.co[0] <= 1.0
                ):
                    point.interpolation = "CONSTANT"
        describe_light_action(owner, label)


def describe_light_action(owner, label):
    action = owner.animation_data.action
    action.name = ACTION_PREFIX + label
    log.info("light: '%s' action '%s' fcurves=%d",
             owner.name, action.name, len(iter_fcurves(action)))
