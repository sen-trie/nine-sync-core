import importlib
import json
import logging
import math
import os
import sys
import types
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import Checks, load, stage

import bpy
import numpy as np


stage("ninesync")
core = load("ninesync")
core.register()
animation = importlib.import_module("ninesync.common.animation")
light = importlib.import_module("ninesync.sync.light")
pmm = importlib.import_module("ninesync.pmm")
checks = Checks()
scene = bpy.context.scene


# mmd_tools patches this on; reproducing it keeps the test free of mmd_tools. It walks
# the channelbags itself so the test still runs against an older iter_fcurves.
def first_slot_fcurves(action):
    bags = [b for layer in action.layers for strip in layer.strips for b in strip.channelbags]
    return list(bags[0].fcurves) if bags else []


bpy.types.Action.fcurves = property(first_slot_fcurves)


def light_object(name):
    obj = bpy.data.objects.new(name, bpy.data.lights.new(name, "SUN"))
    scene.collection.objects.link(obj)
    return obj


shared = light_object("shared")
for frame in (0, 10, 100):
    shared.data.keyframe_insert("color", frame=frame)
    shared.keyframe_insert("location", frame=frame)
action = shared.animation_data.action
checks.check("setup: Blender shares one action", shared.data.animation_data.action == action)
checks.check("all slots read despite the shim", len(animation.iter_fcurves(action)) == 6)
own = animation.iter_fcurves(action, shared.animation_data.action_slot)
checks.check("slot scoping", {c.data_path for c in own} == {"location"})
checks.check("find_fcurve stays on its owner", animation.find_fcurve(shared.data, "location", 0) is None)
checks.check("find_fcurve finds the second slot", animation.find_fcurve(shared, "location", 0) is not None)

saved = animation.snapshot_outside([shared, shared.data], 0, 10)
checks.check("user keys saved once per curve", len(saved) == 6, len(saved))
shared.animation_data.action = None
shared.data.animation_data.action = None
restored = animation.restore_points(saved)
color_anim = shared.data.animation_data
paths = {c.data_path for c in animation.iter_fcurves(color_anim.action, color_anim.action_slot)}
checks.check("keys restored to the right ID", restored == 6 and paths == {"color"}, paths)

rig = light_object("rig")
light.ensure_light_rig = lambda scene, settings: (rig, rig)
project = types.SimpleNamespace(
    light_keys=[
        pmm.LightKey(0, (0.0, 0.0, 0.0), (-0.5, -1.0, 0.5)),
        pmm.LightKey(10, (1.0, 0.0, 0.0), (0.0, -1.0, 0.0)),
        pmm.LightKey(11, (0.0, 1.0, 0.0), (0.5, -1.0, 0.0)),
    ]
)
light.import_light(scene, project, scene.mmd_bridge)
location = rig.animation_data.action
color = rig.data.animation_data.action
checks.check("light actions are separate", location != color, (location.name, color.name))
checks.check("action names", (location.name, color.name) == ("MMDBridge_Light_loc", "MMDBridge_Light_color"))
for label, act in (("location", location), ("colour", color)):
    points = sorted(animation.iter_fcurves(act)[0].keyframe_points, key=lambda p: p.co[0])
    modes = [p.interpolation for p in points]
    checks.check("%s: linear, cut held constant" % label, modes == ["LINEAR", "CONSTANT", "LINEAR"], modes)
direction = animation.find_fcurve(rig, "location", 2)
checks.check("direction mapped to location", abs(direction.evaluate(0) - 1.0) < 1e-5)

# Dense light tracks also cut on adjacent nonnegative frames. The signed lead-in
# and the gaps between keys retain linear interpolation.
dense_frames = [i + i // 3 - 3 for i in range(180)]
project.light_keys = [
    pmm.LightKey(frame, (i % 2, .5, .25), (0.0, -1.0, i % 2))
    for i, frame in enumerate(dense_frames)
]
light.import_light(scene, project, scene.mmd_bridge)
dense_color = animation.find_fcurve(rig.data, "color", 0)
dense_dir = animation.find_fcurve(rig, "location", 1)
checks.check("dense light curve frames and values stay on their owners",
             [(p.co.x, p.co.y) for p in dense_color.keyframe_points]
             == [(frame, i % 2) for i, frame in enumerate(dense_frames)]
             and [(p.co.x, p.co.y) for p in dense_dir.keyframe_points]
             == [(frame, -(i % 2)) for i, frame in enumerate(dense_frames)])
checks.check("dense light preserves signed blends, gaps, and cuts",
             all(abs(dense_color.evaluate(frame) - value) < 1e-5
                 for frame, value in ((-2.5, .5), (-.5, .25), (1.5, 1.0), (3.5, .75))))

owner = bpy.data.objects.new("nla", None)
scene.collection.objects.link(owner)
anim = owner.animation_data_create()
bridge_track = anim.nla_tracks.new()
bridge_track.name = "bridge"
clip = bpy.data.actions.new("MMDBridge_clip")
clip.frame_range = (0, 10)
clip.use_frame_range = True
bridge_track.strips.new("clip", 0, clip)
user_track = anim.nla_tracks.new()
user_track.name = "user"
user_track.strips.new("mine", 0, bpy.data.actions.new("mine"))
animation.clear_bridge_nla([owner])
checks.check("emptied bridge track removed, user track kept", [t.name for t in anim.nla_tracks] == ["user"])
# rewrite_fcurve can mark the keys it writes (solved leg keys are Breakdowns).
keyed = bpy.data.objects.new("keyed", None)
scene.collection.objects.link(keyed)
keyed.location.x = 1.0
keyed.keyframe_insert("location", index=0, frame=1)
key_curve = animation.find_fcurve(keyed, "location", 0)
frames = [*range(-2, 20), 20.000061, 20.00025, 22]
points = key_curve.keyframe_points
points.clear()
points.add(len(frames))
# Bulk placement keeps both samples near frame 20 even when insert merges nearby keys.
points.foreach_set("co", np.array(list(zip(frames, range(len(frames)))), dtype=np.float32).ravel())
edge = points[-2]
edge.interpolation = "BEZIER"
edge.type = "BREAKDOWN"
edge.handle_left_type = "FREE"
edge.handle_left = (20, 10)
bulk, = animation.snapshot_outside([keyed], 0, 20)
checks.check("bulk snapshot preserves signed frames and the epsilon at the upper boundary",
             [p[0] for p in bulk[4]] == [-2, -1, edge.co[0], 22])
checks.check("bulk snapshot keeps artist metadata",
             bulk[4][-2][2:5] == ("BEZIER", edge.easing, (20, 10)) and bulk[4][-2][-1] == "BREAKDOWN")
all_keys, = animation.snapshot_outside([keyed], 0, 20, keep_all=lambda path: path == "location")
checks.check("keep-all bypasses range filtering", len(all_keys[4]) == len(frames))
animation.rewrite_fcurve(key_curve, [1, 2, 3], [0.0, 1.0, 2.0], "BREAKDOWN")
checks.check("rewrite_fcurve marks key type", [p.type for p in key_curve.keyframe_points] == ["BREAKDOWN"] * 3)
animation.rewrite_fcurve(key_curve, [1, 2], [0.0, 1.0])
checks.check("rewrite_fcurve leaves key type alone by default", [p.type for p in key_curve.keyframe_points] == ["KEYFRAME"] * 2)


def bake_key_signature(curve):
    return [
        (tuple(point.co), tuple(point.handle_left), tuple(point.handle_right),
         point.handle_left_type, point.handle_right_type, point.interpolation,
         point.type, point.easing, point.amplitude, point.back, point.period)
        for point in curve.keyframe_points
    ]


for frames, values in ((range(-1, 2), [0.0, 1.0, -0.5]), (range(1), [2.0])):
    animation.rewrite_fcurve(key_curve, frames, values, "BREAKDOWN")
    insert_signature = bake_key_signature(key_curve)
    animation.replace_baked_keys(key_curve, frames, values, (), preserve_insert_defaults=True)
    checks.check("bulk bake preserves inserted key defaults and handles",
                 bake_key_signature(key_curve) == insert_signature, len(frames))

# A same-named bridge track that does not hold the clip is dropped; the user's strips stay.
clips = importlib.import_module("ninesync.sync.clips")
stale_owner = bpy.data.objects.new("stale", None)
scene.collection.objects.link(stale_owner)
stale_anim = stale_owner.animation_data_create()
kept_clip = bpy.data.actions.new("MMDBridge_kept")
kept_clip.frame_range = (0, 10)
kept_clip.use_frame_range = True
old_clip = bpy.data.actions.new("MMDBridge_old")
old_clip.frame_range = (0, 10)
old_clip.use_frame_range = True
for action in (kept_clip, old_clip):
    track = stale_anim.nla_tracks.new()
    track.name = "MMDBridge_x_motion"
    track.strips.new(action.name, 0, action)
clips.drop_stale_tracks(stale_anim, "MMDBridge_x_motion", kept_clip)
left = [s.action.name for t in stale_anim.nla_tracks for s in t.strips]
checks.check("stale same-named track dropped, the clip's kept", left == ["MMDBridge_kept"], left)
checks.check("a clip another rig plays is not reused", clips.owned_clip(stale_owner, old_clip, ("none",)) is None)
checks.check("a clip this rig plays is reused", clips.owned_clip(stale_owner, kept_clip, ("none",)) == kept_clip)

signed_owner = bpy.data.objects.new("signed", None)
scene.collection.objects.link(signed_owner)
signed_anim = signed_owner.animation_data_create()


def signed_action(start, end):
    signed_anim.action = None
    for frame, value in ((start, 2), (0, 0), (end, 8)):
        signed_owner.location.x = value
        signed_owner.keyframe_insert("location", index=0, frame=frame)


signed_action(-12, 12)
signed_clip = clips.place_clip(signed_owner, None, "signed", "MMDBridge_signed", None)
signed_strip = signed_anim.nla_tracks[0].strips[0]
pointer = signed_strip.as_pointer()
signed_action(-24, 24)
signed_clip = clips.place_clip(signed_owner, signed_clip, "signed", "MMDBridge_signed", None)
checks.check("retimed signed clip preserves the strip and aligns both bounds",
             signed_strip.as_pointer() == pointer and signed_strip.action == signed_clip
             and (signed_strip.frame_start, signed_strip.frame_end) == (-24, 24),
             (signed_strip.frame_start, signed_strip.frame_end))
scene.frame_set(24)
checks.check("retimed signed clip plays its final authored pose", abs(signed_owner.location.x - 8) < 1e-5,
             signed_owner.location.x)

morph_keys = importlib.import_module("ninesync.sync.morph_keys")
for start, expected in ((0, -24), (3, 3)):
    signed_strip.frame_start_ui = start
    signed_action(-24, 24)
    signed_clip = clips.place_clip(signed_owner, signed_clip, "signed", "MMDBridge_signed", None,
                                   legacy_bake_start=0)
    checks.check("legacy remap timing at strip start %d" % start,
                 signed_strip.frame_start == expected and signed_strip.frame_end == expected + 48)
morph_model = pmm.PmmModel()
morph_model.morph_names = ["face", "expression"]
morph_model.morphs = [
    [pmm.MorphKey(0, 0), pmm.MorphCurveKey(10, 0, "BEZIER", (.2, .8, .4, .5)),
     pmm.MorphCurveKey(16, .5, "CONSTANT")],
    [pmm.MorphKey(0, .1), pmm.MorphKey(16, .3)],
]
mesh = bpy.data.meshes.new("morph mesh")
mesh.from_pydata([(0, 0, 0)], [], [])
face = bpy.data.objects.new("face", mesh)
scene.collection.objects.link(face)
face.shape_key_add(name="Basis")
face_key = face.shape_key_add(name="face")
offset = types.SimpleNamespace(name="face", morph_type="vertex_morphs", factor=.5)
group = types.SimpleNamespace(name="expression", data=[offset])
root = types.SimpleNamespace(mmd_root=types.SimpleNamespace(group_morphs=[group]))
morph_keys.ensure_morph_keys([face], morph_model, {name: name for name in morph_model.morph_names}, root)
mixed = animation.find_fcurve(mesh.shape_keys, face_key.path_from_id("value"), 0)
direct, contribution = [morph_keys.WeightTrack(track) for track in morph_model.morphs]
samples = [step / 20.0 for step in range(321)]
max_error = max(abs(mixed.evaluate(frame) - direct.at(frame) - .5 * contribution.at(frame)) for frame in samples)
checks.check("unbound group sums preserve a handle-only morph and the final step", max_error < .0003, max_error)

twist_easing = importlib.import_module("ninesync.sync.rigging.twist_easing")
twist = light_object("twist interpolation")
for frame, value in ((-2, 0.0), (6, 1.0), (12, 0.25)):
    twist.location.x = value
    twist.keyframe_insert("location", index=0, frame=frame)
curve = animation.find_fcurve(twist, "location", 0)
for point in curve.keyframe_points:
    point.handle_left_type = point.handle_right_type = "FREE"
before_tail = (tuple(curve.keyframe_points[1].handle_right), tuple(curve.keyframe_points[2].handle_left))
easing = (14, 88, 109, 124)
arc = math.radians(70)
spans = np.asarray(twist_easing.twist_cubics(math.cos(arc), easing, 8))
twist_easing.write_twist_segments(curve, twist_easing.key_coordinates(curve), [(0, 1, spans)])
angle_errors = []
for i in range(257):
    t = i / 256
    eased = twist_easing.bezier_ease(*easing, t)
    weight = curve.evaluate(-2 + 8 * t)
    angle = math.atan2(weight * math.sin(arc), 1 - weight + weight * math.cos(arc))
    angle_errors.append(math.degrees(2 * abs(angle - eased * arc)))
checks.check("twist curves follow the source arc at fractional and signed frames", max(angle_errors) < 0.05,
             max(angle_errors))
checks.check("twist fitting preserves authored endpoints and later keys",
             all(curve.evaluate(frame) == value for frame, value in ((-2, 0.0), (6, 1.0), (12, 0.25))))
after_tail = (tuple(curve.keyframe_points[-2].handle_right), tuple(curve.keyframe_points[-1].handle_left))
checks.check("twist fitting preserves handles on adjacent segments", before_tail == after_tail, after_tail)

del bpy.types.Action.fcurves

uv = importlib.import_module("ninesync.sync.uv_morphs")

# One pass over the deform weights, faces found with numpy.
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

operators = importlib.import_module("ninesync.ui.operators")

# A sync is one undo step.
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
            link.run_importer("unused.vmd", 1.0, [grid], "grid", False)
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

# Simulate MMD Tools' controller tags without installing it in this test profile.
with patch.object(bpy.types.Object, "mmd_type", property(lambda obj: obj.get("rig_kind")), create=True):
    other = bpy.data.scenes.new("Other rig scene")
    for kind, data in (("CAMERA", bpy.data.cameras.new("Test camera")),
                       ("LIGHT", bpy.data.lights.new("Test light", "SUN"))):
        root = bpy.data.objects.new("Controller " + kind, None)
        root["rig_kind"] = kind
        target = bpy.data.objects.new("Synced " + kind, data)
        prop = bpy.data.objects.new("User prop " + kind, None)
        for obj in (root, target, prop):
            scene.collection.objects.link(obj)
        target.parent = root
        prop.parent = target
        other.collection.objects.link(target)
        checks.check(kind + " shared with another scene is protected",
                     not core.sync.rigs.remove_rig(scene, root) and target.name in other.objects)
        other.collection.objects.unlink(target)
        checks.check(kind + " cleanup keeps unrelated children",
                     core.sync.rigs.remove_rig(scene, root) and prop.name in scene.objects and prop.parent is None
                     and "Synced " + kind not in scene.objects)

    projects = core.sync.projects
    settings = scene.mmd_bridge
    settings.filepath = "rigs.pmm"
    source = core.sync.plan.source_identity(settings)
    scene.ninesync_output_sources = json.dumps({k: {"source": source} for k in ("camera", "light")})
    for kind, name, data in (("CAMERA", "MMD_Camera", bpy.data.cameras.new("Project camera")),
                             ("LIGHT", "MMD_Sun", bpy.data.lights.new("Project sun", "SUN"))):
        collection = core.sync.rigs.ensure_collection(scene, name)
        root = bpy.data.objects.new("Project " + kind, None)
        root["rig_kind"] = kind
        root["mmd_bridge_scale"] = 1.0
        target = bpy.data.objects.new("Child " + kind, data)
        target.parent = root
        for obj in (root, target):
            collection.objects.link(obj)
    other.collection.objects.link(target)
    checks.check("unlink preview protects shared sun",
                 dict(projects.unlink_plan(scene, -1)[1])["Project LIGHT"].startswith("Shared with"))
    other.collection.objects.unlink(target)
    checks.check("rig-only project previews both deletions",
                 dict(projects.unlink_plan(scene, -1)[1]) == {"Project CAMERA": "", "Project LIGHT": ""})
    projects.unlink(scene, -1, delete_objects=True)
    checks.check("unlink removes controllers, camera and sun data and ownership",
                 "Project CAMERA" not in scene.objects and "Project LIGHT" not in scene.objects
                 and "Project camera" not in bpy.data.cameras and "Project sun" not in bpy.data.lights
                 and not json.loads(scene.ninesync_output_sources or "{}"))

core.unregister()
checks.finish()
