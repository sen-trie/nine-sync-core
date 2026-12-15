import importlib
import json
import os
import random
import struct
import sys
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import REPO, Checks, load, sample_morph, stage

import bpy


# Change detection and planning with plain armatures, without mmd_tools.
stage("ninesync")
core = load("ninesync")
core.register()
pmm = importlib.import_module("ninesync.pmm")
motion = importlib.import_module("ninesync.sync.motion")
bone_print = lambda model: motion.digest_tracks(model.bone_names, model.bones, motion.pack_bone_key)
morph_print = lambda model: motion.digest_tracks(model.morph_names, model.morphs, motion.pack_morph_key)
bone_digests = lambda model: motion.fingerprint_and_digests(model.bone_names, model.bones, motion.pack_bone_key)[1]
plan_mod = importlib.import_module("ninesync.sync.plan")
pmx_visibility = importlib.import_module("ninesync.sync.rigging.pmx_visibility")
state = importlib.import_module("ninesync.sync.sync_state")
analysis = importlib.import_module("ninesync.sync.analysis")
engine = importlib.import_module("ninesync.sync.engine")
progress = importlib.import_module("ninesync.sync.progress")
timing = importlib.import_module("ninesync.common.timing")
scene_utils = importlib.import_module("ninesync.common.scene_utils")
checks = Checks()
INTERP = bytes(range(16))


def make_model(index=0, name="m", shift=0.0):
    model = pmm.PmmModel()
    model.index = index
    model.name = name
    model.bone_names = ["center"]
    model.bones = [
        [
            pmm.BoneKey(0, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0), INTERP),
            pmm.BoneKey(10, (shift, 1.0, 0.0), (0.0, 0.0, 0.0, 1.0), INTERP),
        ]
    ]
    model.morph_names = ["smile"]
    model.morphs = [[pmm.MorphKey(0, 0.0), pmm.MorphKey(5, 1.0)]]
    return model


# Fingerprints.
base = make_model()
named = make_model()
named.path = "fixture.pmx"
named.name_addressed = True
named.bone_names = ["unmapped", "center", "duplicate", "ik"]
named.bones = [named.bones[0]] * 4
named.constraints = [3]
with patch.object(pmx_visibility, "read_visibility", return_value=(
    ("ik", "duplicate", "center", "duplicate"), (0, 1, 2),
)) as visibility:
    checks.check("name-addressed motion uses its own visibility rules by default",
                 pmx_visibility.hidden_tracks(named, {}, __file__) == () and not visibility.called)
    checks.check("PMM visibility matches unique hidden FK names across different track order",
                 pmx_visibility.hidden_tracks(named, {}, __file__, match_pmm=True) == (1,))
named.bone_names = ["左腕", "左腕捩"]
arm = SimpleNamespace(rotation_mode="QUATERNION")
table = {name: arm for name in named.bone_names}
checks.check("name-addressed PMX motion fits large arm turns",
             list(plan_mod.twist_tracks(named, table, {}, ())) == [(arm, named.bones[0])])
checks.check("fingerprint is deterministic", bone_print(base) == bone_print(make_model()))
checks.check("value change detected", bone_print(base) != bone_print(make_model(shift=1.0)))
changed = make_model()
key = changed.bones[0][1]
changed.bones[0][1] = key._replace(interpolation=bytes(reversed(INTERP)))
checks.check("interpolation-only change detected", bone_print(base) != bone_print(changed))
changed = make_model()
changed.morphs[0][1] = pmm.MorphKey(5, 0.5)
checks.check("morph change leaves motion alone", bone_print(base) == bone_print(changed))
checks.check("morph change detected", morph_print(base) != morph_print(changed))
renamed = make_model()
renamed.bone_names = ["other"]
checks.check("bone name is part of the fingerprint", bone_print(base) != bone_print(renamed))
table = bone_digests(base)
other = make_model(shift=1.0)
moved = bone_digests(other)
checks.check("track digests name the change", plan_mod.changed_tracks(table, moved) == ["center"])
checks.check("unchanged tracks are not named", plan_mod.changed_tracks(table, dict(table)) == [])
checks.check("removed tracks are named", plan_mod.changed_tracks(table, {}) == ["center"])
checks.check("records without tracks stay unknown", plan_mod.changed_tracks(None, moved) is None)
empty = pmm.PmmModel()
checks.check("empty tracks fingerprint", len(bone_print(empty)) == 32)
twin_a, twin_b = make_model(0, "same"), make_model(1, "same")
checks.check("duplicate names keep separate keys", scene_utils.model_key(twin_a) != scene_utils.model_key(twin_b))

# Outside parents across models: a bound model's motion fingerprint follows its parent
# model's motion, and parents sync before the models bound to them.
def bind(model, parent_index, bone=0):
    model.outside_parents = [0]
    model.outside_keys = [pmm.OutsideKey(0, ((parent_index, bone),))]
    return model


parent, child = make_model(0, "parent"), bind(make_model(1, "child"), 0)
checks.check("parent model found", motion.outside_parent_models(child) == {0})
checks.check("unbound model has no parent motion", motion.outside_parent_motion(parent, [parent, child]) == "")
before = motion.outside_parent_motion(child, [parent, child])
posed_parent = make_model(0, "parent")
posed_parent.saved_bone_poses[0] = posed_parent.bones[0][-1]._replace(frame=0)
checks.check("a saved hidden parent pose invalidates the child's bake",
             motion.outside_parent_motion(child, [posed_parent, child],
                                          saved_poses=lambda model: model.saved_bone_poses) != before)
checks.check("an unused saved parent pose leaves the child's bake alone",
             motion.outside_parent_motion(child, [posed_parent, child], saved_poses=lambda model: {}) == before)
moved_parent = make_model(0, "parent", shift=1.0)
checks.check("parent motion edit changes the child", motion.outside_parent_motion(child, [moved_parent, child]) != before)
morphed = make_model(0, "parent")
morphed.morphs[0][1] = pmm.MorphKey(5, 0.5)
checks.check("parent morph edit leaves the child", motion.outside_parent_motion(child, [morphed, child]) == before)
shared = {}
motion.bone_fingerprint(parent, shared)
checks.check("shared fingerprint memo gives the same hash", motion.outside_parent_motion(child, [parent, child], shared) == before)
checks.check("memo holds the plain fingerprint", shared[0] == motion.fingerprint_and_digests(parent.bone_names, parent.bones, motion.pack_bone_key))
released = make_model(1, "child")
released.outside_parents = [0]
released.outside_keys = [pmm.OutsideKey(0, ((pmm.OUTSIDE_FREE, 0),))]
checks.check("released slot has no parent model", motion.outside_parent_models(released) == set())
self_bound = bind(make_model(1, "child"), 1)
checks.check("self binding has no parent model", motion.outside_parent_models(self_bound) == set())
checks.check("parents sync first", motion.outside_parent_order([child, parent]) == [0, 1])
chain = [bind(make_model(0, "a"), 1), bind(make_model(1, "b"), 2), make_model(2, "c")]
checks.check("parent chains sync root first", motion.outside_parent_order(chain) == [2, 1, 0])
loop = [bind(make_model(0, "a"), 1), bind(make_model(1, "b"), 0), make_model(2, "c")]
checks.check("bound cycles keep every model once", sorted(motion.outside_parent_order(loop)) == [0, 1, 2])
missing = [bind(make_model(0, "a"), 5)]
checks.check("parent outside the PMM is ignored", motion.outside_parent_order(missing) == [0])
# A two-handed weapon listed first: its root rides the body's hand by a live constraint,
# the body's solved bone follows the weapon. The weapon must sync first in either order.
weapon, body = bind(make_model(0, "weapon"), 1), bind(make_model(1, "body"), 0)
live = lambda model, bone: model.index == 0
checks.check("weapon first: without live bindings the body syncs first", motion.outside_parent_order([weapon, body]) == [1, 0])
checks.check("weapon first: a live binding adds no order", motion.outside_parent_order([weapon, body], live) == [0, 1])
checks.check("body first: same order", motion.outside_parent_order([body, weapon], live) == [0, 1])
checks.check("live bindings are left out of the parent models", motion.outside_parent_models(weapon, live) == set())

# Summaries.
rest = pmm.BoneKey(0, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0), INTERP)
base.bone_names.append("idle")
base.bones.append([rest])
base.morph_names.append("unused")
base.morphs.append([pmm.MorphKey(0, 0.0)])
summary = motion.summarize_model(base)
checks.check("lone rest key is not animation", summary.animated_bones == 1 and summary.bone_tracks == 2, summary.animated_bones)
checks.check("zero morph is not animation", summary.animated_morphs == 1)
checks.check("key totals", summary.bone_keys == 3 and summary.morph_keys == 3)
checks.check("ranges", summary.bone_range == (0, 10) and summary.morph_range == (0, 5))
checks.check("long names reach mmd_tools cut", len(motion.vmd_bone_name("あ" * 10).encode("cp932")) <= 15)

# Selective VMD.
full = pmm.build_vmd(make_model())
bones_only = pmm.build_vmd(make_model(), morphs=False)
morphs_only = pmm.build_vmd(make_model(), bones=False)
checks.check("full VMD is unchanged by the options", full == pmm.build_vmd(make_model(), bones=True, morphs=True))
checks.check("bones-only VMD drops morph frames", len(bones_only) == len(full) - 2 * pmm.MORPH_FRAME.size)
checks.check("morphs-only VMD drops bone frames", len(morphs_only) == len(full) - 2 * pmm.BONE_FRAME.size)

# Output comparison.
entry = {"owner": "arm", "action": "a", "digest": "1", "linked": True}
checks.check("same output ok", state.compare_outputs([entry], [dict(entry)], True)[0] == "ok")
checks.check("content change is an edit", state.compare_outputs([entry], [dict(entry, digest="2")], True)[0] == "edited")
checks.check("new action is a switch", state.compare_outputs([entry], [dict(entry, action="b", digest="2")], True)[0] == "switched")
checks.check("renamed action stays valid", state.compare_outputs([entry], [dict(entry, action="b")], True)[0] == "ok")
checks.check("no clips: other action is an edit", state.compare_outputs([entry], [dict(entry, action="b", digest="2")], False)[0] == "edited")
checks.check("gone action", state.compare_outputs([entry], [dict(entry, action="", digest="")], True)[0] == "missing")
checks.check("detached action", state.compare_outputs([entry], [dict(entry, linked=False)], True)[0] == "missing")
checks.check("gone owner", state.compare_outputs([entry], [], True)[0] == "missing")


# Decision table.
def decide(saved, current=None, changed=False, settings="s"):
    plan = plan_mod.PartPlan("motion")
    plan.exists = True
    plan.settings = settings
    plan_mod.decide(plan, saved, "Not synced yet", current if current is not None else [dict(entry)], changed, True)
    return plan


saved = {"settings": "s", "outputs": [entry]}
edited = [dict(entry, digest="2")]
checks.check("no record updates", decide(None).operation == plan_mod.UPDATE)
checks.check("unchanged skips", decide(saved).operation == plan_mod.SKIP)
checks.check("edit alone is kept", decide(saved, edited).operation == plan_mod.SKIP)
checks.check("settings update", decide(saved, settings="x").operation == plan_mod.UPDATE)
checks.check("settings over an edit block", decide(saved, edited, settings="x").operation == plan_mod.BLOCKED)
source = decide(saved, edited, changed=True)
checks.check("new keys over an edit warn", source.operation == plan_mod.UPDATE and source.warnings, source.operation)

# Action digest and records with real Blender data.
action = bpy.data.actions.new("t")
slot = action.slots.new(id_type="OBJECT", name="t")
strip = action.layers.new("l").strips.new(type="KEYFRAME")
bag = strip.channelbags.new(slot)
curve = bag.fcurves.new("location", index=0)
curve.keyframe_points.insert(1.0, 1.0)
first = state.action_digest(action)
checks.check("digest repeats", first == state.action_digest(action))
curve.keyframe_points[0].co[1] = 2.0
checks.check("digest sees a value edit", first != state.action_digest(action))
second = state.action_digest(action)
curve.keyframe_points[0].interpolation = "CONSTANT"
checks.check("digest sees an interpolation edit", second != state.action_digest(action))

# A plan over a scene with no matching rig.
scene = bpy.context.scene
settings = scene.mmd_bridge
settings.filepath = "//none.pmm"
project = pmm.PmmProject()
project.models = [make_model(0, "unmapped"), make_model(1, "off")]
disabled = settings.targets.add()
disabled.key = scene_utils.model_key(project.models[1])
disabled.pmm_name = "off"
disabled.enabled = False
before = (len(bpy.data.objects), len(bpy.data.actions), len(bpy.data.texts))
plan = plan_mod.build_plan(scene, project)
checks.check("planning writes no data", before == (len(bpy.data.objects), len(bpy.data.actions), len(bpy.data.texts)))
checks.check("no target blocks", plan.items[0].operation == plan_mod.BLOCKED and plan.items[0].reason, plan.items[0].operation)
checks.check("unassigned mapping", plan.items[0].mapping == "unassigned")
checks.check("disabled is not selected", not plan.items[1].selected and not plan.items[1].run_parts)
checks.check("planning added no rows", len(settings.targets) == 1)

# Records.
row = settings.targets[0]
row.sync_record = "not json"
checks.check("bad record reads as none", state.read_record(row) is None)
row.sync_record = json.dumps({"version": state.RECORD_VERSION + 1})
checks.check("future record reads as none", state.read_record(row) is None)
row.sync_record = json.dumps({"version": state.RECORD_VERSION, "parts": {"motion": {}, "shape": {}}})
state.forget_parts(row, ("motion",))
checks.check("failure forgets only its part", sorted(state.read_record(row)["parts"]) == ["shape"])
row.sync_record = ""

# Preview of unreadable input.
analysis.clear_analysis()
settings.filepath = ""
checks.check("no PMM selected", analysis.analyze(scene).error == "No PMM selected")
settings.filepath = os.path.join(REPO, "__init__.py")
result = analysis.analyze(scene)
checks.check("malformed PMM reported", "PMM" in result.error and result.plan is None, result.error)
settings.filepath = os.path.join(REPO, "assets", "kagamine.pmm")
result = analysis.analyze(scene)
checks.check("real PMM analysed", result.plan is not None and not result.error, result.error)
checks.check("fresh preview is not stale", not analysis.current_analysis(scene).stale)
settings.uv_morphs = not settings.uv_morphs
checks.check("setting change marks it stale", analysis.current_analysis(scene).stale)
settings.uv_morphs = not settings.uv_morphs

# Progress.
bar = progress.SyncProgress()
bar.begin()
bar.update(0.5, "half")
bar.update(0.2, "earlier")
checks.check("progress never runs backward", progress.progress_state()["fraction"] == 0.5)
bar.end()
bar.end()
checks.check("progress ends and repeats safely", not progress.progress_state()["active"])

# Driver exits.
settings.filepath = os.path.join(REPO, "__init__.py")
checks.check("failed sync returns False", engine.run_sync(scene) is False)
checks.check("failed sync released", not engine.sync_running() and not progress.progress_state()["active"])
checks.check("failure reaches the status", "PMM read failed" in settings.status, settings.status)
settings.filepath = os.path.join(REPO, "assets", "kagamine.pmm")
driver = engine.SyncDriver(scene)
driver.step()
driver.cancel()
while driver.step():
    pass
checks.check("cancel outcome", driver.outcome == "cancelled", driver.outcome)
checks.check("cancel released", not engine.sync_running() and not progress.progress_state()["active"])
driver = engine.SyncDriver(scene)
driver.step()
engine.abandon_sync()
checks.check("abandoned sync released", not engine.sync_running() and not progress.progress_state()["active"])

# Keys on bones hidden in the PMX: still imported, but reported because MMD ignores them.
arm_data = bpy.data.armatures.new("hidden_rig")
rig = bpy.data.objects.new("hidden_rig", arm_data)
bpy.context.scene.collection.objects.link(rig)
bpy.context.view_layer.objects.active = rig
bpy.ops.object.mode_set(mode="EDIT")
for bone_name in ("center", "still"):
    edit_bone = arm_data.edit_bones.new(bone_name)
    edit_bone.tail = (0.0, 0.0, 1.0)
bpy.ops.object.mode_set(mode="OBJECT")
hidden_model = make_model()
hidden_model.bone_names = ["center", "still"]
hidden_model.bones.append([pmm.BoneKey(0, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0), INTERP)])
table = {bone.name: bone for bone in rig.pose.bones}
checks.check("visible bones not reported", plan_mod.map_bones(hidden_model, table, {}).hidden == [])
for bone in rig.pose.bones:
    if hasattr(bone, "hide"):
        bone.hide = True
    else:
        bone.bone.hide = True
report = plan_mod.map_bones(hidden_model, table, {})
checks.check("moving hidden bone reported", report.hidden == ["center"], report.hidden)
checks.check("hidden bone keys still imported", report.matched == 2 and report.lost_keys == 0)

# A converted model with the same PMX name in a different scene is a separate rig.
targets = importlib.import_module("ninesync.sync.targets")
other_scene = bpy.data.scenes.new("Other playback scene")


class TestRootNames(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty()
    name_e: bpy.props.StringProperty()


bpy.utils.register_class(TestRootNames)
bpy.types.Object.mmd_root = bpy.props.PointerProperty(type=TestRootNames)
bpy.types.Object.mmd_type = bpy.props.StringProperty()
first_root = bpy.data.objects.new("First conversion", None)
second_root = bpy.data.objects.new("Second conversion", None)
second_rig = bpy.data.objects.new("Second scene armature", arm_data)
try:
    scene.collection.objects.link(first_root)
    other_scene.collection.objects.link(second_root)
    other_scene.collection.objects.link(second_rig)
    rig.parent = first_root
    second_rig.parent = second_root
    for root in (first_root, second_root):
        root.mmd_type = "ROOT"
        root.mmd_root.name = hidden_model.name
    project = pmm.PmmProject()
    project.models = [hidden_model]
    other_settings = other_scene.mmd_bridge
    targets.refresh_targets(other_settings, project)
    row, = other_settings.targets
    checks.check("automatic matching uses the settings' scene", row.target == second_root, row.target)
    row.target = first_root
    first_root.empty_display_size = 10.0
    other_settings.auto_scale = True
    other_settings.scale = 0.125
    checks.check("auto scale ignores a target from a different scene",
                 plan_mod.current_scale(other_settings) == 0.125)
    checks.check("preview rejects a target from a different scene",
                 plan_mod.resolve_target(hidden_model, row, other_scene) == (second_root, "auto"))
    second_root.empty_display_size = 1.5
    window = bpy.context.window
    window.scene = other_scene
    try:
        with patch.object(plan_mod, "bone_morph_fingerprint", return_value=""):
            fallback_motion = plan_mod.build_plan(other_scene, project).items[0].parts["motion"]
            targets.refresh_targets(other_settings, project)
            assigned_motion = plan_mod.build_plan(other_scene, project).items[0].parts["motion"]
    finally:
        window.scene = scene
    checks.check("refresh replaces a stale cross-scene target", row.target == second_root, row.target)
    checks.check("a fresh plan uses the scale of the newly matched target",
                 fallback_motion.fingerprint == assigned_motion.fingerprint
                 and fallback_motion.settings != assigned_motion.settings)
    other_scene.collection.objects.unlink(second_rig)
    targets.refresh_targets(other_settings, project)
    checks.check("an armature outside the scene cannot be used even when its root is linked",
                 row.target is None, row.target)
finally:
    rig.parent = None
    for obj in (first_root, second_root, second_rig):
        bpy.data.objects.remove(obj, do_unlink=True)
    bpy.data.scenes.remove(other_scene)
    del bpy.types.Object.mmd_type
    del bpy.types.Object.mmd_root
    bpy.utils.unregister_class(TestRootNames)
bpy.data.objects.remove(rig)

# Timing.
timings = timing.begin_timings()
with timing.phase("good"):
    pass
try:
    with timing.phase("bad"):
        raise ValueError("expected test failure")
except ValueError:
    pass
checks.check("both outcomes timed", set(timings.totals) == {"good", "bad"})
timing.finish_timings("ok")
with timing.phase("idle"):
    pass
checks.check("no run, no record", "idle" not in timings.totals)


morph_keys = importlib.import_module("ninesync.sync.morph_keys")

retime = importlib.import_module("ninesync.sync.retime")

# The cached VMD interpolation row equals the plain conversion for any input type.
rng = random.Random(3)
for _ in range(50):
    source = bytes(rng.randrange(128) for _ in range(16))
    plain = pmm.vmd_interpolation_row.__wrapped__(source)
    if pmm.interpolation_to_vmd(source) != plain or pmm.interpolation_to_vmd(bytearray(source)) != plain:
        checks.check("cached interpolation row matches", False, source)
        break
else:
    checks.check("cached interpolation row matches", True)


def bone_key(frame, x=0.0):
    return pmm.BoneKey(frame, (x, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0), bytes(range(16)))


names = ["a", "b", "c"]
tracks = [[bone_key(0), bone_key(5, 1.0)], [bone_key(0)], []]
whole, table = motion.fingerprint_and_digests(names, tracks, motion.pack_bone_key)
checks.check("one-pass fingerprint equals digest_tracks", whole == motion.digest_tracks(names, tracks, motion.pack_bone_key))

# Vectorised morph sampling is bit-identical to the loop, key frames included.
bad = 0
for _ in range(400):
    frames = sorted(rng.sample(range(0, 300), rng.randint(1, 10)))
    keys = [pmm.MorphKey(f, struct.unpack("<f", struct.pack("<f", rng.uniform(-1, 1)))[0]) for f in frames]
    probe = sorted(set(frames) | set(rng.sample(range(-5, 310), 25)))
    for frame, value in zip(probe, morph_keys.sample_morph_many(keys, probe)):
        bad += float(value) != sample_morph(keys, frame)
checks.check("vectorised morph sampling is bit-identical", bad == 0, bad)

# A record hashed with a released add-on version still matches.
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

template = open(os.path.join(REPO, "assets", "kagamine.pmm"), "rb").read()
base = pmm.parse_pmm(template)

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

core.unregister()
checks.finish()
