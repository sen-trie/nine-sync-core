import importlib
import math
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import Checks, load, stage

import bpy
import numpy as np
from mathutils import Quaternion, Vector


stage("ninesync")
core = load("ninesync")
core.register()
pmm = importlib.import_module("ninesync.pmm")
leg_ik = importlib.import_module("ninesync.sync.leg_ik")
leg_ik_native = importlib.import_module("ninesync.sync.rigging.leg_ik_native")
ik_translation = importlib.import_module("ninesync.sync.rigging.ik_translation")
arm_ik = importlib.import_module("ninesync.sync.rigging.arm_ik")
bone_morphs = importlib.import_module("ninesync.sync.bone_morphs")
checks = Checks()

# This early thigh correction took a different branch in the folded-knee
# capture when Python rounded the double-precision result to float32.
cosine = np.array([-0.604710578918457], dtype=np.float32)
angle, = leg_ik_native.acosf(cosine)
checks.check("the folded knee uses the stock single-precision correction angle",
             angle == np.float32(2.220198631286621), angle)


# mmd_tools patches this on; reproducing it keeps the test free of mmd_tools.
def first_slot_fcurves(action):
    bags = [b for layer in action.layers for strip in layer.strips for b in strip.channelbags]
    return list(bags[0].fcurves) if bags else []


bpy.types.Action.fcurves = property(first_slot_fcurves)

# Interpolation bytes are signed chars: MMD reads a stored 211 as -45 (measured on a
# bone that sat 2.5 % of the way along a curve whose y1 was stored as 211).
checks.check("curve bytes above 127 are negative", pmm.curve_values(81, 211, 107, 107) == (81, -45, 107, 107))
checks.check("x values stay inside the key span", pmm.curve_values(200, 20, 250, 30) == (0, 20, 0, 30))
row = pmm.vmd_interpolation_row(bytes([81, 211, 107, 107] * 4))
checks.check("the VMD row carries the signed byte", row[4] == 211 and row[0] == 81 and row[8] == 107, list(row[:16]))
ease = leg_ik.bezier_ease(81, 211, 107, 107, 6 / 13)
checks.check("that curve eases to the share MMD showed", abs(ease - 0.0251) < 0.002, ease)

# With X handles at opposite endpoints the curve is flat in time at its
# midpoint. Choosing the wrong bisection interval there changes the eased Y.
for time in (0.49, 0.5, 0.50000001, 0.52):
    low, high = 0.0, 1.0
    for _ in range(24):
        s = (low + high) / 2
        if 3 * (1 - s) ** 2 * s + s ** 3 < time:
            low = s
        else:
            high = s
    s = (low + high) / 2
    expected = 3 * (1 - s) ** 2 * s * (-35 / 127) + 3 * (1 - s) * s * s + s ** 3
    actual = leg_ik.bezier_ease(127, 221, 0, 127, time)
    checks.check(f"precomputed X intervals preserve easing at {time}", actual == expected, actual)

# A share outside 0-1 must not raise: Quaternion.slerp does, and one such curve used to
# make the whole leg solve fail.
quarter = Quaternion((1.0, 0.0, 0.0), math.pi / 2)
before = leg_ik.slerp_free(Quaternion(), quarter, -0.5)
after = leg_ik.slerp_free(Quaternion(), quarter, 1.5)
checks.check("slerp runs backwards past the start", abs(before.angle - math.pi / 4) < 1e-6 and before.axis.x < 0, (before.angle, tuple(before.axis)))
checks.check("slerp runs on past the end", abs(after.angle - 3 * math.pi / 4) < 1e-6, after.angle)
checks.check("slerp inside 0-1 is the usual one", leg_ik.slerp_free(Quaternion(), quarter, 0.5).angle - math.pi / 4 < 1e-6)

key_a = pmm.BoneKey(0, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0), bytes([20, 20, 107, 107] * 4))
key_b = pmm.BoneKey(10, (10.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0), bytes([62, 213, 107, 107] * 4))
track = leg_ik.KeyTrack([key_a, key_b], 1.0)
loc, _quat = track.at(5)
checks.check("a track with an undershooting curve evaluates", abs(loc.x) < 5.0, loc.x)

# Bone morphs: the weight track and the baked keys.
weights = bone_morphs.WeightTrack([types.SimpleNamespace(frame=0, weight=0.0), types.SimpleNamespace(frame=10, weight=1.0)])
checks.check(
    "morph weights are linear and held at both ends",
    (weights.at(-5), weights.at(5), weights.at(20)) == (0.0, 0.5, 1.0),
    (weights.at(-5), weights.at(5), weights.at(20)),
)

arm_data = bpy.data.armatures.new("t_arm")
arm = bpy.data.objects.new("t_arm", arm_data)
bpy.context.scene.collection.objects.link(arm)
bpy.context.view_layer.objects.active = arm
bpy.ops.object.mode_set(mode="EDIT")


def add_bone(name, head, tail, parent=None):
    bone = arm_data.edit_bones.new(name)
    bone.head, bone.tail = head, tail
    if parent is not None:
        bone.parent = arm_data.edit_bones[parent]
    return bone


add_bone("hips", (0, 0, 10), (0, 0, 11))
add_bone("thigh", (0, 0, 10), (0, 0, 5), "hips")
add_bone("knee", (0, 0, 5), (0, 0, 0), "thigh")
add_bone("wrist", (0, 0, 0), (0, 0, -1), "knee")
add_bone("ground", (0, 0, 0), (0, 0, 1))
add_bone("ik", (0, 0, 0), (0, 0, -1), "ground")
add_bone("diagonal_ik", (0, 0, 0), (0, 1, 1))
add_bone("wing", (0, 0, 12), (0, 0, 13), "hips")
bpy.ops.object.mode_set(mode="OBJECT")
pose = arm.pose.bones

# The control's rest axes mix source Y and Z. With different easing on those
# axes, evaluating one Bézier per converted coordinate loses part of the motion.
control = pose["diagonal_ik"]
source_keys = [
    key_a,
    key_b._replace(location=(0, 6, -3), interpolation=bytes(
        [20, 20, 107, 107, 66, 20, 72, 127, 20, 20, 72, 127, 20, 20, 107, 107]
    )),
]
source_track = leg_ik.KeyTrack(source_keys, 1)
basis = control.bone.matrix_local.to_3x3().transposed() @ leg_ik.SWAP
for frame in (0, 10, 20):
    control.location = basis @ source_track.at(frame)[0]
    control.keyframe_insert("location", frame=frame)
translation_model = types.SimpleNamespace(constraints=[0], bone_names=[control.name], bones=[source_keys])
ik_translation.correct_ik_translation(arm, translation_model, {control.name: control}, {}, (), 1)
location = control.path_from_id("location")
location_curves = [leg_ik.find_fcurve(arm, location, i) for i in range(3)]
max_error = max(
    (Vector(curve.evaluate(index / 8) for curve in location_curves)
     - basis @ source_track.at(index / 8)[0]).length
    for index in range(81)
)
checks.check("mixed-axis IK translation keeps source easing at subframes", max_error < .002, max_error)
checks.check("mixed-axis correction preserves the next source segment",
             all(curve.keyframe_points[-2].co.x == 10
                 and curve.keyframe_points[-2].interpolation == "BEZIER"
                 and curve.keyframe_points[-1].co.x == 20 for curve in location_curves))

# Wing morph: keyed rotation at frame 0, a quarter turn at full weight by frame 10.
pose["wing"].rotation_mode = "QUATERNION"
pose["wing"].rotation_quaternion = Quaternion()
pose["wing"].keyframe_insert("rotation_quaternion", frame=0)
pose["wing"].keyframe_insert("rotation_quaternion", frame=10)
bpy.context.view_layer.update()
offset = Quaternion((0.0, 0.0, 1.0), math.pi / 2)
root = types.SimpleNamespace(
    mmd_root=types.SimpleNamespace(
        bone_morphs=[
            types.SimpleNamespace(
                name="flap",
                data=[types.SimpleNamespace(bone="wing", location=(0.0, 0.0, 0.0), rotation=tuple(offset))],
            )
        ]
    )
)
model = types.SimpleNamespace(
    morph_names=["flap"],
    morphs=[[types.SimpleNamespace(frame=0, weight=0.0), types.SimpleNamespace(frame=10, weight=1.0)]],
)
checks.check("a bone morph with weight keys is picked up", len(bone_morphs.animated_bone_morphs(root, model)) == 1)
checks.check("no weights, nothing to bake", bone_morphs.animated_bone_morphs(root, types.SimpleNamespace(morph_names=[], morphs=[])) == [])
fingerprint = bone_morphs.bone_morph_fingerprint(root, model)
model.morphs[0][1] = types.SimpleNamespace(frame=10, weight=0.5)
checks.check("a changed weight changes the fingerprint", fingerprint != bone_morphs.bone_morph_fingerprint(root, model))
model.morphs[0][1] = types.SimpleNamespace(frame=10, weight=1.0)
written = bone_morphs.apply_bone_morphs(arm, root, model)
curves = [leg_ik.find_fcurve(arm, 'pose.bones["wing"].rotation_quaternion', i) for i in range(4)]
mid = Quaternion([c.evaluate(5) for c in curves])
end = Quaternion([c.evaluate(10) for c in curves])
checks.check("one bone was baked", written == 1, written)
checks.check("half weight turns the bone half way", abs(mid.angle - math.pi / 4) < 1e-4, mid.angle)
checks.check("full weight turns it the whole way", abs(end.angle - math.pi / 2) < 1e-4, end.angle)

# The leg solve: a straight leg whose IK bone is lifted and moved back has to reach it.
keys = {
    "ik": leg_ik.KeyTrack([pmm.BoneKey(0, (0.0, 3.0, 2.0), (0.0, 0.0, 0.0, 1.0), bytes([20, 20, 107, 107] * 4))], 1.0),
}
chain = leg_ik.LegChain(pose["thigh"], pose["knee"], pose["ik"], 0, (-math.pi, -0.0087), iterations=60, step_limit=1.0)


def ankle_after(chain, tracks, frame):
    solved = chain.solve(tracks, frame)
    knee_world = solved.thigh_world @ Quaternion(leg_ik.KNEE_AXIS, solved.bend)
    sampler = leg_ik.LocalPoseSampler(tracks)
    knee_location, _ = sampler.at(pose["knee"], frame)
    ankle_location, _ = sampler.at(pose["wrist"], frame)
    ankle = solved.hip + solved.thigh_world @ (chain.thigh_vector + knee_location)
    ankle += knee_world @ (chain.shin_vector + ankle_location)
    return ankle, leg_ik.chain_pose(chain.ik_path, tracks, frame)[0], solved.bend


ankle, target, bend = ankle_after(chain, keys, 0)
checks.check("the solved ankle meets the IK bone", (ankle - target).length < 5e-3, (tuple(ankle), tuple(target)))
checks.check("the knee bends inside its range", -math.pi <= bend <= 0.0, bend)

for link, offset in (("knee", (0.4, 0.0, 0.0)), ("wrist", (0.0, 0.6, 0.0))):
    shifted = leg_ik.KeyTrack([key_a._replace(location=offset)], 1.0)
    ankle, target, _ = ankle_after(chain, {**keys, link: shifted}, 0)
    checks.check(f"a translated {link} still lets the ankle reach the controller",
                 (ankle - target).length < 5e-3, (tuple(ankle), tuple(target)))

toe_chain = leg_ik.LegChain(pose["thigh"], pose["knee"], pose["ik"], 0, chain.knee_range,
                            pose["wrist"], pose["ground"])
toe_tracks = {**keys, "knee": leg_ik.KeyTrack([key_a._replace(location=(0.4, 0.0, 0.0))], 1.0)}
toe_pose = toe_chain.solve(toe_tracks, 0)
ankle, _, _ = ankle_after(toe_chain, toe_tracks, 0)
ankle_world = toe_pose.thigh_world @ Quaternion(leg_ik.KNEE_AXIS, toe_pose.bend) @ toe_chain.solve_ankle(toe_tracks, 0, toe_pose)
toe_direction = ankle_world @ toe_chain.toe_vector
toe_target = leg_ik.chain_pose(toe_chain.toe_path, toe_tracks, 0)[0]
checks.check("toe aim uses the translated ankle pivot",
             toe_direction.angle(toe_target - ankle) < 1e-4)

leg_ik.solve_knee.cache_clear()
uncached = chain.solve(keys, 0)
chain.solve(keys, 0).thigh.x = 0.125
repeated = chain.solve(keys, 0)
stats = leg_ik.solve_knee.cache_info()
checks.check("identical leg inputs share a solve and return independent rotations",
             stats.misses == 1 and stats.hits == 2 and repeated == uncached, stats)
edited = keys["ik"].keys[0]._replace(location=(0.00005, 3.0, 2.0))
chain.solve({"ik": leg_ik.KeyTrack([edited], 1.0)}, 0)
old_range = chain.knee_range
chain.knee_range = (old_range[0], -0.009)
try:
    chain.solve(keys, 0)
finally:
    chain.knee_range = old_range
checks.check("small controller edits and changed knee limits get their own solves",
             leg_ik.solve_knee.cache_info().misses == 3)

# Stock uses world-coordinate single precision. A far origin can round
# otherwise identical geometry slightly differently.
offset_track = leg_ik.KeyTrack([key_a._replace(location=(0.0, 0.0, 4096.0))], 1.0)
at_origin = chain.solve(keys, 0)
translated = chain.solve(dict(keys, hips=offset_track, ground=offset_track), 0)
checks.check("a shared root translation preserves a regular leg solve within float precision",
             max(abs(a - b) for a, b in zip(at_origin.thigh, translated.thigh)) < 5e-4
             and abs(at_origin.bend - translated.bend) < 5e-4,
             (at_origin.bend, translated.bend))

# Native IK keeps an already aligned fold even when the target is farther
# from the knee than the shin can reach.
fold = -math.pi / 3
rotation = Quaternion(leg_ik.KNEE_AXIS, fold)
knee_head = leg_ik.swapped(pose["knee"].bone.head_local)
ik_head = leg_ik.swapped(pose["ik"].bone.head_local)
fold_target = knee_head + 1.5 * (rotation @ chain.shin_vector)
folded_tracks = {
    "knee": leg_ik.KeyTrack([key_a._replace(rotation=(rotation.x, rotation.y, rotation.z, rotation.w))], 1.0),
    "ik": leg_ik.KeyTrack([key_a._replace(location=tuple(fold_target - ik_head))], 1.0),
}
ankle, target, bend = ankle_after(chain, folded_tracks, 0)
checks.check("directional alignment keeps the keyed fold with a remaining ankle gap",
             abs(bend - fold) < 1e-6 and (ankle - target).length > 1.0, (bend, (ankle - target).length))

# The solver receives the same hidden-track exclusions as the model importer.
source = pmm.PmmModel()
source.bone_names = ["hips", "ik"]
source.bones = [[key_a._replace(location=(10.0, 0.0, 0.0))], keys["ik"].keys]
samples = []
sample = chain.sample
find_chains = leg_ik.find_leg_chains


def sample_tracks(tracks, frame, sampler):
    samples.append(leg_ik.chain_pose(chain.thigh_path, tracks, frame, sampler)[0].x)
    return sample(tracks, frame, sampler)


try:
    chain.sample = sample_tracks
    leg_ik.find_leg_chains = lambda *_args: [chain]
    table = {name: pose[name] for name in source.bone_names}
    leg_ik.solve_leg_ik(arm, source, table, 1.0, omit_bones={0})
    leg_ik.solve_leg_ik(arm, source, table, 1.0)
finally:
    chain.sample = sample
    leg_ik.find_leg_chains = find_chains
checks.check("the leg solve excludes a filtered parent track", samples == [0.0, 10.0], samples)

# Foot and toe switches can change independently during one clip.
toe = pose["wing"].constraints.new("IK")
toe.target, toe.subtarget = arm, "ground"
for frame, value in ((0, 1.0), (2, 0.0), (4, 1.0)):
    toe.influence = value
    arm.keyframe_insert(toe.path_from_id("influence"), frame=frame)
toe_curve = leg_ik.find_fcurve(arm, toe.path_from_id("influence"), 0)
for point in toe_curve.keyframe_points:
    point.interpolation = "CONSTANT"
toe_curve.update()

source.bone_names.append("ground")
source.bones.append([key_a, key_a._replace(frame=8)])
source.constraints = [1, 2]
source.ik_keys = [pmm.IkKey(0, (1, 1)), pmm.IkKey(2, (1, 0)),
                  pmm.IkKey(4, (0, 1)), pmm.IkKey(6, (1, 1))]
switched = leg_ik.LegChain(pose["thigh"], pose["knee"], pose["ik"], 0,
                           (-math.pi, -0.0087), pose["wing"], pose["ground"])
switched.toe_constraint = toe
switched.toe_switch_index = 1
toe_frames = []


def sample_toe(tracks, frame, solved, sampler=None):
    toe_frames.append(frame)
    return Quaternion()


try:
    switched.solve_ankle = sample_toe
    leg_ik.find_leg_chains = lambda *_args: [switched]
    leg_ik.solve_leg_ik(arm, source, {name: pose[name] for name in source.bone_names}, 1.0)
finally:
    leg_ik.find_leg_chains = find_chains
checks.check("toe is baked only when both switches are on", toe_frames == [0, 1, 1.98, 6, 7, 8], toe_frames)
influences = [toe_curve.evaluate(f) for f in range(10)]
checks.check("toe IK stays live during FK and after the bake",
             influences == [0, 0, 0, 0, 1, 1, 0, 0, 0, 1], influences)
thigh_curves = leg_ik.channel_curves(arm, pose["thigh"])
ankle_curves = leg_ik.channel_curves(arm, pose["wing"])
for curves, cuts in ((thigh_curves, (4, 6)), (ankle_curves, (2, 6))):
    holds = [[round(point.co.x, 2) for point in curve.keyframe_points if point.interpolation == "CONSTANT"]
             for curve in curves]
    expected = [cut - 0.02 for cut in cuts]
    checks.check("leg rotation holds the previous pose up to each switch",
                 all(actual == expected for actual in holds), holds)
    for cut in cuts:
        checks.check("leg rotation does not blend in the final subframe before an IK switch",
                     all(curve.evaluate(cut - 0.005) == curve.evaluate(cut - 0.015) for curve in curves), cut)

# A PMM can hold the last leg pose while the rest of the motion continues.
leg_ik.rewrite_fcurve(toe_curve, [0, 2, 4], [1.0, 0.0, 1.0], "KEYFRAME")
for point in toe_curve.keyframe_points:
    point.interpolation = "CONSTANT"
toe_curve.update()
source.bone_names.append("diagonal_ik")
source.bones.append([key_a._replace(frame=16)])
try:
    leg_ik.find_leg_chains = lambda *_args: [switched]
    leg_ik.solve_leg_ik(arm, source, {name: pose[name] for name in source.bone_names}, 1.0)
finally:
    leg_ik.find_leg_chains = find_chains
    source.bone_names.pop()
    source.bones.pop()
checks.check("toe IK stays muted in the authored hold without adding a restore key",
             [toe_curve.evaluate(frame) for frame in (5, 6, 8, 9, 16)] == [1, 0, 0, 0, 0]
             and max(point.co.x for point in toe_curve.keyframe_points) == 8)

# An authored switch that stays off should leave the imported FK channels intact.
source.ik_keys = [pmm.IkKey(0, (0, 1))]
authored = thigh_curves[0]
marker = authored.keyframe_points.insert(3.5, 0.25)
marker.interpolation = "BEZIER"
try:
    leg_ik.find_leg_chains = lambda *_args: [switched]
    count = leg_ik.solve_leg_ik(arm, source, {name: pose[name] for name in source.bone_names}, 1.0)
finally:
    leg_ik.find_leg_chains = find_chains
checks.check("leg IK leaves authored FK alone when the foot switch stays off",
             count == 0 and any(tuple(p.co) == (3.5, 0.25) and p.interpolation == "BEZIER"
                                for p in authored.keyframe_points))

# Preserve switches just outside a baked range, including the signed timeline.
for start in (-5, 15):
    influence = pose["wrist"].constraints.new("IK")
    path = influence.path_from_id("influence")
    for frame, value in ((start - 7, 1.0), (start - 1, 0.0), (start + 3, 1.0)):
        influence.influence = value
        arm.keyframe_insert(path, frame=frame)
    curve = leg_ik.find_fcurve(arm, path, 0)
    for point in curve.keyframe_points:
        point.interpolation = "CONSTANT"
    curve.update()
    leg_ik.silence_constraint(arm, influence, start, start + 1)
    checks.check("IK remains off from the authored switch before the bake",
                 [curve.evaluate(start + frame) for frame in (-2, -1, -.25, 0, 1, 2, 3)]
                 == [1, 0, 0, 0, 0, 0, 1], start)

influence = pose["wrist"].constraints.new("IK")
influence.influence = 1.0
path = influence.path_from_id("influence")
arm.keyframe_insert(path, frame=0)
first_frame = arm.animation_data.action.frame_range[0]
leg_ik.silence_constraint(arm, influence, -5, -4)
curve = leg_ik.find_fcurve(arm, path, 0)
checks.check("the signed clip retains its held IK state and start frame",
             curve.evaluate(-6) == 1.0 and curve.evaluate(-5) == 0.0
             and arm.animation_data.action.frame_range[0] == first_frame)

# Keep authored FK across both sides of a wrist switch, including its subframe.
wrist_model = pmm.PmmModel()
wrist_model.bone_names = ["thigh", "ik"]
wrist_model.bones = [[key_a._replace(rotation=(quarter.x, quarter.y, quarter.z, quarter.w))], keys["ik"].keys]
wrist_model.constraints = [1]
wrist_model.ik_keys = [pmm.IkKey(0, (1,)), pmm.IkKey(4, (0,)), pmm.IkKey(6, (1,))]
wrist_constraint = pose["knee"].constraints.new("IK")
wrist_constraint.target, wrist_constraint.subtarget = arm, "ik"
wrist_chain = arm_ik.WristChain(pose["thigh"], pose["knee"], pose["wrist"], pose["ik"],
                                 0, wrist_constraint, 60, 1.0)
find_wrists = arm_ik.wrist_chains
try:
    arm_ik.wrist_chains = lambda *_args: [wrist_chain]
    arm_ik.bake_wrist_ik(arm, wrist_model, {n: pose[n] for n in wrist_model.bone_names}, {}, 1.0, (), 0, 8)
finally:
    arm_ik.wrist_chains = find_wrists

wrist_curves = [leg_ik.find_fcurve(arm, pose["thigh"].path_from_id("rotation_quaternion"), i) for i in range(4)]
authored = leg_ik.basis_quaternion(leg_ik.rotation_basis(pose["thigh"]), quarter)

def wrist_basis(frame):
    return Quaternion([curve.evaluate(frame) for curve in wrist_curves]).normalized()

checks.check("wrist bake keeps the keyed FK rotation when IK is off",
             all(abs(wrist_basis(f).dot(authored)) > 0.99999 for f in (4, 4.5, 5.5, 5.99)))
checks.check("wrist IK is held before the release and resumes on its switch",
             all(abs(wrist_basis(f).dot(authored)) < 0.99 for f in (3.99, 6, 6.5)))
wrist_influence = leg_ik.find_fcurve(arm, wrist_constraint.path_from_id("influence"), 0)
checks.check("the wrist bake restores live IK after the imported span",
             [wrist_influence.evaluate(f) for f in (0, 8, 9)] == [0, 0, 1])

# The same leg with a different step limit and loop count still converges, which is
# what a model's own PMX values may ask for.
slow = leg_ik.LegChain(pose["thigh"], pose["knee"], pose["ik"], 0, (-math.pi, -0.0087), iterations=250, step_limit=0.2)
ankle, target, _bend = ankle_after(slow, keys, 0)
checks.check("a small angle limit and many passes converge too", (ankle - target).length < 1e-2, (ankle - target).length)

# A leg stretched past its reach points at the target instead of failing.
far = {"ik": leg_ik.KeyTrack([pmm.BoneKey(0, (0.0, 3.0, 30.0), (0.0, 0.0, 0.0, 1.0), bytes([20, 20, 107, 107] * 4))], 1.0)}
ankle, target, _bend = ankle_after(chain, far, 0)
hip = leg_ik.chain_pose(chain.thigh_path, far, 0)[0]
reach = (ankle - hip).normalized().dot((target - hip).normalized())
checks.check("an out-of-reach target is faced, not failed", reach > 0.999, reach)

# An append (waist-cancel) bone in the parent chain hands on the opposite turn.
class FakeMMD:
    def __init__(self, rotation=False, source="", share=1.0):
        self.has_additional_rotation = rotation
        self.has_additional_location = False
        self.additional_transform_bone = source
        self.additional_transform_influence = share


class FakePose:
    def __init__(self, name, mmd):
        self.name = name
        self.mmd_bone = mmd
        self.id_data = None


class FakeArmature:
    def __init__(self, bones):
        self.pose = types.SimpleNamespace(bones={b.name: b for b in bones})
        for b in bones:
            b.id_data = self


waist = FakePose("waist", FakeMMD())
cancel = FakePose("cancel", FakeMMD(True, "waist", -1.0))
FakeArmature([waist, cancel])
turn = pmm.BoneKey(0, (0.0, 0.0, 0.0), (0.0, math.sin(0.25), 0.0, math.cos(0.25)), bytes([20, 20, 107, 107] * 4))
append_tracks = {"waist": leg_ik.KeyTrack([turn], 1.0)}
_loc, own = leg_ik.bone_local(cancel, append_tracks, 0)
checks.check("an append bone takes the opposite share of its source", abs(own.angle - 0.5) < 1e-6 and own.axis.y < 0, (own.angle, tuple(own.axis)))

# A shared append source is sampled at multiple depths across IK paths.
# Reuse within one frame must preserve its value after advancing and scrubbing back.
still = turn._replace(frame=8, rotation=(0.0, 0.0, 0.0, 1.0))
sampler = leg_ik.LocalPoseSampler({"waist": leg_ik.KeyTrack([turn, still], 1.0)})
sampled = []
for frame in (0, 8, 0):
    source_rotation = sampler.at(waist, frame)[1]
    cancel_rotation = sampler.at(cancel, frame)[1]
    sampled.append(source_rotation @ cancel_rotation)
checks.check("shared append samples follow the source across frame changes",
             all(abs(q.angle) < 1e-6 for q in sampled)
             and abs(sampler.at(cancel, 0)[1].angle - 0.5) < 1e-6
             and sampler.at(cancel, 8)[1].angle == 0.0, [q.angle for q in sampled])


twist_ik = importlib.import_module("ninesync.sync.rigging.twist_ik")
ik = importlib.import_module("ninesync.sync.ik")


class TestMMDBone(bpy.types.PropertyGroup):
    name_j: bpy.props.StringProperty()
    enabled_fixed_axis: bpy.props.BoolProperty()


bpy.utils.register_class(TestMMDBone)
bpy.types.PoseBone.mmd_bone = bpy.props.PointerProperty(type=TestMMDBone)
bpy.types.PoseBone.mmd_ik_toggle = bpy.props.BoolProperty(default=True)
base = "右/腕"
bpy.ops.object.mode_set(mode="EDIT")
add_bone(base + "D", (0, 0, -1), (0, 0, 0))
add_bone(base + "T", (0, 0, 0), (0, 1, 0), base + "D")
add_bone(base + "T先", (0, 1, 0), (0, 2, 0), base + "T")
add_bone(base + "TIK", (0, 1, 0), (0, 2, 0))
bpy.ops.object.mode_set(mode="OBJECT")
twist_model = pmm.PmmModel()
twist_model.bone_names = [base + suffix for suffix in ("D", "T", "T先", "TIK")]
twist_model.constraints = [3]
for name in twist_model.bone_names:
    arm.pose.bones[name].mmd_bone.name_j = name
link = arm.pose.bones[base + "T"]
goal = arm.pose.bones[base + "TIK"]
original = link.constraints.new("IK")
original.target = arm
original.subtarget = goal.name
original.chain_count = 1
goal.location = (0.00002, -2, 0)
twist_ik.install_twist_aims(arm, twist_ik.twist_aims(arm, twist_model))
aim = link.constraints[twist_ik.TWIST_AIM]
bpy.context.view_layer.update()
evaluated = arm.evaluated_get(bpy.context.evaluated_depsgraph_get()).pose.bones[link.name]
checks.check("twist aim reaches a nearly opposite target", evaluated.tail.y < -0.999)

twist_model.ik_keys = [pmm.IkKey(0, (1,)), pmm.IkKey(4, (0,)), pmm.IkKey(6, (1,))]
twist_ik.install_twist_aims(arm, twist_ik.twist_aims(arm, twist_model))
ik.apply_ik_keys(arm, twist_model, {bone.name: bone for bone in arm.pose.bones})
for constraint in (original, aim):
    curve = leg_ik.find_fcurve(arm, constraint.path_from_id("influence"), 0)
    checks.check("twist aims follow an authored switch", [curve.evaluate(f) for f in (3.9, 4, 5.9, 6)] == [1, 0, 0, 1])
twist_ik.remove_twist_aims(arm)
checks.check("clean removes the helper and retains the original IK", list(link.constraints) == [original])
manual_driver = original.driver_add("influence").driver
manual_driver.expression = "0.5"
checks.check("twist repair leaves artist-driven IK alone", not twist_ik.twist_aims(arm, twist_model))
original.driver_remove("influence")
del bpy.types.PoseBone.mmd_ik_toggle
del bpy.types.PoseBone.mmd_bone
bpy.utils.unregister_class(TestMMDBone)

del bpy.types.Action.fcurves
core.unregister()
checks.finish()
