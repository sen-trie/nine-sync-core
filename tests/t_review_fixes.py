import importlib
import logging
import os
import random
import struct
import sys
import types
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import REPO, Checks, load, sample_morph, stage

import bpy


# Fixes from the 2026-11-08 feature and performance review, without mmd_tools: name
# bytes MMD compares (B1), faster hashing and sampling with identical results (P4-P6),
# import format records (P7), parse reuse (P8), IK switches (C1),
# accessory additive (C5), bone names a VMD cannot hold (C8), the
# undo step (C11), Rigify remap table and detection.
stage("ninesync")
core = load("ninesync")
core.register()
pmm = importlib.import_module("ninesync.pmm")
writer = importlib.import_module("ninesync.pmm_writer")
motion = importlib.import_module("ninesync.sync.motion")
plan_mod = importlib.import_module("ninesync.sync.plan")
morph_keys = importlib.import_module("ninesync.sync.morph_keys")
uv = importlib.import_module("ninesync.sync.uv_morphs")
ik = importlib.import_module("ninesync.sync.ik")
retime = importlib.import_module("ninesync.sync.retime")
engine = importlib.import_module("ninesync.sync.engine")
operators = importlib.import_module("ninesync.ui.operators")
checks = Checks()
template = open(os.path.join(REPO, "assets", "kagamine.pmm"), "rb").read()
base = pmm.parse_pmm(template)

# B1: MMD keeps 19 bytes of a bone name even when that splits a Shift-JIS character,
# and refuses a project whose bytes differ from what it would have kept.
long_name = "------おなか変形補助"
cut = writer.name_bytes(long_name, writer.BONE_NAME_BYTES)
checks.check("name cut mid-character at 19 bytes", len(cut) == 19 and cut.endswith(b"\x95\xe2\x8f"), cut)
checks.check("short name kept whole", writer.name_bytes("センター", 19) == "センター".encode("cp932"))
checks.check("var_string length prefix", writer.var_string(long_name, 19)[0] == 19)
model = base.models[0]
model.bone_names = list(model.bone_names)
model.bone_names[0] = long_name
model.morph_names = list(model.morph_names)
if model.morph_names:
    model.morph_names[0] = "あいうえおかきくけこ"
written = writer.build_pmm(template, [model], base.camera_keys)
again = pmm.parse_pmm(written)
checks.check("long names pass the read-back check", again.models[0].bone_names[0] == writer.stored_name(long_name, 19))
start = written.find(b"\x13" + cut)
checks.check("PMM holds MMD's 19 bytes", start != -1)
model.bones = list(model.bones)
key = model.bones[0][0]._replace(location=(11.25, -19.75, 0.5))
model.bones[0] = [key]
second = model.bones[1][0]._replace(location=(8.0, -0.5, 21.0))
model.bones[1] = [second]
posed = writer.build_pmm(template, [model], base.camera_keys)
# Remove the current orientation/translation without editing the animation.
saved = writer.bone_state(key) + writer.bone_state(second)
assert posed.count(saved) == 1
rest = struct.pack("<7f3B", 0, 0, 0, 0, 0, 0, 1, 0, 1, 1)
reset = pmm.parse_pmm(posed.replace(saved, rest + writer.bone_state(second))).models[0]
recorded = pmm.parse_pmm(posed).models[0]
checks.check("saved bone pose is independent of motion and editor flags",
             recorded.bones == reset.bones and recorded.saved_bone_poses[0].location == key.location
             and recorded.saved_bone_poses[0].rotation == key.rotation
             and 0 not in reset.saved_bone_poses)
base = pmm.parse_pmm(template)

# P4: the cached VMD interpolation row equals the plain conversion for any input type.
rng = random.Random(3)
for _ in range(50):
    source = bytes(rng.randrange(128) for _ in range(16))
    plain = pmm.vmd_interpolation_row.__wrapped__(source)
    if pmm.interpolation_to_vmd(source) != plain or pmm.interpolation_to_vmd(bytearray(source)) != plain:
        checks.check("cached interpolation row matches", False, source)
        break
else:
    checks.check("cached interpolation row matches", True)


# P5: one pass gives the same hashes as the two separate ones.
def bone_key(frame, x=0.0, w=1.0):
    return pmm.BoneKey(frame, (x, 0.0, 0.0), (0.0, 0.0, 0.0, w), bytes(range(16)))


names = ["a", "b", "c"]
tracks = [[bone_key(0), bone_key(5, 1.0)], [bone_key(0)], []]
whole, table = motion.fingerprint_and_digests(names, tracks, motion.pack_bone_key)
checks.check("one-pass fingerprint equals digest_tracks", whole == motion.digest_tracks(names, tracks, motion.pack_bone_key))

# P6: vectorised morph sampling is bit-identical to the loop, key frames included.
bad = 0
for _ in range(400):
    frames = sorted(rng.sample(range(0, 300), rng.randint(1, 10)))
    keys = [pmm.MorphKey(f, struct.unpack("<f", struct.pack("<f", rng.uniform(-1, 1)))[0]) for f in frames]
    probe = sorted(set(frames) | set(rng.sample(range(-5, 310), 25)))
    for frame, value in zip(probe, morph_keys.sample_morph_many(keys, probe)):
        bad += float(value) != sample_morph(keys, frame)
checks.check("vectorised morph sampling is bit-identical", bad == 0, bad)

# C1: IK switches read from the display track.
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

# C1 in Blender: IK and the chain's rotation limit keyed CONSTANT on the active action.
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

# C8: names a VMD cannot hold whole reach their bone when no other bone shares them.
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

# C5: the additive switch read from and written to the accessory state.
acc = pmm.PmmAccessory()
acc.index, acc.name, acc.path, acc.additive = 0, "glow", "C:\\glow.x", True
acc.keys = [pmm.AccessoryKey(0, 1, -1, 0, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0), 1.0, 1)]
out = pmm.parse_pmm(writer.build_pmm(template, [], base.camera_keys, accessories=[acc]))
checks.check("additive accessory round trip", [a.additive for a in out.accessories] == [True])
acc.additive = False
out = pmm.parse_pmm(writer.build_pmm(template, [], base.camera_keys, accessories=[acc]))
checks.check("plain accessory stays plain", [a.additive for a in out.accessories] == [False])

acc.name = "カモメ町1.02_n.x"
acc.path = "C:\\Accessory\\カモメ町1.02_n.x"
section = bytearray(writer.write_accessories([acc]))
name_start = 6
record_start = name_start + pmm.ACCESSORY_NAME_LENGTH
section[name_start:record_start] = writer.fixed_string("garbled.x", pmm.ACCESSORY_NAME_LENGTH)
recovered, = pmm.read_accessories(pmm.Reader(section))
checks.check("accessory record survives a mismatched name table",
             (recovered.index, recovered.name, recovered.path, recovered.keys)
             == (acc.index, acc.name, acc.path, acc.keys))
section[record_start] = 255
try:
    pmm.read_accessories(pmm.Reader(section))
except pmm.PmmError as error:
    checks.check("invalid accessory slot and name mismatch rejected", "out of sync" in str(error))
else:
    checks.check("invalid accessory slot and name mismatch rejected", False)

# C6: play range bytes, and applying only what MMD switched on.
block = bytearray(28)
block[17], block[18], block[19] = 1, 1, 0
struct.pack_into("<ii", block, 20, 12, 345)
checks.check("play range decoded", pmm.read_play_range(bytes(block)) == pmm.PlayRange(12, 345, True, False, True))
written = pmm.parse_pmm(writer.build_pmm(template, [], base.camera_keys, (10, 90)))
checks.check("Create PMM range reads back as on", written.play_range[:4] == (10, 90, True, True), written.play_range)

# P7: a record hashed with a released add-on version still matches.
settings = scene.mmd_bridge
root = bpy.data.objects.new("rig_root", None)
current, legacy = plan_mod.part_settings("motion", scene, settings, root, "sig", None)
old = plan_mod.digest_values(
    ((0, 5, 0), plan_mod.mmd_tools_version(), round(retime.retime_factor(scene, settings), 6), round(plan_mod.current_scale(settings), 6), True, False, root.name),
    "CURVE",
    None,
    "sig",
)
checks.check("0.5.0 motion hash is a legacy match", old in legacy and current not in legacy)
saved = {"settings": old, "outputs": []}
part = plan_mod.PartPlan("motion")
part.exists, part.settings, part.legacy_settings = True, current, legacy
plan_mod.decide(part, saved, "", [], False, True)
checks.check("legacy record skips and is marked for upgrade", part.operation == plan_mod.SKIP and part.upgrade)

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

# The shared PMM reader reuses only exact source bytes and gives every caller its own copy.
project_readers = importlib.import_module("ninesync.project_readers")
project_readers.clear_pmm_cache()
cached_project = project_readers.read_pmm(template)
retime.retime_project(cached_project, 2.0)
cached_project.models[0].bones[0].clear()
cached_project.models[0].outside_bones[(0, 0)] = "an edited binding"
cached_project.models[0].opaque.clear()
fresh = project_readers.read_pmm(bytes(bytearray(template)))
checks.check("same PMM bytes reuse the parse", project_readers._parsed_pmm.cache_info().hits == 1)
checks.check("retiming and editing a returned PMM leaves the cached project intact",
             fresh.camera_keys == base.camera_keys and fresh.models[0].bones == base.models[0].bones
             and fresh.models[0].outside_bones == base.models[0].outside_bones
             and fresh.models[0].opaque == base.models[0].opaque)
original_model = fresh.models[0]
other_model = project_readers.read_pmm(template).models[0]
with patch.object(motion, "fingerprint_and_digests", wraps=motion.fingerprint_and_digests) as pack:
    fingerprint, tracks = motion.bone_fingerprint(original_model)
    tracks.clear()
    reused, other_tracks = motion.bone_fingerprint(other_model)
    checks.check("PMM copies reuse bone packing and receive independent digest tables",
                 pack.call_count == 1 and reused == fingerprint and bool(other_tracks))
    key = other_model.bones[0][0]
    x, y, z = key.location
    other_model.bones[0][0] = key._replace(location=(-x, y, z))
    edited, _ = motion.bone_fingerprint(other_model)
    intact, _ = motion.bone_fingerprint(original_model)
    checks.check("replacing a bone key bypasses the source fingerprint without overwriting it",
                 pack.call_count == 2 and edited != fingerprint and intact == fingerprint)
    other_model.bone_names[0] += " renamed"
    renamed, _ = motion.bone_fingerprint(other_model)
    checks.check("renaming a parsed track bypasses its source fingerprint",
                 pack.call_count == 3 and renamed != edited)
    retime.retime_project(fresh, 2.0)
    motion.bone_fingerprint(original_model)
    checks.check("retimed tracks are packed in their current time base", pack.call_count == 4)
project_readers.read_pmm(template[:-1] + bytes((template[-1] ^ 1,)))
checks.check("same-length PMM edits parse again", project_readers._parsed_pmm.cache_info().misses == 2)
project_readers.clear_pmm_cache()

# P1 helpers: one pass over the deform weights, faces found with numpy.
bpy.ops.mesh.primitive_grid_add(x_subdivisions=6, y_subdivisions=6)
grid = bpy.context.object
plus = grid.vertex_groups.new(name="UV_eye+X")
minus = grid.vertex_groups.new(name="UV_eye-Y")
other = grid.vertex_groups.new(name="UV_mouth+Y")
plus.add([0, 1, 2], 0.5, "REPLACE")
minus.add([2, 3], 0.25, "REPLACE")
other.add([30], 1.0, "REPLACE")
morphs = {
    "eye": types.SimpleNamespace(name="eye", data_type="VERTEX_GROUP", vertex_group_scale=2.0),
    "mouth": types.SimpleNamespace(name="mouth", data_type="VERTEX_GROUP", vertex_group_scale=1.0),
}
maps = uv.uv_offset_maps(grid, morphs)
checks.check("one-pass UV offsets", maps["eye"] == {0: [1.0, 0, 0, 0], 1: [1.0, 0, 0, 0], 2: [1.0, -0.5, 0, 0], 3: [0, -0.5, 0, 0]} and maps["mouth"] == {30: [0, 1.0, 0, 0]}, maps)
grid.data.polygons[0].material_index = 1
table = uv.face_table(grid.data)
expected = {p.material_index for p in grid.data.polygons if set(p.vertices) & {0, 30}}
checks.check("faces on the vertices found", uv.touched_material_indices(table, [0, 30], len(grid.data.vertices)) == expected, expected)
checks.check("no vertices, no faces", uv.touched_material_indices(table, [], len(grid.data.vertices)) == set())

# C11: a sync is one undo step.
checks.check("Sync Now pushes an undo step", "UNDO" in operators.MMDBRIDGE_OT_sync_now.bl_options)

# An importer exception leaves the user's subframe and logging intact.
link = importlib.import_module("ninesync.sync.mmd_tools_link")
frames = importlib.import_module("ninesync.sync.frames")
seen = []


class FailingImporter:
    def __init__(self, filepath):
        seen.append((scene.frame_current, scene.frame_subframe, frames.internal_frames_active()))

    def assign(self, obj):
        raise RuntimeError("test assignment failure")


original_modules = link.mmd_tools_modules
logger = logging.getLogger()
original_logging = (logger.level, list(logger.handlers))
link.mmd_tools_modules = lambda: (
    types.SimpleNamespace(VMDImporter=FailingImporter),
    None,
    types.SimpleNamespace(makePmxBoneMap=None),
)
try:
    for frame in (8, -8):
        scene.frame_set(frame, subframe=0.5)
        saved_frame = (scene.frame_current, scene.frame_subframe)
        try:
            link.run_importer("unused.vmd", 1.0, [fake], "fake", False)
        except RuntimeError as error:
            checks.check("importer assignment error is propagated", str(error) == "test assignment failure")
        checks.check(f"importer restores the subframe around {frame} on error",
                     (scene.frame_current, scene.frame_subframe) == saved_frame and not frames.internal_frames_active())
finally:
    link.mmd_tools_modules = original_modules
checks.check("importer uses internal frame zero", seen == [(0, 0.0, True)] * 2, seen)
checks.check("importer restores logging on error", (logger.level, logger.handlers) == original_logging)

grants = importlib.import_module("ninesync.sync.rigging.grants")
layer = bpy.context.view_layer
active_before = layer.objects.active
selected_before = list(bpy.context.selected_objects)
grant_rigs = []
for rig_index in range(2):
    data = bpy.data.armatures.new(f"Grant Batch {rig_index}")
    rig = bpy.data.objects.new(data.name, data)
    bpy.context.scene.collection.objects.link(rig)
    rig.select_set(True)
    layer.objects.active = rig
    bpy.ops.object.mode_set(mode="EDIT")
    for index in range(18):
        bone = data.edit_bones.new(f"Grant {index}")
        bone.head = (index, 0, 0)
        bone.tail = (index, 0, 1)
    source = data.edit_bones.new("Source")
    source.tail = (0, 0, 2)
    bpy.ops.object.mode_set(mode="OBJECT")
    for index, bone in enumerate(rig.pose.bones[:-1]):
        old = bone.constraints.new("TRANSFORM", name=grants.GRANT_ROTATION)
        old.target = rig
        old.subtarget = "Source"
        old.map_from = "ROTATION"
        old.from_rotation_mode = "ZYX"
        old.mute = index % 2 == 0
    rig.pose.bones["Grant 17"].constraints.new("LIMIT_ROTATION", name="Artist Limit")
    rig.select_set(False)
    grant_rigs.append(rig)
layer.objects.active = active_before
for obj in selected_before:
    obj.select_set(True)


def batch_grant_state():
    return [tuple((c.name, c.type, c.target, c.subtarget, c.mute, c.from_rotation_mode)
                  for c in bone.constraints if c.type == "TRANSFORM")
            for rig in grant_rigs for bone in rig.pose.bones]


def synthetic_grants(rig):
    return ((bone, 0.4) for bone in rig.pose.bones[:-1])


unmodified_grants = batch_grant_state()
with patch.object(grants, "partial_grants", synthetic_grants):
    configure_grant = grants.configure_rotation_grant

    def fail_second_grant(grant, old, share):
        if grant == grant_rigs[0].pose.bones[1].constraints.get(grants.GRANT_ROTATION):
            raise RuntimeError("injected grant assignment failure")
        configure_grant(grant, old, share)

    with patch.object(grants, "configure_rotation_grant", fail_second_grant):
        grants.batch_partial_grants(grant_rigs)
    checks.check("failed grant batch restores the original TRANSFORM constraints", batch_grant_state() == unmodified_grants)
    grants.batch_partial_grants(grant_rigs)

def batch_grant_matches(rig, index, bone):
    grant, = bone.constraints
    return (grant.name == grants.GRANT_ROTATION and grant.type == "COPY_ROTATION" and grant.target == rig
            and grant.subtarget == "Source" and grant.mute == (index % 2 == 0)
            and grant.target_space == grant.owner_space == "LOCAL" and grant.mix_mode == "AFTER"
            and abs(grant.influence - 0.4) < 1e-6)


checks.check("batched grants retain binding, mute and local rotation",
             all(batch_grant_matches(rig, index, bone) for rig in grant_rigs
                 for index, bone in enumerate(rig.pose.bones[:17])))
checks.check("multi-constraint stacks stay out of the batch", all(
    [c.name for c in rig.pose.bones["Grant 17"].constraints] == [grants.GRANT_ROTATION, "Artist Limit"]
    for rig in grant_rigs))
checks.check("grant batch preserves object mode, selection and active object",
             bpy.context.mode == "OBJECT" and layer.objects.active == active_before
             and list(bpy.context.selected_objects) == selected_before)
checks.check("grant batch cleans up the detached backup", bpy.data.objects.get("NineSync Grant Backup") is None)

core.unregister()
checks.finish()
