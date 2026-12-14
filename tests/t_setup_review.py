"""PMM import review, with Core alone and optional FX integration."""
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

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
