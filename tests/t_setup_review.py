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
setup.invoke(picker, context, None)
checks.check("a dropped project goes directly to review", picker.execute.called)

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
    fx.unregister()
core.unregister()
checks.finish()
