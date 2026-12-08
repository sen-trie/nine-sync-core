"""Disconnect feedback from the evaluated eye chain into the NEO gaze solve."""

from typing import NamedTuple

import bpy
from mathutils import Quaternion

from ...common.animation import create_fcurve, replace_baked_keys
from ...common.logger import log
from ...common.scene_utils import can_edit_armature, edit_armature_bones
from ...common.timing import count
from ..frames import internal_frames, restore_scene_frame
from .gaze_seed import direct_gaze_seed
from .grants import GRANT_ROTATION
from ..leg_ik import SWAP, KeyTrack, basis_quaternion, keep_continuous, rotation_basis, slerp_free
from ..motion import track_bone


DETACHED_GAZE_GRANT = "ninesync_detached_gaze_grant"
GAZE_BONES = ("視線用", "視線用先", "視線IK", "両目", "両目親4")
GAZE_HELPER = "NineSync Gaze Feedback"
GAZE_BAKE_TAG = "ninesync_gaze_feedback"


class GazeRig(NamedTuple):
    owners: tuple
    ik: object
    slot: int


class GazeSource(NamedTuple):
    steps: tuple
    end: int
    link: tuple
    eyes: tuple
    factor: float


def gaze_switch_slot(model):
    if model.name_addressed or not model.path.lower().endswith(".pmx") or GAZE_BONES[2] not in model.bone_names:
        return None
    index = model.bone_names.index(GAZE_BONES[2])
    return model.constraints.index(index) if index in model.constraints else None


def gaze_switch_steps(model, slot):
    steps = []
    for key in model.ik_keys:
        state = key.states[slot] if slot < len(key.states) else 1
        if not steps or steps[-1][1] != state:
            steps.append((key.frame, state))
    return tuple(steps) or ((0, 1),)


def capture_gaze_source(model, factor):
    slot = gaze_switch_slot(model)
    if slot is None:
        return None
    steps = gaze_switch_steps(model, slot)
    if any(model.bone_names.count(name) != 1 for name in (GAZE_BONES[0], GAZE_BONES[3])):
        return None
    link, eyes = (tuple(model.bones[model.bone_names.index(name)]) for name in (GAZE_BONES[0], GAZE_BONES[3]))
    if len(steps) == 1 and steps[0][1] and not any(max(abs(k.rotation[0]), abs(k.rotation[1])) > 1e-7 for k in eyes):
        return None
    return GazeSource(tuple(steps), model.last_frame, link, eyes, factor)


def find_gaze_rig(armature, model, table, aliases):
    slot = gaze_switch_slot(model)
    if slot is None:
        return None
    indices = []
    for name in GAZE_BONES:
        if model.bone_names.count(name) != 1:
            return None
        indices.append(model.bone_names.index(name))
    link, tip, goal, eyes, eye_parent = (
        track_bone(table, index, name, aliases) for index, name in zip(indices, GAZE_BONES)
    )
    if any(bone is None for bone in (link, tip, goal, eyes, eye_parent)):
        return None
    if tip.parent != link or link.parent != eye_parent.parent or eye_parent not in eyes.parent_recursive:
        return None
    append = eye_parent.mmd_bone
    if (not append.has_additional_rotation or append.has_additional_location
            or append.additional_transform_bone_id != link.mmd_bone.bone_id
            or append.additional_transform_influence != 0.25):
        return None
    ik = next((c for c in link.constraints if c.type == "IK" and c.target == armature
               and c.subtarget == goal.name and c.chain_count == 1), None)
    if ik is None:
        return None
    for bone in (link, tip, goal):
        grant = bone.constraints.get(GRANT_ROTATION)
        metadata = bone.mmd_bone
        if (grant is None or grant.type != "TRANSFORM" or grant.map_from != "ROTATION"
                or metadata.additional_transform_bone_id != eyes.mmd_bone.bone_id
                or not metadata.has_additional_rotation or metadata.has_additional_location
                or metadata.additional_transform_influence != 1.0):
            return None
        shadow = armature.pose.bones.get(grant.subtarget)
        proxy = shadow.constraints.get("mmd_tools_at_dummy") if shadow is not None else None
        if proxy is None or proxy.type != "COPY_TRANSFORMS" or proxy.target != armature:
            return None
        dummy = armature.pose.bones.get(proxy.subtarget)
        if (dummy is None or dummy.parent != eyes or not dummy.is_mmd_shadow_bone
                or not shadow.is_mmd_shadow_bone):
            return None
    return GazeRig((link, tip, goal), ik, slot)


def planned_gaze_bake(armature, rig, model):
    source = getattr(model, "gaze_source", None) or capture_gaze_source(model, 1.0)
    if source is None or rig.ik.mute or not rig.ik.use_tail or rig.ik.use_rotation:
        return None
    if len(source.steps) == 1 and source.steps[0][1] and not rig.owners[2].mmd_ik_toggle:
        return None
    helper = armature.pose.bones.get(GAZE_HELPER)
    if (helper is not None and not helper.get(GAZE_BAKE_TAG)) or (
        helper is None and not can_edit_armature(armature)
    ):
        return None
    for bone in rig.owners:
        constraint = bone.constraints.get(GAZE_HELPER)
        if constraint is not None and not uses_gaze_helper(armature, constraint, helper):
            return None
    animation = armature.animation_data
    if animation is not None and animation.drivers.find(rig.ik.path_from_id("influence")) is not None:
        return None
    steps = gaze_switch_steps(model, rig.slot)
    # Retiming extremely close switches can merge distinct states.
    if [state for _, state in source.steps] != [state for _, state in steps]:
        return None
    return source, steps


def gaze_feedback(armature, rig, model, bake):
    """Plan changes to the feedback edges of a recognized NEO gaze rig."""
    if rig is None:
        return ()
    goal = rig.owners[2]
    detach = bake or (not rig.ik.mute and goal.mmd_ik_toggle
                      and all(rig.slot < len(k.states) and k.states[rig.slot] for k in model.ik_keys))
    changes = []
    for bone in rig.owners:
        grant = bone.constraints[GRANT_ROTATION]
        if detach and grant.target == armature:
            changes.append((bone.name, True))
        elif not detach and grant.target is None and bone.get(DETACHED_GAZE_GRANT) == grant.subtarget:
            changes.append((bone.name, False))
    return tuple(changes)


def apply_gaze_feedback(armature, changes):
    for name, detach in changes:
        bone = armature.pose.bones[name]
        grant = bone.constraints[GRANT_ROTATION]
        if detach:
            # Blender retains the dependency for muted constraints. Clearing the
            # target removes the edge and keeps the constraint available for Clean.
            bone[DETACHED_GAZE_GRANT] = grant.subtarget
            grant.target = None
        else:
            grant.target = armature
            del bone[DETACHED_GAZE_GRANT]
    if changes:
        log.info("NEO gaze: %s %d feedback grants on '%s'",
                 "disconnected" if changes[0][1] else "restored", len(changes), armature.name)


def ensure_gaze_helper(armature):
    helper = armature.pose.bones.get(GAZE_HELPER)
    if helper is None:
        with edit_armature_bones(armature) as bones:
            helper = bones.new(GAZE_HELPER)
            helper.head, helper.tail = (0, 0, 0), (0, 1, 0)
            helper.use_deform = False
        helper = armature.pose.bones[GAZE_HELPER]
        helper[GAZE_BAKE_TAG] = True
        helper.is_mmd_shadow_bone = True
        helper.mmd_shadow_bone_type = "SHADOW"
        helper.bone.hide = True
        helper.rotation_mode = "QUATERNION"
    return helper


def uses_gaze_helper(armature, constraint, helper):
    return (helper is not None and constraint.type == "COPY_ROTATION"
            and constraint.target == armature and constraint.subtarget == helper.name)


def gaze_curve_paths(armature):
    helper = armature.pose.bones.get(GAZE_HELPER)
    if helper is None or not helper.get(GAZE_BAKE_TAG):
        return set()
    paths = {helper.path_from_id("rotation_quaternion")}
    for bone in armature.pose.bones:
        constraint = bone.constraints.get(GAZE_HELPER)
        if constraint is not None and uses_gaze_helper(armature, constraint, helper):
            paths.add(constraint.path_from_id("influence"))
    return paths


def clear_gaze_constraints(armature):
    helper = armature.pose.bones.get(GAZE_HELPER)
    if helper is None or not helper.get(GAZE_BAKE_TAG):
        return
    for bone in armature.pose.bones:
        constraint = bone.constraints.get(GAZE_HELPER)
        if constraint is not None and uses_gaze_helper(armature, constraint, helper):
            bone.constraints.remove(constraint)


def evaluated_gaze_rotation(armature, name):
    evaluated = armature.evaluated_get(bpy.context.evaluated_depsgraph_get())
    bone = evaluated.pose.bones[name]
    local = evaluated.convert_space(pose_bone=bone, matrix=bone.matrix, from_space="POSE", to_space="LOCAL")
    rest = bone.bone.matrix_local.to_3x3()
    return (SWAP @ rest @ local.to_3x3() @ rest.inverted() @ SWAP).to_quaternion()


def gaze_key_samples(armature, rig, source, steps, model, omit_bones, direct):
    scene = bpy.context.scene
    saved_frame, saved_subframe = scene.frame_current, scene.frame_subframe
    keys = {}
    holds = set()
    active_roll = 0
    tracks = []
    for name, raw in zip((GAZE_BONES[0], GAZE_BONES[3]), (source.link, source.eyes)):
        i = model.bone_names.index(name)
        effective = model.bones[i]
        if i in omit_bones:
            raw = ()
        elif len(effective) == 1 and effective[0] == model.saved_bone_poses.get(i):
            raw = effective
        tracks.append(KeyTrack(raw, 1.0))
    link, eyes = tracks
    start = min(0, source.steps[0][0])
    if source.steps[0][0] > start:
        enabled = source.steps[0][1]
        native = ((start, enabled), *source.steps[1:])
        displayed = ((round(start * source.factor), enabled), *steps[1:])
    else:
        native, displayed = source.steps, steps
    carry = Quaternion()
    last_active_time = last_active_sample = None
    with internal_frames():
        try:
            for i, ((first, enabled), (display_start, _)) in enumerate(zip(native, displayed, strict=True)):
                next_switch = native[i+1][0] if i+1 < len(native) else None
                end = next_switch - 1 if next_switch is not None else max(first, source.end)
                step = ((displayed[i+1][0] - display_start) / (next_switch - first)
                        if next_switch is not None else source.factor)
                if enabled:
                    last_active_time = last_active_sample = None
                    keys[display_start] = Quaternion()
                    if direct is None or not eyes.frames:
                        holds.add(display_start)
                        continue
                    for f in range(first, end + 1):
                        time = display_start + (f - first) * step
                        grant = eyes.at(f)[1] @ slerp_free(Quaternion(), carry, 0.25)
                        sample = direct(time, grant)
                        last_active_time, last_active_sample = time, sample
                        if sample is None:
                            keys[time] = carry = Quaternion()
                        else:
                            carry, keys[time] = sample
                            active_roll += 1
                    holds.add(time)
                    continue
                if i:
                    # Reuse the corrected IK pose at the last displayed source
                    # frame. Some retimed cuts need a seed at a different time.
                    seed = max(displayed[i-1][0], display_start - source.factor)
                    sample = last_active_sample if seed == last_active_time else None
                    if sample is None and direct is not None:
                        sample = direct(seed)
                    if sample is None:
                        whole = int(seed // 1)
                        scene.frame_set(whole, subframe=seed - whole)
                        carry = evaluated_gaze_rotation(armature, rig.owners[0].name)
                        count("gaze_evaluated_seeds")
                    else:
                        carry, _ = sample
                        count("gaze_direct_seeds")
                else:
                    carry = Quaternion()
                for f in range(first, end + 1):
                    time = display_start + (f - first) * step
                    grant = eyes.at(f)[1] @ slerp_free(Quaternion(), carry, 0.25)
                    carry = link.at(f)[1] @ grant
                    keys[time] = grant
                holds.add(time)
        finally:
            if (scene.frame_current, scene.frame_subframe) != (saved_frame, saved_subframe):
                restore_scene_frame(scene, saved_frame, saved_subframe)
    if active_roll:
        count("gaze_active_roll_samples", active_roll)
    return keys, holds, displayed, active_roll


def bake_gaze_feedback(armature, model, table, aliases, omit_bones):
    helper = armature.pose.bones.get(GAZE_HELPER)
    if helper is None or not helper.get(GAZE_BAKE_TAG):
        return
    rig = find_gaze_rig(armature, model, table, aliases)
    bake = planned_gaze_bake(armature, rig, model) if rig is not None else None
    if bake is None:
        clear_gaze_constraints(armature)
        return
    existing = [bone.constraints.get(GAZE_HELPER) for bone in rig.owners]
    muted = [(c, c.mute) for c in existing if c is not None]
    changes = gaze_feedback(armature, rig, model, True)
    source, steps = bake
    always_on = len(steps) == 1 and steps[0][1]
    feedback_paths = gaze_curve_paths(armature)
    created = []
    for constraint, _ in muted:
        constraint.mute = True
    apply_gaze_feedback(armature, changes)
    try:
        if always_on:
            # The previous bridge strip can still carry an off switch while the
            # fresh import is active. Give the native all-on state its own key.
            frame = min(0, steps[0][0])
            curve = create_fcurve(armature, rig.ik.path_from_id("influence"), 0, rig.owners[0].name, frame)
            if curve is not None:
                replace_baked_keys(curve, [frame], [1.0], {frame})
        direct = direct_gaze_seed(armature, rig.owners[0], rig.owners[2], rig.ik, feedback_paths)
        keys, holds, displayed, active_roll = gaze_key_samples(armature, rig, source, steps, model, omit_bones, direct)
        if always_on and not active_roll:
            clear_gaze_constraints(armature)
            return
        frames = sorted(keys)
        basis = rotation_basis(helper)
        quats = keep_continuous([basis_quaternion(basis, keys[frame]) for frame in frames])
        path = helper.path_from_id("rotation_quaternion")
        for axis in range(4):
            curve = create_fcurve(armature, path, axis, helper.name, frames[0])
            if curve is None:
                raise RuntimeError("Could not create a NEO gaze feedback curve")
            replace_baked_keys(curve, frames, [q[axis] for q in quats], holds)
        for index, (bone, constraint) in enumerate(zip(rig.owners, existing, strict=True)):
            if constraint is None:
                if always_on and index:
                    continue
                grant = list(bone.constraints).index(bone.constraints[GRANT_ROTATION])
                constraint = bone.constraints.new("COPY_ROTATION", name=GAZE_HELPER)
                created.append((bone, constraint))
                constraint.target = armature
                constraint.subtarget = helper.name
                constraint.target_space = "LOCAL_OWNER_ORIENT"
                constraint.owner_space = "LOCAL"
                constraint.mix_mode = "AFTER"
                bone.constraints.move(len(bone.constraints) - 1, grant + 1)
            if index:
                switches, enabled = zip(*displayed, strict=True)
                influence = create_fcurve(armature, constraint.path_from_id("influence"), 0, bone.name, switches[0])
                if influence is None:
                    raise RuntimeError("Could not key a NEO gaze feedback constraint")
                replace_baked_keys(influence, switches, [float(not state) for state in enabled], set(switches))
            constraint.mute = False
    except Exception:
        apply_gaze_feedback(armature, [(name, False) for name, _ in changes])
        for bone, constraint in created:
            bone.constraints.remove(constraint)
        for constraint, old_mute in muted:
            constraint.mute = old_mute
        raise
    log.info("NEO gaze: baked %d feedback samples on '%s'", len(frames), armature.name)


def restore_gaze_feedback(armature):
    clear_gaze_constraints(armature)
    for bone in armature.pose.bones:
        subtarget = bone.get(DETACHED_GAZE_GRANT)
        if not subtarget:
            continue
        grant = bone.constraints.get(GRANT_ROTATION)
        if grant is not None and grant.type == "TRANSFORM" and grant.target is None and grant.subtarget == subtarget:
            grant.target = armature
        del bone[DETACHED_GAZE_GRANT]
    helper = armature.pose.bones.get(GAZE_HELPER)
    if helper is not None and helper.get(GAZE_BAKE_TAG) and can_edit_armature(armature):
        with edit_armature_bones(armature) as bones:
            bones.remove(bones[GAZE_HELPER])
