import bpy

from ...common.logger import log
from ...common.timing import count, phase


# mmd_tools' name for the constraint that carries a bone's rotation grant (付与).
GRANT_ROTATION = "mmd_additional_rotation"


# The share of a pose bone's rotation grant that mmd_tools cannot copy exactly, or None.
# MMD hands on slerp(identity, source, share), but mmd_tools' Transformation constraint
# scales the source's Euler angles. That is exact for a share of 1 and drifts little for
# the cancel shares below 0, but a share between 0 and 1 of a rotation near the Euler
# gimbal (a NEO 首かしげ at about 90 degrees, halved onto the neck and head) comes out
# as an unrelated rotation and the head spins round in one frame.
def partial_grants(armature):
    if armature is None or armature.pose is None:
        return
    bones = armature.pose.bones
    bone_ids = None
    for bone in bones:
        if getattr(bone, "is_mmd_shadow_bone", False):
            continue
        mmd_bone = getattr(bone, "mmd_bone", None)
        if mmd_bone is None or not mmd_bone.has_additional_rotation:
            continue
        share = mmd_bone.additional_transform_influence
        if not 0.0 < share < 1.0:
            continue
        source_id = getattr(mmd_bone, "additional_transform_bone_id", None)
        if source_id is None:
            if not mmd_bone.additional_transform_bone:
                continue
        else:
            if source_id < 0:
                continue
            # MMD Tools resolves its name property by scanning the armature.
            # Build the same set of possible sources once for the whole pass.
            if bone_ids is None:
                bone_ids = {
                    getattr(getattr(candidate, "mmd_bone", None), "bone_id", -1)
                    for candidate in bones
                }
            if source_id not in bone_ids:
                continue
        yield bone, share


# True when the armature has a rotation grant that fix_partial_grants rebuilds. Read
# from the PMX bone settings, not the constraints, so the plan's answer does not change
# once the constraints are fixed.
def has_partial_grants(armature):
    return next(partial_grants(armature), None) is not None


def grant_needs_repair(constraint, share):
    if constraint is None:
        return False
    if constraint.type == "COPY_ROTATION":
        return abs(constraint.influence - share) > 1e-6
    return constraint.type == "TRANSFORM" and constraint.map_from == "ROTATION" and constraint.target is not None


# The source grant format affects motion fingerprints. The live constraint may need
# repair independently, for instance after MMD Tools reapplies additional transforms.
def partial_grant_state(armature):
    has_grants = False
    for bone, share in partial_grants(armature):
        has_grants = True
        if grant_needs_repair(bone.constraints.get(GRANT_ROTATION), share):
            return True, True
    return has_grants, False


def configure_rotation_grant(grant, original, share):
    grant.target = original.target
    grant.subtarget = original.subtarget
    grant.target_space = "LOCAL"
    grant.owner_space = "LOCAL"
    grant.mix_mode = "AFTER"
    grant.influence = share
    grant.mute = original.mute


def batch_partial_grants(armatures):
    """Replace sole rotation grants together to avoid validating the rig on every removal."""
    context = bpy.context
    if context.mode != "OBJECT":
        return
    layer = context.view_layer
    candidates = []
    rigs = []
    for armature in sorted(set(armatures), key=lambda rig: rig.name):
        if (armature.library or armature.override_library or armature.data.library
                or layer.objects.get(armature.name) != armature or not armature.visible_get()):
            continue
        animation = armature.animation_data
        # Single removals also remove drivers on the old constraint. Leave those
        # armatures on the existing repair path.
        if animation is not None and any(GRANT_ROTATION in curve.data_path for curve in animation.drivers):
            continue
        for bone, share in partial_grants(armature):
            if len(bone.constraints) != 1:
                continue
            old = bone.constraints[0]
            if old.name == GRANT_ROTATION and old.type == "TRANSFORM" and grant_needs_repair(old, share):
                candidates.append((bone, old, share))
                if not rigs or rigs[-1] != armature:
                    rigs.append(armature)
    # Entering and leaving Pose Mode evaluates the scene. Use the batch when
    # several imported rigs would otherwise repeat the full validation.
    if len(rigs) < 2 or len(candidates) < 32:
        return
    selected = list(context.selected_objects)
    active = layer.objects.active
    originals = []
    with phase("rotation_grants_batch"):
        backup = bpy.data.objects.new("NineSync Grant Backup", None)
        try:
            originals = [(bone, backup.constraints.copy(old), share) for bone, old, share in candidates]
            for obj in selected:
                obj.select_set(False)
            for rig in rigs:
                rig.select_set(True)
            layer.objects.active = rigs[0]
            with context.temp_override(selected_pose_bones=[bone for bone, _, _ in originals]):
                if bpy.ops.object.mode_set(mode="POSE") != {"FINISHED"} or not all(rig.mode == "POSE" for rig in rigs):
                    return
                if bpy.ops.pose.constraints_clear("EXEC_DEFAULT", False) != {"FINISHED"}:
                    return
                for bone, old, share in originals:
                    if bone.constraints:
                        raise RuntimeError("Grant batch did not clear the expected bone")
                    grant = bone.constraints.new("COPY_ROTATION", name=GRANT_ROTATION)
                    configure_rotation_grant(grant, old, share)
                    bone.constraints.active = None
        except Exception as error:
            for bone, old, _ in originals:
                current = bone.constraints.get(GRANT_ROTATION)
                if current is not None and current.type == "TRANSFORM":
                    continue
                if current is not None:
                    bone.constraints.remove(current)
                restored = bone.constraints.copy(old)
                restored.name = GRANT_ROTATION
            log.warning("Rotation grant batch reverted; using individual repair: %s", error)
            return
        finally:
            if any(rig.mode == "POSE" for rig in rigs):
                bpy.ops.object.mode_set(mode="OBJECT")
            for rig in rigs:
                rig.select_set(False)
            for obj in selected:
                obj.select_set(True)
            layer.objects.active = active
            bpy.data.objects.remove(backup)
    count("rotation_grants_batched", len(originals))
    count("rotation_grants_changed", len(originals))


# Rebuilds every partial rotation grant as a Copy Rotation (local to local, after the
# bone's own rotation, as mmd_tools orders it) at the share as influence. Blender blends
# a constraint's influence by quaternion slerp, which is MMD's formula exactly. The
# constraint keeps mmd_tools' name and stack place, so mmd_tools' own rebuild (Apply
# Additional Transformation) swaps its Transformation back in rather than adding a
# second grant, and its influence update skips the constraint. Returns how many changed.
def fix_partial_grants(armature):
    if armature is None or armature.pose is None:
        return 0
    changed = 0
    candidates = 0
    count("rotation_grant_bones_scanned", len(armature.pose.bones))
    for bone, share in partial_grants(armature):
        candidates += 1
        constraints = bone.constraints
        old = constraints.get(GRANT_ROTATION)
        if not grant_needs_repair(old, share):
            continue
        if old.type == "COPY_ROTATION":
            old.influence = share
            changed += 1
            continue
        index = list(constraints).index(old)
        grant = constraints.new("COPY_ROTATION")
        try:
            configure_rotation_grant(grant, old, share)
        except Exception:
            constraints.remove(grant)
            raise
        constraints.remove(old)
        grant.name = GRANT_ROTATION
        if index != len(constraints) - 1:
            constraints.move(len(constraints) - 1, index)
        changed += 1
    if changed:
        log.info("rotation grants rebuilt as MMD slerps on '%s': %d", armature.name, changed)
    count("rotation_grant_candidates", candidates)
    count("rotation_grants_changed", changed)
    return changed
