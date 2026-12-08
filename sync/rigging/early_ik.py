"""Preserve sleeve branches evaluated before the Suwako auxiliary arm IK goals."""

from ...common.scene_utils import can_edit_armature, edit_armature_bones
from ..rigify import is_converted_rig


PRE_IK = "NineSync Pre-IK"
PRE_IK_SOURCE = "ninesync_pre_ik_source"
PHYSICS_OVERLAY = "ninesync_pre_ik_physics_overlay"
PHYSICS_CONNECTION = "mmd_bone_use_connect"
ARM_GOALS = {side + name for side in "左右" for name in ("腕IK", "ひじIK")}


def auxiliary_link(link, goal):
    if link is None or goal is None or len(link.constraints) != 1:
        return False
    constraint = link.constraints[0]
    return (constraint.type == "IK" and constraint.target == link.id_data and constraint.subtarget == goal.name
            and constraint.chain_count == 1 and not constraint.use_rotation and constraint.pole_target is None
            and not link.mmd_bone.transform_after_dynamics and not goal.mmd_bone.transform_after_dynamics
            and goal.mmd_bone.transform_order > link.mmd_bone.transform_order)


def early_ik_branches(armature, model):
    if (model.name_addressed or not model.path.lower().endswith(".pmx")
            or not ARM_GOALS.intersection(model.bone_names) or is_converted_rig(armature)):
        return ()
    named = {b.mmd_bone.name_j: b for b in armature.pose.bones if not b.is_mmd_shadow_bone}
    branches = []
    for side in "左右":
        upper, lower, arm_goal, elbow_goal = (named.get(side + name) for name in ("腕+", "ひじ+", "腕IK", "ひじIK"))
        if not auxiliary_link(upper, arm_goal) or not auxiliary_link(lower, elbow_goal) or lower.parent != upper:
            continue
        limit = min(arm_goal.mmd_bone.transform_order, elbow_goal.mmd_bone.transform_order)
        for link, chain in ((upper, (upper,)), (lower, (upper, lower))):
            for child in link.children:
                if (child.is_mmd_shadow_bone or not child.bone.use_deform
                        or not link.mmd_bone.transform_order < child.mmd_bone.transform_order < limit
                        or any(not managed_constraint(c, armature) for c in child.constraints)
                        or any(b.mmd_bone.transform_order >= limit or b.mmd_bone.transform_after_dynamics
                               for b in (child, *child.children_recursive))):
                    continue
                branches.append(tuple(b.name for b in (*chain, child)))
    return tuple(branches)


def managed_constraint(constraint, armature):
    return (constraint.name == PRE_IK and constraint.type == "COPY_TRANSFORMS"
            and constraint.target == armature
            and (not constraint.subtarget or constraint.subtarget.startswith(PRE_IK + " ")))


def owned_helpers(armature):
    return {b.get(PRE_IK_SOURCE): b for b in armature.data.bones if PRE_IK_SOURCE in b}


def transform_channels(bone):
    rotation = {"QUATERNION": ("rotation_quaternion", 4), "AXIS_ANGLE": ("rotation_axis_angle", 4)}
    return (("location", 3), rotation.get(bone.rotation_mode, ("rotation_euler", 3)), ("scale", 3))


def parent_sources(branches):
    return {name: parent for branch in branches for parent, name in zip((None, *branch), branch)}


def early_ik_needs_repair(armature, branches):
    if not branches and PHYSICS_OVERLAY not in armature:
        return False
    helpers = owned_helpers(armature)
    parents = parent_sources(branches)
    if helpers.keys() != parents.keys():
        return True
    drivers = armature.animation_data.drivers if armature.animation_data else ()
    paths = {(curve.data_path, curve.array_index) for curve in drivers}
    for name, parent in parents.items():
        source = armature.pose.bones[name]
        helper = armature.pose.bones[helpers[name].name]
        expected_parent = helpers[parent] if parent else source.parent.bone
        if helper.bone.parent != expected_parent or helper.rotation_mode != source.rotation_mode:
            return True
        if any(abs(a - b) > 1e-5 for left, right in zip(helper.bone.matrix_local, source.bone.matrix_local)
               for a, b in zip(left, right)):
            return True
        if any((helper.path_from_id(channel), index) not in paths
               for channel, count in transform_channels(source) for index in range(count)):
            return True
    for branch in branches:
        source = armature.pose.bones[branch[-1]]
        constraint = source.constraints.get(PRE_IK)
        if (constraint is None or not managed_constraint(constraint, armature)
                or constraint.subtarget != helpers[source.name].name
                or constraint.owner_space != "POSE" or constraint.target_space != "POSE" or constraint.mix_mode != "REPLACE"
                or (constraint.path_from_id("influence"), 0) not in paths):
            return True
    return bool(branches) != (PHYSICS_OVERLAY in armature)


def add_property_variable(driver, name, target, path):
    variable = driver.variables.new()
    variable.name = name
    variable.type = "SINGLE_PROP"
    variable.targets[0].id = target
    variable.targets[0].data_path = path


def set_physics_overlay(armature, active):
    if PHYSICS_OVERLAY in armature and armature[PHYSICS_OVERLAY] != active:
        armature[PHYSICS_OVERLAY] = active
        armature.update_tag()


def install_early_ik(armature, branches):
    remove_early_ik(armature)
    if not branches:
        return
    armature[PHYSICS_OVERLAY] = False
    names = {}
    with edit_armature_bones(armature) as bones:
        for name, parent in parent_sources(branches).items():
            source = bones[name]
            helper = bones.new(PRE_IK + " " + name)
            helper[PRE_IK_SOURCE] = name
            helper.parent = bones[names[parent]] if parent else source.parent
            helper.head, helper.tail, helper.roll = source.head, source.tail, source.roll
            helper.use_connect = source.use_connect
            helper.inherit_scale = source.inherit_scale
            helper.use_inherit_rotation = source.use_inherit_rotation
            helper.use_local_location = source.use_local_location
            helper.use_deform = False
            helper.hide = True
            names[name] = helper.name
    for name, helper_name in names.items():
        source, helper = armature.pose.bones[name], armature.pose.bones[helper_name]
        helper[PRE_IK_SOURCE] = name
        helper.is_mmd_shadow_bone = True
        helper.mmd_shadow_bone_type = "SHADOW"
        helper.rotation_mode = source.rotation_mode
        for channel, count in transform_channels(source):
            for index in range(count):
                driver = helper.driver_add(channel, index).driver
                driver.type = "AVERAGE"
                add_property_variable(driver, "channel", armature, source.path_from_id(channel) + f"[{index}]")
    for branch in branches:
        source = armature.pose.bones[branch[-1]]
        constraint = source.constraints.new("COPY_TRANSFORMS")
        constraint.name = PRE_IK
        constraint.target = armature
        constraint.subtarget = names[source.name]
        constraint.owner_space = constraint.target_space = "POSE"
        driver = constraint.driver_add("influence").driver
        # MMD Tools adds this backup to a dynamic bone when it disconnects it
        # during Build. Its root flag does not tag the evaluated object for drivers.
        variable = driver.variables.new()
        variable.name = "physics_connection"
        variable.type = "SINGLE_PROP"
        connection = variable.targets[0]
        connection.id_type = "ARMATURE"
        connection.id = armature.data
        connection.data_path = source.bone.path_from_id() + f'["{PHYSICS_CONNECTION}"]'
        connection.use_fallback_value = True
        connection.fallback_value = -1
        add_property_variable(driver, "overlay", armature, f'["{PHYSICS_OVERLAY}"]')
        driver.expression = "1 - max(physics_connection >= 0, overlay)"


def remove_early_ik(armature):
    if PHYSICS_OVERLAY not in armature:
        return
    helpers = owned_helpers(armature)
    for bone in armature.pose.bones:
        constraint = bone.constraints.get(PRE_IK)
        if constraint is not None and managed_constraint(constraint, armature):
            constraint.driver_remove("influence")
            bone.constraints.remove(constraint)
    if not helpers or can_edit_armature(armature):
        if armature.animation_data:
            drivers = armature.animation_data.drivers
            helper_paths = tuple(armature.pose.bones[b.name].path_from_id() + "." for b in helpers.values())
            for curve in tuple(drivers):
                names = {v.name for v in curve.driver.variables}
                helper_driver = (curve.data_path.startswith((*helper_paths, f'pose.bones["{PRE_IK} '))
                                 and "channel" in names)
                constraint_driver = (curve.data_path.endswith(f'.constraints["{PRE_IK}"].influence')
                                     and "overlay" in names)
                if helper_driver or constraint_driver:
                    drivers.remove(curve)
        if helpers:
            names = tuple(helper.name for helper in helpers.values())
            with edit_armature_bones(armature) as bones:
                for name in names:
                    bones.remove(bones[name])
        del armature[PHYSICS_OVERLAY]
