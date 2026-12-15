import importlib
import math
import os
import struct
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import REPO, Checks, load, stage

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

motion = importlib.import_module("ninesync.sync.motion")
plan_mod = importlib.import_module("ninesync.sync.plan")

ik = importlib.import_module("ninesync.sync.ik")
retime = importlib.import_module("ninesync.sync.retime")

template = open(os.path.join(REPO, "assets", "kagamine.pmm"), "rb").read()
base = pmm.parse_pmm(template)


def bone_key(frame, x=0.0):
    return pmm.BoneKey(frame, (x, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0), bytes(range(16)))

# IK switches read from the display track.
def display_record(frame, previous, next_index, visible, iks, index=None):
    head = struct.pack("<i", index) if index is not None else b""
    return head + struct.pack("<iiiB", frame, previous, next_index, visible) + bytes(iks) + b"\x00"


data = (
    display_record(0, 0, 2, 1, (1, 1))
    + struct.pack("<i", 2)
    + display_record(20, 2, 0, 1, (1, 1), index=1)
    + display_record(10, 0, 1, 1, (0, 1), index=2)
)
shown, ik_keys, _outside = pmm.read_display_chain(pmm.Reader(data), 2, 0)
checks.check("IK states follow the chain", [(k.frame, k.states) for k in ik_keys] == [(0, (1, 1)), (10, (0, 1)), (20, (1, 1))], ik_keys)
ik_model = pmm.PmmModel()
ik_model.bone_names = ["leg", "左足ＩＫ", "右足ＩＫ"]
ik_model.constraints = [1, 2]
ik_model.ik_keys = ik_keys
checks.check("only switched IKs are listed", motion.ik_switches(ik_model) == {0: [(0, 1), (10, 0), (20, 1)]})
checks.check("IK switches change the fingerprint", motion.ik_fingerprint(ik_model) != "")
ik_model.ik_keys = [pmm.IkKey(0, (1, 1)), pmm.IkKey(10, (1, 1))]
checks.check("all-on IK adds nothing", motion.ik_fingerprint(ik_model) == "" and motion.ik_switches(ik_model) == {})
checks.check("kagamine has no IK switches", motion.ik_switches(base.models[0]) == {})
ik_model.ik_keys = ik_keys
retimed = types.SimpleNamespace(models=[ik_model], camera_keys=[], light_keys=[], accessories=[], play_range=pmm.PlayRange(30, 300, True, True, False))
for name in ("bones", "morphs", "visibility"):
    setattr(ik_model, name, [])
retime.retime_project(retimed, 0.8)
checks.check("IK keys retimed", [k.frame for k in ik_model.ik_keys] == [0, 8, 16], ik_model.ik_keys)
checks.check("play range retimed", retimed.play_range[:2] == (24, 240), retimed.play_range)

# IK and the chain's rotation limit keyed CONSTANT on the active action.
scene = bpy.context.scene
arm_data = bpy.data.armatures.new("ik_arm")
arm = bpy.data.objects.new("ik_arm", arm_data)
scene.collection.objects.link(arm)
bpy.context.view_layer.objects.active = arm
bpy.ops.object.mode_set(mode="EDIT")
for name, head, tail, parent in (("thigh", (0, 0, 2), (0, 0, 1), None), ("knee", (0, 0, 1), (0, 0, 0), "thigh"), ("左足ＩＫ", (0, 0, 0), (0, 1, 0), None)):
    bone = arm_data.edit_bones.new(name)
    bone.head, bone.tail = head, tail
    if parent:
        bone.parent = arm_data.edit_bones[parent]
bpy.ops.object.mode_set(mode="OBJECT")
solver = arm.pose.bones["knee"].constraints.new("IK")
solver.target, solver.subtarget, solver.chain_count = arm, "左足ＩＫ", 2
limit = arm.pose.bones["thigh"].constraints.new("LIMIT_ROTATION")
arm.animation_data_create().action = bpy.data.actions.new("MMDBridge_test_motion")
switched = ik.ik_switch_table(arm).get("左足ＩＫ", [])
checks.check("IK switch reaches IK and chain limits", switched == [solver, limit], switched)
table = plan_mod.vmd_bone_table(arm)
checks.check("IK chain links include the knee and thigh regardless of the switch value",
             ik.driven_ik_links(arm, {"左足ＩＫ"}) == {arm.pose.bones["knee"], arm.pose.bones["thigh"]})
checks.check("IK link lookup leaves unrelated chains out", not ik.driven_ik_links(arm, {"右足ＩＫ"}))
keyed = ik.apply_ik_keys(arm, ik_model, table)
checks.check("IK keys applied to both constraints", keyed == 2, keyed)
for frame, expected in ((0, 1.0), (7, 1.0), (8, 0.0), (15, 0.0), (16, 1.0)):
    scene.frame_set(frame)
    if (solver.influence, limit.influence) != (expected, expected):
        checks.check("IK influence switches on key frames", False, (frame, solver.influence, limit.influence))
        break
else:
    checks.check("IK influence switches on key frames", True)
ik_model.ik_keys = [pmm.IkKey(0, (1, 1))]
arm.animation_data.action = bpy.data.actions.new("MMDBridge_test_motion2")
solver.influence = 0.0
ik.apply_ik_keys(arm, ik_model, table)
checks.check("IK back on when the PMM no longer switches it", solver.influence == 1.0 and limit.influence == 1.0)
solver.influence = limit.influence = 0.0
checks.check("Clean restores IK influence", ik.restore_ik_influence(arm) == 2 and solver.influence == 1.0)

# Names a VMD cannot hold whole reach their bone when no other bone shares them.
bpy.context.view_layer.objects.active = arm
bpy.ops.object.mode_set(mode="EDIT")
for name in ("右腕捩じりボーン補助親", "左腕捩じりボーン補助一", "左腕捩じりボーン補助二"):
    bone = arm_data.edit_bones.new(name)
    bone.head, bone.tail = (0, 0, 0), (0, 0.5, 0)
bpy.ops.object.mode_set(mode="OBJECT")
table = plan_mod.vmd_bone_table(arm)
unique = motion.vmd_bone_name("右腕捩じりボーン補助親")
shared = motion.vmd_bone_name("左腕捩じりボーン補助一")
checks.check("unique carried name maps to its bone", table.get(unique) == arm.pose.bones["右腕捩じりボーン補助親"], unique)
checks.check("shared carried name stays unmapped", shared not in table, shared)
named_table, ambiguous_names = plan_mod.named_motion_table(arm)
checks.check("name-addressed motion reports a collision after VMD name truncation",
             named_table.get(unique) is not None and shared not in named_table and shared in ambiguous_names)
long_model = pmm.PmmModel()
long_model.bone_names = ["右腕捩じりボーン補助親", "左腕捩じりボーン補助一"]
long_model.bones = [[bone_key(0), bone_key(5, 1.0)], [bone_key(0), bone_key(5, 1.0)]]
report = plan_mod.map_bones(long_model, table, {})
checks.check("plan reports the shared name as cut", report.matched == 1 and report.cut == ["左腕捩じりボーン補助一"], (report.matched, report.cut))
checks.check("a literal VMD name ending in a tilde and digits cannot claim another track",
             plan_mod.map_bones(long_model, {"helper~0": table[unique]}, {}).matched == 0)

# NEO rigs (会話仕様プラグインNEO) repeat bone names on separate chains; mmd_tools keeps
# name_j unique as "左腕親1.001" while the PMM keys both bones as "左腕親1" by index.
# mmd_tools is not loaded here, so a stand-in mmd_bone carries name_j and bone_id.
if not hasattr(bpy.types.PoseBone, "mmd_bone"):
    class StandInMmdBone(bpy.types.PropertyGroup):
        name_j: bpy.props.StringProperty()
        bone_id: bpy.props.IntProperty(default=-1)

    bpy.utils.register_class(StandInMmdBone)
    bpy.types.PoseBone.mmd_bone = bpy.props.PointerProperty(type=StandInMmdBone)
neo_data = bpy.data.armatures.new("neo_arm")
neo = bpy.data.objects.new("neo_arm", neo_data)
scene.collection.objects.link(neo)
bpy.context.view_layer.objects.active = neo
bpy.ops.object.mode_set(mode="EDIT")
neo_bones = (("左腕親1", "左腕親1"), ("左腕", "左腕"), ("左腕親1.001", "左腕親1.001"), ("Bone.R", "右腕"))
for name, _name_j in neo_bones:
    bone = neo_data.edit_bones.new(name)
    bone.head, bone.tail = (0, 0, 0), (0, 0.5, 0)
bpy.ops.object.mode_set(mode="OBJECT")
for index, (name, name_j) in enumerate(neo_bones):
    neo.pose.bones[name].mmd_bone.name_j = name_j
    neo.pose.bones[name].mmd_bone.bone_id = index
neo_table = plan_mod.vmd_bone_table(neo)
neo_aliases = plan_mod.bone_aliases(neo)
checks.check("shared names get index aliases", sorted(neo_aliases) == [0, 2], neo_aliases)
neo_model = pmm.PmmModel()
neo_model.name = "neo"
neo_model.bone_names = ["左腕親1", "左腕", "左腕親1", "右腕"]
neo_model.bones = [[bone_key(0), bone_key(5, 1.0)], [bone_key(0)], [bone_key(0)], [bone_key(0)]]
reached = [motion.track_bone(neo_table, i, n) for i, n in enumerate(neo_model.bone_names)]
checks.check(
    "each shared-name track reaches its own bone",
    reached == [neo.pose.bones[n] for n, _j in neo_bones],
    [b.name if b else None for b in reached],
)
vmd_bones = pmm.read_vmd(pmm.build_vmd(neo_model, aliases=neo_aliases))[0]
keyed = {pmm.decode_text(name.rstrip(b"\x00")): len(keys) for name, keys in vmd_bones.items()}
checks.check(
    "keyed bone keeps its keys apart from its namesake",
    keyed.get(neo_aliases[0]) == 2 and keyed.get(neo_aliases[2]) == 1 and "左腕親1" not in keyed,
    keyed,
)
checks.check("plan maps every NEO track", plan_mod.map_bones(neo_model, neo_table, neo_aliases).matched == 4)
named_table, ambiguous_names = plan_mod.named_motion_table(neo)
checks.check("name-addressed motion cannot choose between NEO namesakes",
             "左腕親1" not in named_table and "左腕親1" in ambiguous_names and "左腕" in named_table)
mapping_cache = {}
first_mapping = plan_mod.bone_mapping(neo, cache=mapping_cache)
checks.check("bone mapping is reused for an unchanged armature",
             plan_mod.bone_mapping(neo, cache=mapping_cache) is first_mapping)
renamed_bone = neo.pose.bones["左腕"]
renamed_bone.name = "Renamed arm"
checks.check("a Blender bone rename invalidates the run's mapping",
             plan_mod.bone_mapping(neo, cache=mapping_cache) is not first_mapping)
renamed_bone.name = "左腕"
renamed_bone.mmd_bone.name_j = "腕の別名"
changed_mapping = plan_mod.bone_mapping(neo, cache=mapping_cache)
checks.check("a PMX name edit updates the reused mapping",
             changed_mapping[0].get("腕の別名") == renamed_bone and "左腕" not in changed_mapping[0])
renamed_bone.mmd_bone.name_j = "左腕"
replacement = neo.copy()
scene.collection.objects.link(replacement)
replacement_mapping = plan_mod.bone_mapping(replacement, cache=mapping_cache)
checks.check("a replacement target with shared armature data gets its own bones",
             replacement_mapping[0].get("左腕") == replacement.pose.bones["左腕"]
             and replacement_mapping[0].get("左腕") != renamed_bone)
bpy.data.objects.remove(replacement, do_unlink=True)
checks.check(
    "only a rig with repeated names marks its motion hash",
    plan_mod.repeats_bone_names(neo) and not plan_mod.repeats_bone_names(arm) and not plan_mod.repeats_bone_names(None),
)

# Rigify remap: the embedded table, and which armatures count as a converted rig.
rigify_map = importlib.import_module("ninesync.common.rigify_map")
rigify = importlib.import_module("ninesync.sync.rigify")
rigify_switches = importlib.import_module("ninesync.sync.rigging.rigify_switches")
reverse_cut = rigify_switches.LimbSwitches(
    frozenset({"ARM_R"}), (10.0,), ((10.0, True),), ()
)
bake_times, holds = rigify.add_switch_samples([9, 10, 10.001, 11], reverse_cut)
action = bpy.data.actions.new("Reverse switch bake")
slot = rigify.write_bake(
    arm, action,
    {("upper_arm_fk.R", "location", 0): [float(t > 10) for t in bake_times]},
    bake_times, (), holds,
)
curve, = rigify.iter_fcurves(action, slot)
checks.check("reverse cut keys survive Blender's F-curve update",
             len(curve.keyframe_points) == len(bake_times))
checks.check("a reverse cut holds through the cut and switches immediately after",
             [curve.evaluate(t) for t in (9.99, 10, 10.01)] == [0, 0, 1])
bpy.data.actions.remove(action)

for cut, reverse in ((10, True), (10.007, True), (10.995, True),
                     (10.007, False), (11, False), (11.01, False)):
    animation = rigify_switches.LimbSwitches(frozenset({"ARM_R"}), (cut,), ((cut, reverse),), ())
    frames, holds = rigify.add_switch_samples([10, 10.5, 11], animation)
    action = bpy.data.actions.new("Boundary switch bake")
    switched = lambda t: float(t > cut if reverse else t >= cut)
    slot = rigify.write_bake(
        arm, action, {("upper_arm_fk.R", "location", 0): [switched(t) for t in frames]},
        frames, (), holds,
    )
    curve, = rigify.iter_fcurves(action, slot)
    probes = [10, 10.025, 10.5, 10.99, 11]
    checks.check(f"switch at {cut}, reverse={reverse}, preserves both boundary poses",
                 len(curve.keyframe_points) == len(frames)
                 and all(abs(curve.evaluate(t) - switched(t)) < 1e-5 for t in probes))
    if cut > 11:
        checks.check("a cut outside the bake leaves interpolation alone", not holds and len(frames) == 3)
    bpy.data.actions.remove(action)

for gap, first_reverse, second_reverse, middle in (
    (0.008, False, False, 0), (0.012, False, False, 1), (0.020, True, True, 1),
    (0.026, False, True, 1), (0.026, True, False, 1),
):
    cuts = ((10.0, first_reverse), (10.0 + gap, second_reverse))
    animation = rigify_switches.LimbSwitches(frozenset({"ARM_R"}), tuple(t for t, _ in cuts), cuts, ())
    frames, holds = rigify.add_switch_samples([9.0, 10.015, 11.0], animation)
    action = bpy.data.actions.new("Adjacent switch bake")

    def step_value(frame):
        return sum(frame > cut if reverse else frame >= cut for cut, reverse in cuts)

    slot = rigify.write_bake(
        arm, action, {("upper_arm_fk.R", "location", 0): [step_value(t) for t in frames]},
        frames, (), holds,
    )
    curve, = rigify.iter_fcurves(action, slot)
    probes = [9.99, 10.006, cuts[-1][0] + 0.004]
    observed = [curve.evaluate(t) for t in probes]
    checks.check(f"adjacent switch bake (gap {gap}, reverse {first_reverse}/{second_reverse})",
                 len(curve.keyframe_points) == len(frames) and observed == [0, middle, 2]
                 and 10.015 not in frames,
                 (frames, holds, observed))
    bpy.data.actions.remove(action)

controls = [row[1] for row in rigify_map.CONTROLS]
checks.check("rigify table drives each control once", len(controls) == len(set(controls)), len(controls))
checks.check("a bone in both modes has one IK and one FK control", all(len({r[3] for r in rigify_map.CONTROLS if r[0] == n}) == len([r for r in rigify_map.CONTROLS if r[0] == n]) for n in {r[0] for r in rigify_map.CONTROLS}))
checks.check("rigify table rows are complete", all(len(r) == 4 and r[1] and r[3] in ("ik", "fk", "any") for r in rigify_map.CONTROLS))
checks.check("limb groups all have a switch bone", {r[2] for r in rigify_map.CONTROLS if r[2].startswith(("ARM", "LEG"))} <= set(rigify_map.LIMB_OWNERS))
checks.check("leg IK control is an IK row, leg FK control an FK row", ("左足首", "foot_ik.L", "LEG_L", "ik") in rigify_map.CONTROLS and ("左足", "thigh_fk.L", "LEG_L", "fk") in rigify_map.CONTROLS)
fake = bpy.data.objects.new("fake_rig", bpy.data.armatures.new("fake_rig"))
bpy.context.scene.collection.objects.link(fake)
bpy.context.view_layer.objects.active = fake
bpy.ops.object.mode_set(mode="EDIT")
fake.data.edit_bones.new("torso").tail = (0, 0, 1)
switch_owner = rigify_map.LIMB_OWNERS["ARM_R"]
fake.data.edit_bones.new(switch_owner).tail = (0, 0, 1)
bpy.ops.object.mode_set(mode="OBJECT")
checks.check("no rig_id is not a rigify rig", not rigify.is_rigify_armature(fake))
fake.data["rig_id"] = "abc"
checks.check("rig_id without the bind switch is not converted", not rigify.is_rigify_armature(fake))
fake.pose.bones["torso"][rigify_map.BIND_PROPERTY] = 1.0
checks.check("rig_id and the bind switch is a converted rig", rigify.is_rigify_armature(fake))
checks.check("None is not a rig", not rigify.is_rigify_armature(None))
checks.check("a converted rig without mapped names is not MMD focused", rigify.is_converted_rig(fake) and not rigify.is_mmd_focused_rig(fake))
checks.check("kinds from names", [rigify.infer_kind(n) for n in ("foot_ik.L", "thigh_fk.R", "head")] == ["ik", "fk", "any"])
checks.check("limbs from names", [rigify.infer_group(n) for n in ("foot_ik.L", "upper_arm_fk.R", "head")] == ["LEG_L", "ARM_R", "TORSO"])
checks.check("no edits leaves a rig's hash unchanged", rigify.rigify_signature(None, None) is None)

owner = fake.pose.bones[switch_owner]
owner["IK_FK"] = 0.0
static_ik = rigify_switches.limb_switches(fake).signature
owner["IK_FK"] = 1.0
checks.check("a static IK/FK edit invalidates the bake",
             rigify_switches.limb_switches(fake).signature != static_ik)
owner["IK_FK"] = 0.0
owner["pole_vector"] = False
pole_off = rigify_switches.limb_switches(fake).signature
owner["pole_vector"] = True
checks.check("static Rigify pole edit invalidates the bake",
             rigify_switches.limb_switches(fake).signature != pole_off)
artist_action = bpy.data.actions.new("Animated strip switches")
artist_slot = artist_action.slots.new(id_type="OBJECT", name=fake.name)
artist_bag = artist_action.layers.new("Switches").strips.new(type="KEYFRAME").channelbag(artist_slot, ensure=True)
artist_curve = artist_bag.fcurves.new(owner.path_from_id() + '["IK_FK"]')
for frame, value in ((0, 0), (5, 1), (20, 1)):
    artist_curve.keyframe_points.insert(frame, value).interpolation = "CONSTANT"
artist_curve.update()
artist_strip = fake.animation_data_create().nla_tracks.new().strips.new("Switches", 100, artist_action)
artist_strip.use_animated_time = True
artist_strip.use_reverse = True  # Animated time overrides the affine reverse flag.
scene = bpy.context.scene
original_frame = (scene.frame_current, scene.frame_subframe)


def evaluated_switch(frame):
    whole = int(frame)
    scene.frame_set(whole, subframe=frame - whole)
    return fake.evaluated_get(bpy.context.evaluated_depsgraph_get()).pose.bones[switch_owner]["IK_FK"]


for mode, values, expected_directions, expected_switches in (
    ("forward", [(100, 0), (120, 16)], (False,), [0, 1]),
    ("reverse", [(100, 16), (120, 0)], (True,), [1, 0]),
    ("jump", [(100, 0), (113.25, 12), (120, 12)], (False,), [0, 1]),
    ("held jump", [(100, 0), (113.25, 4), (120, 4)], (), []),
    ("bezier", [(100, 0), (120, 0)], (False, True), [0, 1, 1, 0]),
    ("cyclic", [(100, 0), (120, 44)], (False, False, False, False), [0, 1, 1, 0, 0, 1, 1, 0]),
):
    artist_strip.use_animated_time_cyclic = mode == "cyclic"
    timing = next(curve for curve in artist_strip.fcurves if curve.data_path == "strip_time")
    timing.keyframe_points.clear()
    for frame, value in values:
        artist_strip.strip_time = value
        artist_strip.keyframe_insert("strip_time", frame=frame)
    for key in timing.keyframe_points:
        key.interpolation = {"jump": "CONSTANT", "held jump": "CONSTANT", "bezier": "BEZIER"}.get(mode, "LINEAR")
        if mode == "bezier":
            key.handle_left_type = key.handle_right_type = "FREE"
    if mode == "bezier":
        timing.keyframe_points[0].handle_right = (106, 16)
        timing.keyframe_points[1].handle_left = (114, 16)
    timing.update()
    switches = rigify_switches.limb_switches(fake)
    checks.check(f"animated strip {mode} finds each switch boundary",
                 tuple(reverse for _, reverse in switches.steps) == expected_directions, switches.steps)
    probes = [t + offset for t, _ in switches.steps for offset in (-0.005, 0.005)]
    expected = [evaluated_switch(t) for t in probes]
    checks.check(f"animated strip {mode} boundaries match Blender's evaluated switch",
                 expected == expected_switches, expected)
    frames, holds = rigify.add_switch_samples(list(range(100, 121)), switches)
    baked = bpy.data.actions.new("Baked timed switches")
    baked_slot = rigify.write_bake(fake, baked, {(switch_owner, "location", 0):
                                      [evaluated_switch(t) for t in frames]}, frames, (), holds)
    baked_curve, = rigify.iter_fcurves(baked, baked_slot)
    observed = [baked_curve.evaluate(t) for t in probes]
    checks.check(f"animated strip {mode} bakes both sides of each switch",
                 observed == expected, (frames, holds, observed, expected))
    checks.check(f"animated strip {mode} has the same plan signature after playback",
                 rigify_switches.limb_switches(fake, sample_times=False).signature == switches.signature)
    bpy.data.actions.remove(baked)

cyclic_signature = switches.signature
artist_strip.use_animated_time_cyclic = False
checks.check("changing cyclic strip time invalidates the bake",
             rigify_switches.limb_switches(fake).signature != cyclic_signature)
before_pole_curve = rigify_switches.limb_switches(fake).signature
pole_curve = artist_bag.fcurves.new(owner.path_from_id() + '["pole_vector"]')
for time, value in ((0, 0), (8, 1)):
    pole_curve.keyframe_points.insert(time, value).interpolation = "CONSTANT"
pole_curve.update()
pole_animation = rigify_switches.limb_switches(fake)
owner["pole_vector"] = not owner["pole_vector"]
checks.check("animated pole edits are fingerprinted independently of the displayed frame",
             pole_animation.signature == rigify_switches.limb_switches(fake, sample_times=False).signature
             and pole_animation.signature != before_pole_curve)
fake.animation_data_clear()
bpy.data.actions.remove(artist_action)
scene.frame_set(original_frame[0], subframe=original_frame[1])

for cut in (5.0, 5.375):
    switch = rigify_switches.LimbSwitches(frozenset(), (), ((cut, False),), ())
    frames, holds = rigify.add_switch_samples([3, 5, 7], switch)
    checks.check(f"Rigify cut at {cut} samples both moving branches",
                 {cut - 0.25, cut + 0.25}.issubset(frames) and (cut - rigify.SWITCH_HOLD_FRAMES) in holds)

turn = rigify_switches.LimbSwitches(frozenset(), (44.999903, 45, 45.000097),
                                   ((44.999903, False), (45.000097, True)), ())
frames, holds = rigify.add_switch_samples([44, 45, 46], turn)
action = bpy.data.actions.new("Cyclic turnaround pulse")
slot = rigify.write_bake(arm, action, {("upper_arm_fk.R", "location", 0): [float(t == 45) for t in frames]},
                         frames, (), holds)
curve, = rigify.iter_fcurves(action, slot)
checks.check("a turnaround retains its brief intermediate pose",
             len(curve.keyframe_points) == len(frames)
             and [curve.evaluate(t) for t in (44.9998, 45, 45.0002)] == [0, 1, 0])
bpy.data.actions.remove(action)

remap_model = pmm.PmmModel()
remap_model.bones = [[
    pmm.BoneKey(0.5, (1, 0, 0), (0, 0, 0, 1), bytes(64)),
    pmm.BoneKey(3.25, (2, 0, 0), (0, 0, 0, 1), bytes(64)),
    pmm.BoneKey(10.25, (3, 0, 0), (0, 0, 0, 1), bytes(64)),
]]
checks.check("Rigify sampling preserves fractional keys across dense and sparse gaps",
             rigify.bake_frames(remap_model) == [0.5, 1.5, 2.5, 3.25, 5.25, 7.25, 9.25, 10.25])

core.unregister()
checks.finish()
