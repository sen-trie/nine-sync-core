from typing import NamedTuple

from ...common.constants import TWIST_AIM
from ...common.logger import log
from ..motion import ik_switches


TWIST_BASES = ("左/腕", "右/腕", "左/ひじ", "右/ひじ")


class TwistAim(NamedTuple):
    link: object
    ik: object
    goal: object
    keyed: bool


def uses_goal_toggle(curve, goal):
    variables = curve.driver.variables
    if len(variables) != 1:
        return False
    variable = variables[0]
    target = variable.targets[0]
    return (variable.type == "SINGLE_PROP" and target.id == goal.id_data
            and target.data_path == goal.path_from_id("mmd_ik_toggle")
            and (curve.driver.type == "AVERAGE"
                 or (curve.driver.type == "SCRIPTED" and curve.driver.expression == variable.name)))


def twist_aims(armature, model):
    bases = [base for base in TWIST_BASES if base + "T" in model.bone_names]
    if not bases or armature is None or armature.pose is None:
        return []
    names = {bone.mmd_bone.name_j: bone for bone in armature.pose.bones
             if hasattr(bone, "mmd_bone") and not getattr(bone, "is_mmd_shadow_bone", False)}
    keyed_goals = {model.bone_names[model.constraints[index]] for index in ik_switches(model)
                   if 0 <= model.constraints[index] < len(model.bone_names)}
    anim = armature.animation_data
    drivers = {curve.data_path: curve for curve in anim.drivers} if anim is not None else {}
    result = []
    for base in bases:
        link = names.get(base + "T")
        tip = names.get(base + "T先")
        goal = names.get(base + "TIK")
        if link is None or tip is None or goal is None or tip.parent != link:
            continue
        if link.parent != names.get(base + "D") or link.parent is None:
            continue
        if ((link.bone.tail_local - tip.bone.head_local).length > 1e-4
                or (tip.bone.head_local - goal.bone.head_local).length > 1e-4
                or link in goal.parent_recursive):
            continue
        constraints = [constraint for constraint in link.constraints if constraint.name != TWIST_AIM]
        if len(constraints) != 1:
            continue
        ik = constraints[0]
        if (ik.type != "IK" or ik.target != armature or ik.subtarget != goal.name
                or ik.chain_count != 1 or not ik.use_tail or ik.use_rotation or ik.pole_target is not None
                or ik.mute or link.mmd_bone.enabled_fixed_axis
                or link.use_ik_limit_x or link.use_ik_limit_y or link.use_ik_limit_z
                or link.lock_ik_x or link.lock_ik_y or link.lock_ik_z):
            continue
        driver = drivers.get(ik.path_from_id("influence"))
        if driver is not None and not uses_goal_toggle(driver, goal):
            continue
        result.append(TwistAim(link, ik, goal, base + "TIK" in keyed_goals and driver is None))
    return result


def aim_driver(aim):
    animation = aim.id_data.animation_data
    return animation.drivers.find(aim.path_from_id("influence")) if animation else None


def valid_aim(aim, candidate):
    return (aim is not None and aim.type == "DAMPED_TRACK"
            and aim.target == candidate.ik.target and aim.subtarget == candidate.goal.name
            and aim.track_axis == "TRACK_Y")


def twist_aim_needs_repair(candidate):
    aim = candidate.link.constraints.get(TWIST_AIM)
    if aim is None:
        return True
    if not valid_aim(aim, candidate):
        return False
    driver = aim_driver(aim)
    if driver is None:
        return not candidate.keyed
    return candidate.keyed and uses_goal_toggle(driver, candidate.goal)


def install_twist_aims(armature, candidates):
    repaired = 0
    for candidate in candidates:
        if not twist_aim_needs_repair(candidate):
            continue
        constraints = candidate.link.constraints
        aim = constraints.get(TWIST_AIM)
        if aim is None:
            aim = constraints.new("DAMPED_TRACK")
            aim.name = TWIST_AIM
            aim.target = armature
            aim.subtarget = candidate.goal.name
            aim.track_axis = "TRACK_Y"
        aim.influence = candidate.ik.influence
        # The ordinary IK remains in the stack for MMD Tools' control and switches.
        # Tracking first supplies the shortest swing if the IK solver drops it
        # near a half-turn where its target and tail point in opposite directions.
        if candidate.keyed:
            if aim_driver(aim) is not None:
                aim.driver_remove("influence")
        elif aim_driver(aim) is None:
            driver = aim.driver_add("influence").driver
            variable = driver.variables.new()
            variable.name = "enabled"
            variable.targets[0].id = armature
            variable.targets[0].data_path = candidate.goal.path_from_id("mmd_ik_toggle")
            driver.expression = "enabled"
        repaired += 1
    if repaired:
        log.info("Twist aims repaired on '%s': %d", armature.name, repaired)


def remove_twist_aims(armature):
    for bone in armature.pose.bones:
        aim = bone.constraints.get(TWIST_AIM)
        if aim is not None and aim.type == "DAMPED_TRACK":
            if aim_driver(aim) is not None:
                aim.driver_remove("influence")
            bone.constraints.remove(aim)
