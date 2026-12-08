import bisect
import math
from functools import lru_cache
from struct import Struct
from typing import NamedTuple

from mathutils import Matrix, Quaternion, Vector

from ..common.animation import create_fcurve, find_fcurve, frame_runs, replace_baked_keys, rewrite_fcurve
from ..common.logger import log
from ..pmm import curve_values
from .rigging.leg_ik_native import path_transform, solve_batch, transform_point
from .motion import ik_switches, table_aliases, track_bone


# Blender and MMD differ by swapping the Y and Z axes, so a rotation crosses over by
# conjugating its matrix with this one.
SWAP = Matrix(((1.0, 0.0, 0.0), (0.0, 0.0, 1.0), (0.0, 1.0, 0.0)))
KNEE_AXIS = Vector((1.0, 0.0, 0.0))
# MMD's IK loop defaults, used when a rig carries no value of its own: the usual pass
# count, and the widest turn one step may make (2.0 radians). find_leg_chains reads the
# model's own PMX values.
IK_ITERATIONS = 40
IK_STEP_LIMIT = 2.0
# Past this many passes a leg that has not closed on its target never will.
IK_ITERATIONS_MAX = 255

# The matrix, pivot and authored pose components are single precision. Pack
# their exact bits for the solver cache, including signed zero.
KNEE_INPUT = Struct("<45f")


def swapped(vector):
    return Vector((vector.x, vector.z, vector.y))


# MMD's bezier of one interpolation curve: the eased share of the way (0-1) at time t,
# found by bisection on the curve's x.
@lru_cache(maxsize=128)
def bezier_x_partitions(x1, x2):
    # The first six bisections always visit this fixed grid. Reuse its X values
    # across times and curves that share the same two X handles.
    samples = (step / 64 for step in range(1, 64))
    return tuple(3 * (1 - s) ** 2 * s * x1 + 3 * (1 - s) * s * s * x2 + s ** 3 for s in samples)


# A full Shuffle dance A foot-IK fit uses 8,335 distinct samples.
@lru_cache(maxsize=16384)
def bezier_ease(x1, y1, x2, y2, t):
    x1, y1, x2, y2 = (v / 127.0 for v in curve_values(x1, y1, x2, y2))
    interval = bisect.bisect_left(bezier_x_partitions(x1, x2), t)
    low, high = interval / 64, (interval + 1) / 64
    for _ in range(18):
        s = (low + high) / 2.0
        x = 3 * (1 - s) ** 2 * s * x1 + 3 * (1 - s) * s * s * x2 + s ** 3
        if x < t:
            low = s
        else:
            high = s
    s = (low + high) / 2.0
    return 3 * (1 - s) ** 2 * s * y1 + 3 * (1 - s) * s * s * y2 + s ** 3


# Quaternion slerp along the shortest arc that, unlike Quaternion.slerp, accepts a share
# outside 0-1: a curve with an undershooting control value eases past either end.
def slerp_free(qa, qb, t):
    if qa.dot(qb) < 0.0:
        qb = Quaternion((-qb.w, -qb.x, -qb.y, -qb.z))
    if 0.0 <= t <= 1.0:
        return qa.slerp(qb, t)
    delta = qa.inverted() @ qb
    angle = delta.angle
    if angle < 1e-9:
        return qa.copy()
    return qa @ Quaternion(delta.axis, angle * t)


# One PMM bone track read the way MMD plays it: location and rotation at any frame, the
# keys' own bezier curves easing each channel and the rotation taking the shortest arc.
class KeyTrack:
    def __init__(self, keys, scale):
        self.keys = keys
        self.frames = [k.frame for k in keys]
        self.scale = scale

    def at(self, frame):
        keys = self.keys
        if not keys:
            return Vector((0.0, 0.0, 0.0)), Quaternion()
        index = bisect.bisect_right(self.frames, frame) - 1
        if index < 0:
            index = 0
        prev = keys[index]
        qa = Quaternion((prev.rotation[3], prev.rotation[0], prev.rotation[1], prev.rotation[2]))
        if index + 1 >= len(keys) or frame <= prev.frame:
            return Vector(prev.location) * self.scale, qa
        nxt = keys[index + 1]
        t = (frame - prev.frame) / (nxt.frame - prev.frame)
        curve = list(nxt.interpolation)
        loc = Vector(
            prev.location[i] + (nxt.location[i] - prev.location[i]) * bezier_ease(*curve[i * 4 : i * 4 + 4], t)
            for i in range(3)
        )
        qb = Quaternion((nxt.rotation[3], nxt.rotation[0], nxt.rotation[1], nxt.rotation[2]))
        return loc * self.scale, slerp_free(qa, qb, bezier_ease(*curve[12:16], t))


class BonePath(NamedTuple):
    bones: tuple
    rest_offsets: tuple
    rest_heads: tuple


def bone_path(pose_bone):
    bones = []
    while pose_bone is not None:
        bones.append(pose_bone)
        pose_bone = pose_bone.parent
    bones.reverse()
    heads = [swapped(bone.bone.head_local) for bone in bones]
    offsets = heads[:1] + [head - parent for parent, head in zip(heads, heads[1:])]
    return BonePath(tuple(bones), tuple(offsets), tuple(tuple(head) for head in heads))


def append_transform(bone):
    mmd = getattr(bone, "mmd_bone", None)
    if mmd is not None and (mmd.has_additional_rotation or mmd.has_additional_location):
        source = bone.id_data.pose.bones.get(mmd.additional_transform_bone)
        if source is not None and source is not bone:
            return source, mmd.additional_transform_influence, mmd.has_additional_rotation, mmd.has_additional_location
    return None


class LocalPoseSampler:
    """Reuse source bone samples across IK paths during one bake."""

    def __init__(self, tracks):
        self.tracks = tracks
        self.bindings = {}
        self.samples = {}
        self.frame = None

    def at(self, bone, frame):
        if self.frame != frame:
            self.frame = frame
            self.samples.clear()
        return self.sample(bone, 0)

    def sample(self, bone, depth):
        key = (bone, depth)
        if key in self.samples:
            return self.samples[key]
        if bone not in self.bindings:
            self.bindings[bone] = self.tracks.get(bone.name), append_transform(bone)
        track, append = self.bindings[bone]
        loc, quat = track.at(self.frame) if track is not None else (Vector(), Quaternion())
        # Include source append transforms up to the same depth as the native
        # sampler. Depth is part of the cache key for recursive grant chains.
        if append is not None and depth < 8:
            source, share, rotation, location = append
            source_loc, source_quat = self.sample(source, depth + 1)
            if rotation:
                quat = quat @ slerp_free(Quaternion(), source_quat, share)
            if location:
                loc = loc + source_loc * share
        self.samples[key] = loc, quat
        return loc, quat


def bone_local(bone, tracks, frame):
    return LocalPoseSampler(tracks).at(bone, frame)


# World position and rotation of the last bone of a chain, in MMD's axes, from the PMM
# tracks (bones the PMM has no track for stay at rest).
def chain_pose(path, tracks, frame, sampler=None):
    if sampler is None:
        sampler = LocalPoseSampler(tracks)
    pos = Vector()
    rot = Quaternion()
    before = rot
    for index, (bone, offset) in enumerate(zip(path.bones, path.rest_offsets)):
        loc, quat = sampler.at(bone, frame)
        if index == 0:
            pos = offset + loc
        else:
            pos = pos + rot @ offset + rot @ loc
        before = rot
        rot = rot @ quat
    return pos, rot, before


class LegPose(NamedTuple):
    hip: Vector
    thigh: Quaternion
    thigh_world: Quaternion
    bend: float
    thigh_vector: Vector
    shin_vector: Vector


@lru_cache(maxsize=32768)
def solve_knee(iterations, limits, inputs):
    return solve_batch(iterations, limits, (inputs,))[0]


class KneeSample(NamedTuple):
    inputs: bytes
    hip: Vector
    parent_rotation: Quaternion
    thigh_vector: Vector
    shin_vector: Vector

    def pose(self, rotation, bend):
        thigh = Quaternion(rotation)
        return LegPose(self.hip, thigh, self.parent_rotation @ thigh, bend, self.thigh_vector, self.shin_vector)


def sample_path(bones, sampler, frame):
    return tuple((tuple(location), tuple(rotation))
                 for bone in bones for location, rotation in (sampler.at(bone, frame),))


# Bake the knee and thigh as FK so Blender's live IK cannot choose a different bend.
class LegChain:
    def __init__(self, thigh, knee, ik_bone, switch_index, knee_range, ankle=None, toe_bone=None, iterations=IK_ITERATIONS, step_limit=IK_STEP_LIMIT):
        self.iterations = iterations
        self.step_limit = step_limit
        self.ankle = ankle
        self.toe_path = bone_path(toe_bone) if toe_bone is not None else None
        self.toe_vector = swapped(ankle.bone.tail_local - ankle.bone.head_local) if ankle is not None else None
        self.thigh = thigh
        self.knee = knee
        self.ik_bone = ik_bone
        self.switch_index = switch_index
        self.foot_constraint = None
        self.toe_constraint = None
        self.toe_switch_index = None
        self.knee_range = knee_range
        self.thigh_path = bone_path(thigh)
        self.ik_path = bone_path(ik_bone)
        self.thigh_vector = swapped(knee.bone.head_local - thigh.bone.head_local)
        self.shin_vector = swapped(knee.bone.tail_local - knee.bone.head_local)
        tips = [child for child in knee.children if (child.bone.head_local - knee.bone.tail_local).length < 1e-4]
        self.foot_bone = ankle if ankle in tips else tips[0] if len(tips) == 1 else None

    def bones(self):
        paths = [self.thigh_path.bones, [self.knee], self.ik_path.bones]
        if self.foot_bone is not None and self.foot_bone != self.ankle:
            paths.append([self.foot_bone])
        if self.toe_path is not None:
            paths.extend(([self.ankle], self.toe_path.bones))
        return paths

    def solve(self, tracks, frame, sampler=None):
        if sampler is None:
            sampler = LocalPoseSampler(tracks)
        sample = self.sample(tracks, frame, sampler)
        return sample.pose(*solve_knee(*self.solve_limits(), sample.inputs))

    def solve_limits(self):
        # MMD raises the minimum pass count for small step limits.
        iterations = max(self.iterations, min(360, int(4 * math.pi / self.step_limit)))
        return iterations, (*self.knee_range, self.step_limit)

    def sample(self, tracks, frame, sampler):
        thigh_path = self.thigh_path
        target_path = self.ik_path
        parent = path_transform(thigh_path.rest_heads[:-1],
                                sample_path(thigh_path.bones[:-1], sampler, frame))
        target_matrix = path_transform(target_path.rest_heads, sample_path(target_path.bones, sampler, frame))
        target = transform_point(target_path.rest_heads[-1], target_matrix)
        thigh_pivot = thigh_path.rest_heads[-1]
        knee_pivot = swapped(self.knee.bone.head_local)
        foot = self.ankle if self.ankle is not None else self.foot_bone
        foot_pivot = swapped(foot.bone.head_local if foot is not None else self.knee.bone.tail_local)
        thigh_location, thigh_rotation = sampler.at(self.thigh, frame)
        knee_location, knee_rotation = sampler.at(self.knee, frame)
        foot_location, foot_rotation = sampler.at(foot, frame) if foot is not None else (Vector(), Quaternion())
        inputs = KNEE_INPUT.pack(*parent, *target, *thigh_pivot, *knee_pivot, *foot_pivot,
                                 *thigh_location, *knee_location, *foot_location,
                                 *thigh_rotation, *knee_rotation, *foot_rotation)
        hip, _, parent_rotation = chain_pose(thigh_path, tracks, frame, sampler)
        return KneeSample(inputs, hip, parent_rotation, self.thigh_vector + knee_location,
                          self.shin_vector + foot_location)

    def solve_frames(self, tracks, frames, sampler):
        samples = {}
        for frame in frames:
            try:
                samples[frame] = self.sample(tracks, frame, sampler)
            except (ValueError, ArithmeticError) as error:
                log.warning("leg IK: frame %s of '%s' left as keyed (%s)", frame, self.thigh.name, error)
        if not samples:
            return {}
        poses = solve_batch(*self.solve_limits(), tuple(sample.inputs for sample in samples.values()))
        return {frame: sample.pose(*pose) for (frame, sample), pose in zip(samples.items(), poses)}

    # The ankle's rotation relative to the knee once the thigh and knee are solved: MMD's
    # one-link toe IK turns the keyed ankle the shortest way so its tip meets the toe IK
    # bone.
    def solve_ankle(self, tracks, frame, pose, sampler=None):
        knee_world = pose.thigh_world @ Quaternion(KNEE_AXIS, pose.bend)
        ankle_pos = pose.hip + pose.thigh_world @ pose.thigh_vector + knee_world @ pose.shin_vector
        track = tracks.get(self.ankle.name)
        keyed = track.at(frame)[1] if track is not None else Quaternion()
        fk_world = knee_world @ keyed
        target, _rot, _parent = chain_pose(self.toe_path, tracks, frame, sampler)
        want = target - ankle_pos
        if want.length < 1e-9:
            return keyed
        swing = (fk_world @ self.toe_vector).normalized().rotation_difference(want.normalized())
        return knee_world.inverted() @ (swing @ fk_world)

def rotation_basis(bone):
    rest = bone.bone.matrix_local.to_3x3()
    return rest.inverted() @ SWAP, rest


# Convert from MMD axes through the pose bone's rest orientation, as MMD Tools
# does when importing a VMD.
def basis_quaternion(basis, local):
    inverse, rest = basis
    return (inverse @ local.to_matrix() @ SWAP @ rest).to_quaternion()


def knee_limits(knee):
    if not (knee.use_ik_limit_x and knee.use_ik_limit_y and knee.use_ik_limit_z):
        return None
    if knee.ik_min_y != knee.ik_max_y or knee.ik_min_z != knee.ik_max_z:
        return None
    low, high = knee.ik_min_x, knee.ik_max_x
    # mmd_tools keeps MMD's smallest bend (0.5 degrees) on the rotation limit, not on the
    # IK limits.
    for constraint in knee.constraints:
        if constraint.type == "LIMIT_ROTATION" and constraint.use_limit_x and not constraint.mute:
            low, high = constraint.min_x, constraint.max_x
            break
    return -high, -low


# The PMX loop count and per-step angle limit of one IK, as mmd_tools stored them: the
# constraint's iterations carry the loop count times the model's loop factor, and the
# angle sits on the bone that owns the constraint (or on the IK bone for a custom IK).
def ik_parameters(armature, knee, ik_bone, constraint):
    iterations, step_limit = IK_ITERATIONS, IK_STEP_LIMIT
    try:
        root = armature.parent
        factor = max(1, int(root.mmd_root.ik_loop_factor)) if root is not None else 1
        iterations = max(1, min(IK_ITERATIONS_MAX, int(round(constraint.iterations / factor))))
        custom = any(c.name.startswith("mmd_ik_limit_custom") for c in ik_bone.constraints)
        owner = ik_bone if custom else knee
        step_limit = float(owner.mmd_bone.ik_rotation_constraint)
        if step_limit <= 0.0:
            step_limit = IK_STEP_LIMIT
    except (AttributeError, ReferenceError, TypeError, ValueError):
        pass
    return iterations, step_limit


# The leg chains of a model: each IK the PMM lists whose Blender constraint is a
# two-bone chain on a knee that bends about X only. Foot IKs of one bone and rigs that
# do not follow mmd_tools' setup are left to Blender's own solver.
def find_leg_chains(armature, model, table):
    chains = []
    aliases = table_aliases(table)
    controls = {}
    for index, bone_index in enumerate(model.constraints):
        if not 0 <= bone_index < len(model.bone_names):
            continue
        name = model.bone_names[bone_index]
        ik_bone = track_bone(table, bone_index, name, aliases)
        if ik_bone is not None:
            controls[ik_bone.name] = index
    for control, index in controls.items():
        ik_bone = armature.pose.bones[control]
        for knee in armature.pose.bones:
            for constraint in knee.constraints:
                if constraint.type != "IK" or constraint.subtarget != ik_bone.name:
                    continue
                if constraint.chain_count != 2 or not constraint.use_tail or knee.parent is None:
                    continue
                limits = knee_limits(knee)
                if limits is None:
                    log.info("leg IK: '%s' is not a hinge knee, left to Blender", knee.name)
                    continue
                ankle = toe_bone = toe_ik = None
                for child in knee.children:
                    for sub in child.constraints:
                        if (sub.type == "IK" and sub.chain_count == 1 and sub.use_tail
                                and sub.subtarget in controls):
                            toe_bone = armature.pose.bones.get(sub.subtarget)
                            ankle = child if toe_bone is not None else None
                            toe_ik = sub if toe_bone is not None else None
                iterations, step_limit = ik_parameters(armature, knee, ik_bone, constraint)
                chain = LegChain(knee.parent, knee, ik_bone, index, limits, ankle, toe_bone, iterations, step_limit)
                chain.foot_constraint = constraint
                if toe_ik is not None:
                    chain.toe_constraint = toe_ik
                    chain.toe_switch_index = controls[toe_ik.subtarget]
                chains.append(chain)
    return chains


# Turns a constraint's influence to 0 over the solved frames and leaves its other keys
# and its value before and after as they were. Blender's solver does not keep a pose it
# is handed: it re-solves the knee on its own and lands away from MMD's, even with the
# ankle already on the target (measured on a pose with the foot far behind: leg overlap
# with MMD 0.57-0.80 with the constraint live, 0.90-0.96 with it off). The baked FK keys
# carry the whole pose, so the IK bone stays where the PMM put it but no longer pulls.
def silence_constraint(armature, constraint, first, last, *, hold_after=False):
    path = constraint.path_from_id("influence")
    curve = find_fcurve(armature, path, 0)
    before = constraint.influence
    end = last + 1
    original = {p.co[0]: p.co[1] for p in curve.keyframe_points} if curve is not None else {}
    kept = {frame: value for frame, value in original.items() if frame < first or frame >= end}
    action = armature.animation_data.action if armature.animation_data is not None else None
    start = action.frame_range[0] if action is not None else first
    if start < first and not any(frame < first for frame in kept):
        # The original influence was held before its first key. Restore that
        # value inside the action's range, including signed source frames.
        initial = curve.evaluate(start) if curve is not None else before
        if initial != 0.0:
            kept[start] = initial
    if not hold_after:
        after = curve.evaluate(end) if curve is not None else before
        if after != 0.0:
            kept[end] = after
    kept[first] = kept[last] = 0.0
    frames = sorted(kept)
    if curve is None:
        constraint.influence = 0.0
        armature.keyframe_insert(data_path=path, frame=first)
        constraint.influence = before
        curve = find_fcurve(armature, path, 0)
        if curve is None:
            return
    rewrite_fcurve(curve, frames, [kept[frame] for frame in frames], "BREAKDOWN")
    for point in curve.keyframe_points:
        point.interpolation = "CONSTANT"
    curve.update()
    constraint.influence = before


def ik_is_on(points, frame):
    if not points:
        return True
    state = points[0][1]
    for at, value in points:
        if at > frame:
            break
        state = value
    return bool(state)


def channel_curves(armature, bone):
    path = 'pose.bones["%s"].rotation_quaternion' % bone.name
    curves = []
    for index in range(4):
        curve = find_fcurve(armature, path, index)
        if curve is None:
            curve = create_fcurve(armature, path, index, bone.name, 0)
        if curve is None:
            return None
        curves.append(curve)
    return curves


# Flips a quaternion to the side of the previous one, so keys that cross between two
# equal rotations do not blend through the long way round.
def keep_continuous(quats, start=None):
    out = []
    last = start
    for quat in quats:
        if last is not None and last.dot(quat) < 0.0:
            quat = Quaternion((-quat.w, -quat.x, -quat.y, -quat.z))
        out.append(quat)
        last = quat
    return out


def keyed_rotation(curves, frame):
    return Quaternion([curve.evaluate(frame) for curve in curves])


# Solves every leg IK of the PMM the way MMD does and writes the thigh and knee as FK
# keys on the armature's active action, one per frame, so Blender's IK solver finds
# the pose already there. Frames where the PMM switches the IK off keep the keyed FK
# pose. Returns how many chains were written.
def solve_leg_ik(armature, model, table, scale, omit_bones=()):
    chains = find_leg_chains(armature, model, table)
    if not chains:
        log.info("leg IK: no two-bone knee chain found on '%s'", armature.name)
        return 0
    tracks = {}
    aliases = table_aliases(table)
    for index, name in enumerate(model.bone_names):
        if index in omit_bones:
            continue
        bone = track_bone(table, index, name, aliases)
        if bone is not None and bone.name not in tracks:
            tracks[bone.name] = KeyTrack(model.bones[index], scale)
    switches = ik_switches(model)
    sampler = LocalPoseSampler(tracks)
    motion_end = max((track.frames[-1] for track in tracks.values() if track.frames), default=0)
    written = 0
    for chain in chains:
        points = switches.get(chain.switch_index, [])
        if points and not any(state for _, state in points):
            continue
        frames = [f for path in chain.bones() for bone in path if bone.name in tracks for f in tracks[bone.name].frames]
        toe_points = switches.get(chain.toe_switch_index, [])
        frames.extend(f for at in (points, toe_points) for f, _state in at)
        if not frames:
            continue
        first, last = int(math.floor(min(frames))), int(math.ceil(max(frames)))
        thigh_curves = channel_curves(armature, chain.thigh)
        knee_curves = channel_curves(armature, chain.knee)
        if thigh_curves is None or knee_curves is None:
            log.warning("leg IK: could not reach the curves of '%s'", chain.thigh.name)
            continue
        ankle_curves = channel_curves(armature, chain.ankle) if chain.ankle is not None else None
        thigh_basis = rotation_basis(chain.thigh)
        knee_basis = rotation_basis(chain.knee)
        ankle_rest_basis = rotation_basis(chain.ankle) if ankle_curves is not None else None
        solved_thigh = []
        solved_knee = []
        solved_ankle = []
        baked_toe_frames = []
        final_foot_baked = False
        foot_cuts = {at for at, _state in points[1:] if first < at <= last}
        toe_cuts = {at for at, _state in toe_points[1:] if first < at <= last} if ankle_curves else set()
        # Stay clear of Blender's near-key replacement tolerance. Sample the old
        # side of the cut there so motion can continue up to the switch.
        hold_times = {cut: cut - 0.02 for cut in foot_cuts | toe_cuts}
        foot_holds = {hold_times[cut] for cut in foot_cuts}
        ankle_holds = set()
        if ankle_curves is not None:
            for cut, before in hold_times.items():
                was_baked = ik_is_on(points, before) and ik_is_on(toe_points, before)
                will_bake = ik_is_on(points, cut) and ik_is_on(toe_points, cut)
                if was_baked != will_bake:
                    ankle_holds.add(before)
        holds = foot_holds | ankle_holds
        bake_frames = range(first, last + 1)
        if holds:
            bake_frames = sorted(set(bake_frames) | holds)
        poses = chain.solve_frames(tracks, (frame for frame in bake_frames if ik_is_on(points, frame)), sampler)
        for frame in bake_frames:
            pose = poses.get(frame)
            if pose is not None:
                try:
                    if ankle_curves is not None:
                        if ik_is_on(toe_points, frame):
                            ankle = chain.solve_ankle(tracks, frame, pose, sampler)
                            ankle_basis = basis_quaternion(ankle_rest_basis, ankle)
                            if frame not in holds:
                                baked_toe_frames.append(frame)
                        else:
                            ankle_basis = keyed_rotation(ankle_curves, frame)
                except (ValueError, ArithmeticError) as error:
                    # Keep the keyed pose on a frame that cannot be solved.
                    log.warning("leg IK: frame %d of '%s' left as keyed (%s)", frame, chain.thigh.name, error)
                else:
                    solved_thigh.append(basis_quaternion(thigh_basis, pose.thigh))
                    solved_knee.append(basis_quaternion(knee_basis, Quaternion(KNEE_AXIS, pose.bend)))
                    if frame == last:
                        final_foot_baked = True
                    if ankle_curves is not None:
                        solved_ankle.append(ankle_basis)
                    continue
            solved_thigh.append(keyed_rotation(thigh_curves, frame))
            solved_knee.append(keyed_rotation(knee_curves, frame))
            if ankle_curves is not None:
                solved_ankle.append(keyed_rotation(ankle_curves, frame))
        outputs = [(thigh_curves, solved_thigh, foot_holds), (knee_curves, solved_knee, foot_holds)]
        if ankle_curves is not None:
            outputs.append((ankle_curves, solved_ankle, ankle_holds))
        for curves, quats, curve_holds in outputs:
            quats = keep_continuous(quats)
            for component, curve in enumerate(curves):
                replace_baked_keys(curve, bake_frames, [q[component] for q in quats], curve_holds,
                                   preserve_insert_defaults=True)
        # The model can keep playing after its final leg key. Hold the solved FK
        # pose without adding a live IK key at the start of that authored hold.
        has_tail = motion_end > last
        if chain.foot_constraint is not None:
            silence_constraint(armature, chain.foot_constraint, first, last,
                               hold_after=has_tail and final_foot_baked)
        # Toe IK stays live when foot IK is off and the bake uses keyed FK.
        for start, end in frame_runs(baked_toe_frames):
            silence_constraint(armature, chain.toe_constraint, start, end,
                               hold_after=has_tail and end == last)
        written += 1
        log.info(
            "leg IK: '%s' and '%s' solved for frames %d-%d",
            chain.thigh.name,
            chain.knee.name,
            first,
            last,
        )
    return written
