import math

import bpy
from mathutils import Matrix, Quaternion, Vector

from ...common.animation import is_bridge_action, iter_fcurves, remove_action, restore_points, rewrite_fcurve, snapshot_outside
from ...common.constants import ACTION_PREFIX
from ..clips import clear_empty_clip, find_bridge_clip, place_clip
from ..scale import (
    PLACEMENT_KEY, PLACEMENT_PARENT_CONSTRAINT, PLACEMENT_ROTATION_MODE, PLACEMENT_SCALE_KEY,
)
from .studio_opacity import OPACITY, OPACITY_PATH, animates_opacity, apply_opacity, clear_opacity
from ..sync_state import rig_layout


TRACK = ACTION_PREFIX + "Studio_Placement"
PARENT_PREFIX = PLACEMENT_PARENT_CONSTRAINT + " / "
SPAN = "ninesync_placement_span"


def keyed_parents(root):
    return [constraint for constraint in root.constraints if constraint.name.startswith(PARENT_PREFIX)]


def placement_clip(root):
    return find_bridge_clip(root, TRACK)


def artist_rotation(root):
    if root.rotation_mode == "QUATERNION" or root.animation_data is None:
        return False
    anim = root.animation_data
    actions = [(anim.action, anim.action_slot)]
    actions.extend((strip.action, strip.action_slot) for track in anim.nla_tracks for strip in track.strips)
    curves = list(anim.drivers)
    for action, slot in actions:
        if action is not None and not is_bridge_action(action):
            curves.extend(iter_fcurves(action, slot))
    return any(curve.data_path == "rotation_euler" or curve.data_path == "rotation_axis_angle" for curve in curves)


def placement_transform(placement, scale):
    location, angles, size = placement
    x, y, z = map(math.radians, angles)
    rotation = Quaternion((0, 0, 1), -y) @ Quaternion((1, 0, 0), -x) @ Quaternion((0, 1, 0), -z)
    return Vector(location).xzy * scale, rotation, size


def parent_name(index):
    return PARENT_PREFIX + str(index)


def set_parent(root, name, binding):
    constraint = root.constraints.get(name)
    if constraint is not None and constraint.type != "CHILD_OF":
        raise RuntimeError("Studio placement constraint name is already used")
    if binding is None:
        if constraint is not None:
            root.constraints.remove(constraint)
        return None
    object_name, bone_name = binding
    parent = bpy.data.objects.get(object_name)
    if parent is None or (bone_name and (parent.type != "ARMATURE" or bone_name not in parent.pose.bones)):
        raise RuntimeError("Studio placement parent disappeared before sync")
    if constraint is None:
        constraint = root.constraints.new("CHILD_OF")
        constraint.name = name
    constraint.target = parent
    constraint.subtarget = bone_name
    constraint.influence = 1.0
    constraint.mute = False
    # Studio's model-origin parent supplies scale. For a bone parent, remove Blender's rest roll.
    for axis in "xyz":
        setattr(constraint, "use_location_" + axis, bool(bone_name))
        setattr(constraint, "use_rotation_" + axis, bool(bone_name))
    constraint.set_inverse_pending = False
    constraint.inverse_matrix = (
        parent.data.bones[bone_name].matrix_local.to_quaternion().inverted().to_matrix().to_4x4()
        if bone_name else Matrix.Identity(4)
    )
    return constraint


def clear_keyed_placement(root):
    clip = placement_clip(root)
    if clip is not None:
        clear_empty_clip(root, clip, (TRACK,), root.animation_data.action)
        remove_action(clip)
    for constraint in keyed_parents(root):
        root.constraints.remove(constraint)
    if PLACEMENT_ROTATION_MODE in root:
        root.rotation_mode = root[PLACEMENT_ROTATION_MODE]
        del root[PLACEMENT_ROTATION_MODE]
    if OPACITY in root:
        layout = rig_layout(root)
        clear_opacity(root, layout.meshes if layout else ())


def placement_samples(keys, scale, source_frame):
    placements = []
    for key in keys:
        location, rotation, size = placement_transform(key.placement, scale)
        if placements and placements[-1][2].dot(rotation) < 0:
            rotation.negate()
        placements.append((key.frame, location, rotation, size))
    frames, values = [], []
    for index, ((left, loc_a, quat_a, scale_a), (right, loc_b, quat_b, scale_b)) in enumerate(
        zip(placements, placements[1:])
    ):
        frames.append(left)
        values.append((*loc_a, *quat_a, scale_a))
        start = left
        if index == 0:
            # Studio returns the first key until the floor of source time moves past it.
            start = min(right, left + source_frame)
        # A normalized linear quaternion segment approximates slerp closely on short arcs.
        arc = 2 * math.acos(min(1.0, abs(quat_a.dot(quat_b))))
        spans = max(1, math.ceil(arc / math.radians(12)))
        for i in range(0 if index == 0 else 1, spans):
            frame = start + (right - start) * i / spans
            if frame >= right:
                break
            t = (frame - left) / (right - left)
            values.append((*loc_a.lerp(loc_b, t), *quat_a.slerp(quat_b, t), scale_a + (scale_b - scale_a) * t))
            frames.append(frame)
    frame, location, rotation, size = placements[-1]
    return frames + [frame], values + [(*location, *rotation, size)]


def write_opacity(curves, keys, source_frame):
    frames = [key.frame for key in keys]
    values = [key.opacity for key in keys]
    if len(keys) > 1:
        start = frames[0] + source_frame
        if start < frames[1]:
            between = (start - frames[0]) / (frames[1] - frames[0])
            frames.insert(1, start)
            values.insert(1, values[0] + (values[1] - values[0]) * between)
    curve = curves.new(OPACITY_PATH)
    rewrite_fcurve(curve, frames, values)
    curve.keyframe_points[0].interpolation = "CONSTANT"


def write_keyed_placement(root, keys, scale, bindings, source_frame):
    frames, values = placement_samples(keys, scale, source_frame)
    span = (frames[0], frames[-1])
    anim = root.animation_data_create()
    before, before_slot = anim.action, anim.action_slot
    old = placement_clip(root)
    if old is not None and before == old:
        before, before_slot = None, None
    old_span = old.get(SPAN, span) if old is not None else span
    kept = snapshot_outside([root], min(span[0], old_span[0]), max(span[1], old_span[1]),
                            {root.as_pointer(): old}) if old is not None else []
    opacity_enabled = animates_opacity(keys)
    if opacity_enabled:
        apply_opacity(root, rig_layout(root).meshes, keys[0].opacity)
    elif OPACITY in root:
        clear_opacity(root, rig_layout(root).meshes)
    action = bpy.data.actions.new(TRACK)
    action[SPAN] = span
    slot = action.slots.new(id_type="OBJECT", name=root.name)
    curves = action.layers.new("Placement").strips.new(type="KEYFRAME").channelbag(slot, ensure=True).fcurves
    if opacity_enabled:
        write_opacity(curves, keys, source_frame)
    set_parent(root, PLACEMENT_PARENT_CONSTRAINT, None)
    targets = {parent: parent_name(index) for index, parent in enumerate(dict.fromkeys(
        parent for parent in bindings if parent is not None
    ))}
    for parent, name in targets.items():
        constraint = set_parent(root, name, parent)
        curve = curves.new(constraint.path_from_id("influence"))
        last = None
        for key, binding in zip(keys, bindings):
            active = float(binding == parent)
            if active != last:
                point = curve.keyframe_points.insert(key.frame, active, options={"FAST"})
                point.interpolation = "CONSTANT"
                last = active
        curve.update()
    for constraint in keyed_parents(root):
        if constraint.name not in targets.values():
            root.constraints.remove(constraint)
    if PLACEMENT_ROTATION_MODE not in root:
        root[PLACEMENT_ROTATION_MODE] = root.rotation_mode
    root.rotation_mode = "QUATERNION"
    columns = list(zip(*values))
    for path, indices in (("location", range(3)), ("rotation_quaternion", range(3, 7)), ("scale", (7, 7, 7))):
        for axis, index in enumerate(indices):
            curve = curves.new(path, index=axis)
            rewrite_fcurve(curve, frames, columns[index])
            if len(curve.keyframe_points) > 1:
                curve.keyframe_points[0].interpolation = "CONSTANT"
    try:
        anim.action, anim.action_slot = action, slot
        if kept:
            restore_points(kept)
        clip = place_clip(root, old, TRACK, TRACK, before)
        for track in anim.nla_tracks:
            if track.name == TRACK:
                for strip in track.strips:
                    if strip.action == clip:
                        strip.frame_start = clip.frame_range[0]
                        strip.extrapolation = "HOLD"
    finally:
        anim.action = before
        if before_slot is not None:
            anim.action_slot = before_slot


def apply_studio_placement(root, model, scale, plan, source_frame):
    if model.placement_keys:
        write_keyed_placement(root, model.placement_keys, scale, plan.binding, source_frame)
    else:
        clear_keyed_placement(root)
        set_parent(root, PLACEMENT_PARENT_CONSTRAINT, plan.binding)
        location, rotation, size = placement_transform(model.placement, scale)
        root.matrix_basis = Matrix.LocRotScale(location, rotation, (size,) * 3)
        root[PLACEMENT_SCALE_KEY] = size
    root[PLACEMENT_KEY] = plan.fingerprint
    bpy.context.view_layer.update()
