from bpy.types import Panel

from bpy.app.translations import pgettext_iface as iface_

from ...common.constants import NINESYNC_CATEGORY
from ...common.scene_utils import fps_differs, scene_fps
from ..helpers import ProjectPanel
from ..preferences import addon_preferences


class MMDBRIDGE_PT_options(ProjectPanel, Panel):
    bl_label = "Options"
    bl_idname = "NINESYNC_PT_options"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = NINESYNC_CATEGORY
    bl_parent_id = "NINESYNC_PT_main"
    bl_order = 1
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        settings = context.scene.mmd_bridge
        draw_options(self.layout, settings, context.scene)


def draw_options(layout, settings, scene, models=None):
    reviewing = models is not None
    retime = layout.row()
    retime.enabled = fps_differs(scene)
    if not reviewing and fps_differs(scene):
        text = iface_("Retime to Scene FPS (Scene is %g fps)") % round(scene_fps(scene), 3)
    else:
        text = iface_("Retime to Scene FPS")
    retime.prop(settings, "retime_fps", text=text)
    layout.prop(settings, "auto_scale")
    prefs = addon_preferences() if reviewing else None
    if not reviewing or not settings.sync_camera:
        if prefs and prefs.use_import_scale:
            layout.label(text=iface_("Import scale %g (Preferences)") % prefs.import_scale)
        else:
            row = layout.row()
            row.enabled = reviewing or not settings.auto_scale
            row.prop(settings, "scale")
    if reviewing:
        camera = layout.column(align=True)
        camera.enabled = settings.sync_camera
        camera.prop(settings, "follow_camera", text="Camera Constraints")
        rotation = camera.row()
        rotation.enabled = settings.follow_camera
        rotation.prop(settings, "follow_rotation")
    else:
        models = layout
    models.prop(settings, "uv_morphs")
    models.prop(settings, "sync_visibility")
    if settings.filepath.lower().endswith((".nmm", ".nma")):
        models.prop(settings, "nanoem_match_pmm_visibility")
    models.prop(settings, "sync_model_constraints")
    models.prop(settings, "use_physics_vmd")
