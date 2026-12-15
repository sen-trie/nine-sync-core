import importlib
import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import REPO, Checks, load, stage

import bpy


# 0.9.2 fixes, without mmd_tools: baked camera and light tracks are retimed like any other
# while isolated cuts stay cuts; the export merges the NLA clips a sync leaves with the
# active action and adds initial keys, then puts every ID back; a hidden bone holding one
# pose is not reported as keyed.
stage("ninesync")
core = load("ninesync")
core.register()
pmm = importlib.import_module("ninesync.pmm")
retime = importlib.import_module("ninesync.sync.retime")
export_actions = importlib.import_module("ninesync.sync.export_actions")
project_export = importlib.import_module("ninesync.sync.project_export")
checks = Checks()


def frames(keys):
    return [k.frame for k in keys]


def visibility(frame_list):
    return [pmm.VisibilityKey(f, 1) for f in frame_list]


baked = visibility(range(300))
for factor, last in ((0.8, 239), (2.0, 598)):
    out = retime.retime_keys(baked, factor, True)
    checks.check("baked track retimed at x%g ends on %d" % (factor, last), frames(out)[-1] == last, frames(out)[-3:])
cuts = retime.retime_keys(visibility([0, 100, 101, 200]), 0.8, True)
checks.check("isolated cut kept at 24 fps", frames(cuts) == [0, 80, 81, 160], frames(cuts))
cuts = retime.retime_keys(visibility([0, 100, 101, 200]), 2.0, True)
checks.check("isolated cut kept at 60 fps", frames(cuts) == [0, 200, 201, 400], frames(cuts))
pair_then_run = retime.retime_keys(visibility([0, 50, 51, 100, 101, 102]), 2.0, True)
checks.check("a run of three is not a cut", frames(pair_then_run) == [0, 100, 101, 200, 202, 204], frames(pair_then_run))

# Export sources: a clip on the NLA plus the user's active action above it.
obj = bpy.data.objects.new("ExportProbe", None)
bpy.context.scene.collection.objects.link(obj)
clip = bpy.data.actions.new("MMDBridge_probe_clip")
anim = obj.animation_data_create()
anim.action = clip
for frame, value in ((0, 1.0), (10, 2.0)):
    obj.location.x = value
    obj.keyframe_insert("location", index=0, frame=frame)
    obj.location.z = value * 10
    obj.keyframe_insert("location", index=2, frame=frame)
anim.action = None
track = anim.nla_tracks.new()
strip = track.strips.new(clip.name, 0, clip)
mine = bpy.data.actions.new("UserEdits")
anim.action = mine
obj.location.z = 99.0
obj.keyframe_insert("location", index=2, frame=5)
obj.rotation_euler.y = 0.5
actions_before = set(bpy.data.actions)
with export_actions.export_actions({obj: [("rotation_euler", 1, 0.5)]}) as warnings:
    merged = obj.animation_data.action
    curves = {(c.data_path, c.array_index): c for c in export_actions.iter_fcurves(merged)}
    checks.check("export reads a temp action", merged not in (clip, mine), merged.name)
    checks.check("clip channel exported", ("location", 0) in curves and [p.co.x for p in curves[("location", 0)].keyframe_points] == [0.0, 10.0])
    checks.check("active action replaces the clip channel", [p.co.y for p in curves[("location", 2)].keyframe_points] == [99.0])
    checks.check("initial key added at frame 0", [tuple(p.co) for p in curves[("rotation_euler", 1)].keyframe_points] == [(0.0, 0.5)])
    checks.check("no warnings for a plain clip", warnings == [], warnings)
checks.check("active action restored", obj.animation_data.action == mine)
checks.check("clip untouched", [tuple(p.co) for p in export_actions.iter_fcurves(clip)[0].keyframe_points] == [(0.0, 1.0), (10.0, 2.0)])
checks.check("temp action removed", set(bpy.data.actions) == actions_before)

strip.scale = 2.0
with export_actions.export_actions({obj: []}) as warnings:
    pass
checks.check("scaled clip is named, not exported", len(warnings) == 1 and "scaled" in warnings[0], warnings)

key = pmm.BoneKey if hasattr(pmm, "BoneKey") else None
if key is not None:
    still = [key(0, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0), b""), key(1, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0), b"")]
    moves = still + [key(9, (0.0, 1.0, 0.0), (0.0, 0.0, 0.0, 1.0), b"")]
    checks.check("hidden bone holding one pose is not keyed", not project_export.plays_later(still))
    checks.check("hidden bone that moves later is keyed", project_export.plays_later(moves))
else:
    checks.check("pmm.BoneKey exists", False)

bone_morphs = importlib.import_module("ninesync.sync.bone_morphs")
frames_ = list(range(1001))
rows = [(1.0, 0.0) if f < 600 else (1.0 + (f - 600) * 0.01, 0.0) for f in frames_]
kept = bone_morphs.thin_linear(frames_, rows)
kept_frames = [frames_[i] for i in kept]
checks.check("held stretch dropped whole, ramp keyed at most every 120 frames", kept_frames[:2] == [0, 600] and kept_frames[-1] == 1000 and all(b - a <= 120 for a, b in zip(kept_frames[1:], kept_frames[2:])) and len(kept_frames) <= 6, kept_frames)
wave = [(float(f % 2),) for f in range(20)]
checks.check("alternating values keep every key", len(bone_morphs.thin_linear(list(range(20)), wave)) == 20)

# An old checklist can contain another scene's rig even before the next refresh.
scene = bpy.context.scene
other = bpy.data.scenes.new("Other")
temporary_type = not hasattr(bpy.types.Object, "mmd_type")
if temporary_type:
    bpy.types.Object.mmd_type = bpy.props.StringProperty()


def model(owner):
    root = bpy.data.objects.new("Model", None)
    root.mmd_type = "ROOT"
    arm = bpy.data.objects.new("Rig", bpy.data.armatures.new("Rig"))
    owner.collection.objects.link(root)
    owner.collection.objects.link(arm)
    arm.parent = root
    return root


local = model(scene)
foreign = model(other)
settings = other.mmd_bridge
settings.export_items.add().target = local
project_export.refresh_export_items(settings)
checks.check("export checklist follows its owning scene even when inactive",
             [item.target for item in settings.export_items] == [foreign])
other.collection.objects.unlink(foreign.children[0])
project_export.refresh_export_items(settings)
checks.check("a root without a local rig drops out of export", not settings.export_items)
if temporary_type:
    del bpy.types.Object.mmd_type


writer = importlib.import_module("ninesync.pmm_writer")

template = open(os.path.join(REPO, "assets", "kagamine.pmm"), "rb").read()
base = pmm.parse_pmm(template)

# MMD keeps 19 bytes of a bone name even when that splits a Shift-JIS character,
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

# The additive switch read from and written to the accessory state.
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

# Play range bytes, and applying only what MMD switched on.
block = bytearray(28)
block[17], block[18], block[19] = 1, 1, 0
struct.pack_into("<ii", block, 20, 12, 345)
checks.check("play range decoded", pmm.read_play_range(bytes(block)) == pmm.PlayRange(12, 345, True, False, True))
written = pmm.parse_pmm(writer.build_pmm(template, [], base.camera_keys, (10, 90)))
checks.check("Create PMM range reads back as on", written.play_range[:4] == (10, 90, True, True), written.play_range)

core.unregister()
checks.finish()
