"""Sample an unconstrained one-link gaze seed from the imported action."""

from mathutils import Matrix, Quaternion, Vector

from ...common.animation import is_bridge_action, iter_fcurves
from .grants import GRANT_ROTATION
from ..leg_ik import SWAP


def neutral_grant_source(armature, constraint):
    """Return the source of a generated grant that is inert at identity."""
    if (constraint.name != GRANT_ROTATION or constraint.target != armature
            or constraint.target_space != "LOCAL" or constraint.owner_space != "LOCAL"):
        return None
    if constraint.type == "COPY_ROTATION":
        if constraint.mix_mode != "AFTER":
            return None
    elif constraint.type == "TRANSFORM":
        if (constraint.map_from != "ROTATION" or constraint.map_to != "ROTATION"
                or constraint.mix_mode_rot != "AFTER"):
            return None
        for axis in "xyz":
            if any(getattr(constraint, f"{side}_min_{axis}_rot") !=
                   -getattr(constraint, f"{side}_max_{axis}_rot") for side in ("from", "to")):
                return None
    else:
        return None
    target = armature.pose.bones.get(constraint.subtarget)
    if target is None:
        return None
    if not target.is_mmd_shadow_bone:
        return target, ()
    proxy = target.constraints.get("mmd_tools_at_dummy")
    if (proxy is None or len(target.constraints) != 1 or proxy.type != "COPY_TRANSFORMS"
            or proxy.target != armature or proxy.target_space != "POSE"
            or proxy.owner_space != "POSE" or proxy.mix_mode != "REPLACE" or proxy.influence != 1.0):
        return None
    dummy = armature.pose.bones.get(proxy.subtarget)
    if (dummy is None or not dummy.is_mmd_shadow_bone or dummy.parent is None
            or dummy.constraints or target.parent != dummy.parent.parent
            or dummy.bone.matrix_local != target.bone.matrix_local
            or any(not b.bone.use_inherit_rotation or b.bone.inherit_scale != "FULL" for b in (dummy, target))):
        return None
    return dummy.parent, (dummy, target)


def direct_gaze_seed(armature, link, goal, ik, feedback_paths):
    """Find a sampler when both pose paths can be reconstructed from action channels."""
    if (link.parent is None or ik.ik_type != "COPY_POSE" or ik.pole_target is not None or not ik.use_location
            or ik.iterations < 32 or link.ik_stretch
            or any((link.lock_ik_x, link.lock_ik_y, link.lock_ik_z,
                    link.use_ik_limit_x, link.use_ik_limit_y, link.use_ik_limit_z))):
        return None
    anim = armature.animation_data
    if (anim is None or anim.action is None or anim.drivers or anim.use_tweak_mode
            or anim.action_blend_type != "REPLACE" or anim.action_influence != 1.0):
        return None
    strips = []
    for track in anim.nla_tracks:
        if track.is_solo:
            return None
        if track.mute:
            continue
        for strip in track.strips:
            if strip.mute:
                continue
            if not is_bridge_action(strip.action):
                return None
            strips.append(strip)

    skeleton = {link, goal, *link.parent_recursive, *goal.parent_recursive}
    pending = list(skeleton)
    bones = set()
    neutral = set()
    proxies = set()
    dependencies = {}
    while pending:
        bone = pending.pop()
        if bone in bones:
            continue
        bones.add(bone)
        for c in bone.constraints:
            if c == ik or c.mute or (c.type == "TRANSFORM" and c.name == GRANT_ROTATION and c.target is None):
                continue
            grant = neutral_grant_source(armature, c)
            if grant is None:
                return None
            source, helpers = grant
            if source in skeleton:
                return None
            neutral.add(source)
            dependencies.setdefault(bone, set()).add(source)
            proxies.update(helpers)
            pending.append(source)

    # All of the grant inputs must become neutral starting from real key
    # channels. A feedback loop can retain a pose even with neutral keys.
    remaining = set(neutral)
    while remaining:
        ready = {bone for bone in remaining if not (dependencies.get(bone, set()) & remaining)}
        if not ready:
            return None
        remaining.difference_update(ready)
    examined = bones | proxies
    for bone in armature.pose.bones:
        for c in bone.constraints:
            if c == ik or c.type not in {"IK", "SPLINE_IK"} or c.mute:
                continue
            tip = bone.parent if c.type == "IK" and not c.use_tail else bone
            if tip is None:
                continue
            chain = [tip, *tip.parent_recursive]
            if examined.intersection(chain[:c.chain_count or len(chain)]):
                return None

    prefixes = tuple(bone.path_from_id() + "." for bone in examined)
    indexed = {}
    for curve in iter_fcurves(anim.action, anim.action_slot):
        path = curve.data_path
        if path.startswith(prefixes) and not curve.mute and curve.is_valid:
            indexed[path, curve.array_index] = curve
    prior = set()
    for strip in strips:
        for curve in iter_fcurves(strip.action, strip.action_slot):
            path = curve.data_path
            if path.startswith(prefixes):
                prior.add(path)
    animated = {path for path, _ in indexed}
    all_paths = prior | animated
    constraint_prefixes = tuple(bone.path_from_id("constraints") + "[" for bone in examined)
    ik_path = ik.path_from_id("influence")
    if any(path.startswith(constraint_prefixes) for path in all_paths - feedback_paths - {ik_path}):
        return None
    for proxy in proxies:
        prefix = proxy.path_from_id() + "."
        if any(path.startswith(prefix) for path in all_paths) or proxy.matrix_basis != Matrix.Identity(4):
            return None
    transforms = {}
    for bone in bones:
        if bone.rotation_mode != "QUATERNION" or tuple(bone.scale) != (1.0, 1.0, 1.0):
            return None
        reserved = ("scale", "rotation_euler", "rotation_axis_angle")
        if any(bone.path_from_id(prop) in all_paths for prop in reserved):
            return None
        channels = []
        for prop, value in (("location", bone.location), ("rotation_quaternion", bone.rotation_quaternion)):
            path = bone.path_from_id(prop)
            curves = [indexed.get((path, i)) for i in range(len(value))]
            if path in prior and any(curve is None for curve in curves):
                return None
            channels.append(tuple(curve.evaluate if curve is not None else v for curve, v in zip(curves, value)))
        transforms[bone] = channels
    influence = indexed.get((ik_path, 0))
    if influence is None and (ik.influence != 1.0 or ik_path in prior):
        return None
    start, end = anim.action.frame_range
    axis = Vector((0, 1, 0))
    rest = link.bone.matrix_local
    basis = rest.to_3x3().inverted() @ SWAP
    to_mmd = basis.inverted()

    def sample(frame, grant=None):
        if not start <= frame <= end or (influence is not None and influence.evaluate(frame) != 1.0):
            return None
        bases = {}
        for bone, (loc, rot) in transforms.items():
            location = Vector([v(frame) if callable(v) else v for v in loc])
            rotation = Quaternion([v(frame) if callable(v) else v for v in rot]).normalized()
            if bone in neutral and (location.length_squared > 1e-14
                                    or max(abs(rotation.x), abs(rotation.y), abs(rotation.z)) > 1e-7):
                return None
            bases[bone] = Matrix.LocRotScale(location, rotation, None)

        poses = {}

        def pose(bone):
            if bone not in poses:
                rest = bone.bone.matrix_local
                parent = bone.parent
                if parent is None:
                    poses[bone] = bone.bone.convert_local_to_pose(bases[bone], rest)
                else:
                    poses[bone] = bone.bone.convert_local_to_pose(
                        bases[bone], rest, parent_matrix=pose(parent), parent_matrix_local=parent.bone.matrix_local,
                    )
            return poses[bone]

        link_pose = pose(link)
        authored = link_pose.to_quaternion()
        direction = authored @ axis
        target = pose(goal).translation - link_pose.translation
        if target.length_squared < 1e-12:
            return None
        target.normalize()
        if direction.dot(target) < -0.999:
            return None
        solved = direction.rotation_difference(target) @ authored
        correction = Quaternion()
        if grant is not None:
            guide = basis @ grant.to_matrix() @ to_mmd
            guided_direction = authored @ (guide @ axis)
            if min(direction.dot(guided_direction), guided_direction.dot(target)) < -0.999:
                return None
            # The append changes the direction CCD starts from. The solve picks
            # up the roll of the two direction changes, without the append's twist.
            start_swing = direction.rotation_difference(guided_direction)
            guided = guided_direction.rotation_difference(target) @ start_swing @ authored
            _, roll = (solved.inverted() @ guided).to_swing_twist("Y")
            # The change from Blender's axes to the PMM basis reflects the rotation.
            correction = Quaternion(to_mmd @ axis, -roll)
            solved = guided
        matrix = solved.to_matrix().to_4x4()
        matrix.translation = link_pose.translation
        parent = link.parent
        local = link.bone.convert_local_to_pose(
            matrix, rest, parent_matrix=pose(parent), parent_matrix_local=parent.bone.matrix_local, invert=True,
        )
        return (to_mmd @ local.to_3x3() @ basis).to_quaternion(), correction

    return sample
