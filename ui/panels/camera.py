from bpy.types import Panel

from ...common.constants import NINESYNC_CATEGORY
from ...sync.sync_state import find_scene_rig
from ..helpers import ProjectPanel
from .readout import draw_readout


def draw_sync_target(layout, scene, kind):
    rig = find_scene_rig(scene, kind)
    if rig:
        row = layout.row()
        row.enabled = getattr(scene.mmd_bridge, "sync_" + kind)
        row.separator(factor=2.0)
        icon = "OUTLINER_OB_CAMERA" if kind == "camera" else "OUTLINER_OB_LIGHT"
        row.label(text=rig[1].name, icon=icon, translate=False)


class MMDBRIDGE_PT_camera(ProjectPanel, Panel):
    bl_label = "Camera & Light"
    bl_idname = "NINESYNC_PT_camera"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = NINESYNC_CATEGORY
    bl_parent_id = "NINESYNC_PT_main"
    bl_order = 2

    def draw(self, context):
        layout = self.layout
        settings = context.scene.mmd_bridge
        layout.prop(settings, "sync_camera")
        # One top-level row per sub-option: a column nested in a row packs its rows
        # tighter than the panel's own.
        children = ["follow_camera"] + (["follow_rotation"] if settings.follow_camera else [])
        for name in children:
            row = layout.row()
            row.enabled = settings.sync_camera
            row.separator(factor=2.0)
            row.prop(settings, name)
        draw_sync_target(layout, context.scene, "camera")
        layout.prop(settings, "sync_light")
        draw_sync_target(layout, context.scene, "light")
        header, body = layout.panel("ninesync_mmd_values", default_closed=True)
        header.label(text="MMD Values (current frame)")
        if body is not None:
            draw_readout(body, context)
