"""PMM export options and import review, with Core alone and optional FX integration."""
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import bpy

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import Checks, fx_folder, load, stage


class Items(list):
    def add(self):
        row = SimpleNamespace()
        self.append(row)
        return row


def review():
    op = SimpleNamespace(models=Items(), accessories=Items(), effects=Items(), fx_notice="")
    ui.populate(op, scene, project, path)
    return op


checks = Checks()
folder = fx_folder()
stage("ninesync", *(["ninesync_fx"] if folder else []))
core = load("ninesync")
core.register()
scene = bpy.context.scene
settings = scene.mmd_bridge
options = core.ui.properties.ExportOptions.__annotations__
properties = bpy.ops.ninesync.create_pmm.get_rna_type().properties
checks.check("Create PMM exposes all export options", all(name in properties for name in options))
layout = Mock()
op = SimpleNamespace(layout=layout, export_animation=False)
core.ui.operators.NINESYNC_OT_create_pmm.draw(op, bpy.context)
animation = layout.column.return_value
drawn = {call.args[1] for group in (layout, animation) for call in group.prop.call_args_list}
checks.check("file browser shows all export options", drawn == set(options))
checks.check("animation off disables only animation channels", animation.enabled is False and
             {call.args[1] for call in layout.prop.call_args_list} ==
             {"export_animation", "export_mmd_labels", "export_link_syncer"})
settings.export_bones = False
with tempfile.TemporaryDirectory() as tmp, patch.object(core.ui.operators, "mmd_tools_available", return_value=True):
    output = Path(tmp) / "camera.pmm"
    scene.timeline_markers.new("Cut", frame=10)
    result = bpy.ops.ninesync.create_pmm(filepath=str(output), export_animation=False)
    exported = core.pmm.parse_pmm(output.read_bytes())
    checks.check("animation off skips markers", result == {"FINISHED"} and not exported.accessories)
    checks.check("unspecified options retain scene values", not settings.export_bones)
    result = bpy.ops.ninesync.create_pmm(filepath=str(output), export_animation=True, export_markers=True)
    exported = core.pmm.parse_pmm(output.read_bytes())
    checks.check("animation on writes markers", result == {"FINISHED"} and len(exported.accessories) == 1)
    scene.timeline_markers.clear()

ui = core.ui.setup_review
checks.check("review follows the pointer when expansion fits", ui.review_anchor_y(650, 1080, 1) == 650)
checks.check("low pointer leaves expansion room without pinning to the top",
             500 < ui.review_anchor_y(215, 815, 1) < 600)
checks.check("review position respects UI scale and short windows",
             ui.review_anchor_y(215, 1200, 1.5) == 810 and ui.review_anchor_y(215, 480, 1) == 479)
path = str(Path(core.__file__).parent / "assets" / "kagamine.pmm")
project = core.project_readers.read_project_file(path)
accessory = core.pmm.PmmAccessory()
accessory.name = "triangle.x"
accessory.keys = [core.pmm.AccessoryKey(0, 1, -1, 0, (0, 0, 0), (0, 0, 0), 1, 0)]
project.accessories = [accessory]
op = review()
checks.check("Core alone disables effects", bool(op.fx_notice) and not op.effects and not op.accessories[0].available)
checks.check("review leaves targets untouched", not scene.mmd_bridge.targets)
with patch.object(core.sync.setup, "import_pmx") as importer:
    core.sync.setup.setup_models(scene.mmd_bridge, project, path, 1.0, set())
    checks.check("excluded models stay disabled", not importer.called and not any(t.enabled for t in scene.mmd_bridge.targets))

# Exercise the same driver as popup confirmation, without requiring MMD Tools.
engine = core.sync.engine
progress = core.sync.progress


def prepare(scene, project, path, run):
    yield from core.sync.setup.setup_model_steps(scene.mmd_bridge, project, path, 1.0, set(), run=run)


settings.filepath = path
driver = engine.SyncDriver(scene, path=path, prepare=prepare)
stages = []
fractions = []
with patch.object(engine, "import_scene_elements", return_value=0):
    while driver.step():
        state = progress.progress_state()
        stages.append(state["stage"])
        fractions.append(state["fraction"])
checks.check("all five import stages in order", driver.ok and list(dict.fromkeys(stages)) ==
             [progress.stage_label(i) for i in range(1, 6)], settings.status)
checks.check("one continuous import bar", fractions == sorted(fractions) and not progress.progress_state()["active"])

driver = engine.SyncDriver(scene, path=path, prepare=prepare)
with patch.object(core.sync.setup, "refresh_targets") as refresh:
    while driver.step():
        if driver.run.stage == 2:
            driver.cancel()
    checks.check("cancel before model setup", driver.outcome == "cancelled" and not refresh.called)
checks.check("cancel releases import bar", not engine.sync_running() and not progress.progress_state()["stage"])

setup_props = bpy.ops.ninesync.one_click_setup.get_rna_type().properties
checks.check("all import entry points share the full filter and blank filename",
             setup_props["filter_glob"].default == "*.pmm;*.mmdxproj;*.nmm;*.nma"
             and not setup_props["filepath"].default and "browse_pmm" not in setup_props)
menu = Mock()
ui.draw_project_import(menu, bpy.context)
menu.layout.operator.assert_called_once_with("ninesync.one_click_setup", text="MikuMikuDance Project (.pmm)", icon="SCENE_DATA")
picker = SimpleNamespace(filepath="", execute=Mock(), layout=Mock(), reviewed="")
context = SimpleNamespace(scene=scene, window_manager=Mock(), space_data=SimpleNamespace(type="FILE_BROWSER"))
setup = core.ui.operators.NINESYNC_OT_one_click_setup
setup.invoke(picker, context, None)
checks.check("a linked scene opens the picker with no filename", context.window_manager.fileselect_add.called
             and not os.path.basename(picker.filepath) and not picker.execute.called)
setup.cancel(picker, context)
checks.check("closing the picker needs no sync timer", not context.window_manager.event_timer_remove.called)
setup.draw(picker, context)
labels = [call.kwargs["text"] for call in picker.layout.column.return_value.label.call_args_list]
checks.check("picker lists all four applications",
             all(any(app in label for label in labels) for app in ("MikuMikuDance", "MikuMikuStudio", "MMDX12", "nanoem")))
picker.filepath = path
setup.invoke(picker, context, SimpleNamespace(mouse_x=240, mouse_y=180))
checks.check("a dropped project goes directly to review", picker.execute.called and picker._review_cursor == (240, 180))
checks.check("linking remains the import default", setup_props["link_syncer"].default)
settings.filepath = "previous.pmm"
settings.status = "previous status"
settings.scene_record = "previous scene"
settings.targets.clear()
previous = settings.targets.add()
previous.key = "previous model"
previous.sync_record = "previous animation"
token = ui.review_token(os.stat(path).st_mtime_ns, ui.fx_provider())
with patch.object(core.ui.operators, "mmd_tools_available", return_value=True), \
     patch.object(engine, "import_scene_elements", return_value=0) as imported:
    result = bpy.ops.ninesync.one_click_setup(filepath=path, reviewed=token, link_syncer=False)
    checks.check("one-time import executes the scene pass", result == {"FINISHED"} and imported.called)
checks.check("one-time import preserves the previous link and records",
             settings.filepath == "previous.pmm" and settings.scene_record == "previous scene"
             and settings.status == "previous status"
             and [(r.key, r.sync_record) for r in settings.targets] == [("previous model", "previous animation")])
checks.check("one-time import releases temporary settings", not scene.is_property_set("ninesync_import"))
settings.property_unset("filepath")
settings.targets.clear()
driver = engine.SyncDriver(scene, path=path, one_time=True)
driver.step()
driver.cancel()
while driver.step():
    pass
checks.check("cancelled one-time import leaves an empty Syncer",
             driver.outcome == "cancelled" and not settings.filepath and not settings.targets
             and not scene.is_property_set("ninesync_import"))

# The first link can be a pre-profile .blend. Keep the public scene pointer
# stable while moving all project-specific data between the saved profiles.
projects = core.sync.projects
counts = core.ui.projects.unlink_counts
summary_text = core.ui.projects.unlink_summary
shared_rows = [(str(i), "Shared with other.pmm") for i in range(10)]
checks.check("all shared links show a notice without a disclosure label",
             summary_text(shared_rows, {"other.pmm"}) ==
             ("All 10 objects are shared with other projects and will be kept.", ""))
checks.check("one shared object uses the singular",
             summary_text(shared_rows[:1], {"other.pmm"})[0] == "This object is shared with other projects and will be kept.")
checks.check("mixed, empty and cross-scene links are distinguished",
             summary_text(shared_rows[:1] + [("Local", "")], {"other.pmm"}) == ("", "Delete 1 and keep 1 object")
             and summary_text([], set()) == ("No linked objects.", "")
             and "other projects" not in summary_text([("Rig", "Shared with Scene B")], set())[0])
checks.check("unlink counts omit empty keep totals and agree with the final count",
             [counts(2, 0), counts(1, 0), counts(1, 1), counts(2, 3)] ==
             ["Delete 2 objects", "Delete 1 object", "Delete 1 and keep 1 object", "Delete 2 and keep 3 objects"])

def preview_list(delete, notice):
    preview = SimpleNamespace(filepath="test.pmm", items=shared_rows, counts="", notice=notice, delete_objects=delete)
    panel = Mock()
    context = SimpleNamespace(window_manager=SimpleNamespace(ninesync_unlink=preview))
    core.ui.projects.NINESYNC_PT_unlink_project.draw(panel, context)
    return panel.layout.column.return_value.box.return_value.column.return_value.template_list


checks.check("deletion details stay hidden until requested", not preview_list(False, "").called)
for delete, notice in ((True, ""), (False, "All objects are shared.")):
    listing = preview_list(delete, notice)
    checks.check("long unlink list opens immediately with five visible rows " + str(delete),
                 listing.called and listing.call_args.kwargs["rows"] == listing.call_args.kwargs["maxrows"] == 5)

for extension in (".pmm", ".mmdxproj", ".nmm", ".nma"):
    profile = SimpleNamespace(filepath="source" + extension, project_name="Marisa")
    checks.check("filename ignores alias " + extension, projects.title(profile) == profile.filepath)
    profile.project_name = "Marisa" + extension
    checks.check("alias with extension ignored " + extension, projects.title(profile) == profile.filepath)
    profile.project_name = ""
    checks.check("original filename " + extension, projects.title(profile) == profile.filepath)
settings.filepath = path
settings.project_name = "Original"
settings.sync_light = False
settings.audio_path = "//music.wav"
settings.scene_record = "original scene"
row = settings.targets.add()
row.key = "0:shared"
row.target = bpy.data.objects.new("Original rig", None)
scene.collection.objects.link(row.target)
row.clip = bpy.data.actions.new("Original action")
row.rigify_mode = "RIGIFY"
row.rigify_slots.add().control = "hand"
row.sync_record = "original model"
row.enabled = False
other_path = os.path.join(os.path.dirname(path), "other.pmm")
projects.activate(scene, other_path)
checks.check("new project starts with independent settings and targets",
             settings.sync_light and not settings.targets and not settings.audio_path and not settings.scene_record)
settings.project_name = "Other"
settings.targets.add().key = "0:shared"
scene.ninesync_projects[0].targets[0].target.name = "Renamed rig"
with patch.object(engine, "sync_steps") as steps:
    bpy.ops.ninesync.switch_project(project="0")
    checks.check("switching never runs sync", not steps.called)
row = settings.targets[0]
checks.check("switch restores settings, actions, rig references and nested remap slots",
             settings.filepath == path and settings.project_name == "Original" and not settings.sync_light
             and settings.scene_record == "original scene" and settings.audio_path == "//music.wav"
             and row.target.name == "Renamed rig" and row.clip.name == "Original action"
             and row.rigify_mode == "RIGIFY" and row.rigify_slots[0].control == "hand"
             and row.sync_record == "original model" and not row.enabled)
projects.activate(scene, other_path)
checks.check("reopening an existing path reuses its profile",
             len(scene.ninesync_projects) == 1 and settings.project_name == "Other"
             and settings.targets[0].target is None)
bpy.ops.ninesync.unlink_project(index=-1)
checks.check("unlink restores the remaining project", settings.filepath == path and not scene.ninesync_projects)
bpy.ops.ninesync.unlink_project(index=-1)
checks.check("unlinking the last project keeps the scene contents",
             not settings.filepath and not settings.targets and "Renamed rig" in scene.objects)

settings.filepath = path
settings.project_name = "zeta"
shared = scene.objects["Renamed rig"]
settings.targets.add().target = shared
unique = bpy.data.objects.new("Only here", None)
scene.collection.objects.link(unique)
settings.targets.add().target = unique
other_scene = bpy.data.scenes.new("Shared object check")
cross_scene = bpy.data.objects.new("In two scenes", None)
for owner in (scene, other_scene):
    owner.collection.objects.link(cross_scene)
settings.targets.add().target = cross_scene
projects.activate(scene, other_path)
settings.project_name = "Alpha"
settings.targets.add().target = shared
items = core.ui.projects.project_items(None, bpy.context)
checks.check("display order keeps the original project indices",
             [(i[0], i[1]) for i in items] == [("0", "kagamine.pmm"), ("-1", "other.pmm")])
planned, summary = projects.unlink_plan(scene, 0)
checks.check("unlink preview names sharing projects and scenes",
             planned == {unique} and dict(summary) == {
                 "Only here": "", "Renamed rig": "Shared with other.pmm",
                 "In two scenes": "Shared with Shared object check"})
short_path = "D:/a.pmm"
long_path = "D:/directory/" * 8 + "example.pmm"
wrap = core.ui.projects.wrapped_lines
checks.check("only wrap paths that overflow", list(wrap(short_path, 166)) == [short_path]
             and len(list(wrap(long_path, 166))) > 1 and "".join(wrap(long_path, 166)) == long_path)
bpy.ops.ninesync.unlink_project(index=0, delete_objects=True)
checks.check("deletion skips targets shared with projects or scenes",
             "Only here" not in scene.objects and settings.targets[0].target == shared
             and "In two scenes" in scene.objects and "In two scenes" in other_scene.objects)
bpy.ops.ninesync.unlink_project(index=-1)
checks.check("delete is opt-in on every unlink", "Renamed rig" in scene.objects)

if folder:
    fx = load("ninesync_fx")
    fx.register()
    provider = ui.fx_provider()
    if provider:
        accessory.path = str(Path(folder) / "tests" / "fixtures" / "mme" / "triangle" / accessory.name)
        op = review()
        checks.check("probe accepts triangle", len(op.effects) == 1 and op.effects[0].available)
        checks.check("preview leaves FX settings untouched", not scene.ninesync_fx.accessories)
        op.effects[0].selected = False
        provider.apply_selection(scene, project, ui.selected(op.accessories), ui.selected(op.effects))
        row = scene.ninesync_fx.accessories[0]
        checks.check("mesh without effect survives first sync", row.enabled and row.effect_checked and not row.use_effect)
        op.accessories[0].selected = False
        provider.apply_selection(scene, project, ui.selected(op.accessories), {row.key})
        checks.check("accessory exclusion takes precedence", not row.enabled)
        settings.filepath = path
        standalone = scene.ninesync_fx.accessories.add()
        standalone.key, standalone.standalone = "standalone", True
        projects.activate(scene, other_path)
        checks.check("standalone accessories stay in the scene",
                     [a.key for a in scene.ninesync_fx.accessories] == ["standalone"])
        projects.activate(scene, path)
        row = next(a for a in scene.ninesync_fx.accessories if not a.standalone)
        checks.check("project restores accessory and effect choices", not row.enabled and not row.use_effect)
        with tempfile.TemporaryDirectory() as tmp:
            shader = Path(tmp) / "partial.fx"
            source = Path(accessory.path).with_suffix(".fx").read_text()
            shader.write_text(source.replace("pass Surface", "pass Unsupported {} pass Surface"))
            row.effect_path = str(shader)
            effect = review().effects[0]
            checks.check("partial probe names the skipped pass", effect.available and "Unsupported" in effect.detail,
                         effect.detail)
            shader.unlink()
            effect = review().effects[0]
            checks.check("missing effect stays off", not effect.available and not effect.selected)
        collection = bpy.data.collections.new("FX unlink test")
        scene.collection.children.link(collection)
        scene.ninesync_fx.accessory_collection = collection
        shared_key = row.key
        scene.ninesync_fx.accessories.add().key = "exclusive"
        for key in ("standalone", "exclusive", shared_key):
            obj = bpy.data.objects.new(key, None)
            obj["mmd_bridge_accessory"] = key
            collection.objects.link(obj)
        projects.activate(scene, other_path)
        scene.ninesync_fx.accessories.add().key = shared_key
        planned, summary = projects.unlink_plan(scene, 0)
        checks.check("FX preview distinguishes shared and exclusive accessories",
                     {obj.name for obj in planned} == {"exclusive"}
                     and dict(summary)[shared_key] == "Shared with other.pmm")
        bpy.ops.ninesync.unlink_project(index=0, delete_objects=True)
        checks.check("delete keeps standalone and shared FX accessories",
                     set(collection.objects.keys()) == {"standalone", shared_key})
    fx.unregister()
core.unregister()
checks.finish()
