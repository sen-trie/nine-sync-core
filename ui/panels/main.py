import bpy
from bpy.types import Panel
from bpy.app.translations import pgettext_iface as iface_

from ...common.constants import (
    NINESYNC_CATEGORY,
    NINESYNC_MAIN_LABEL,
    UNIT_SCALE,
)
from ...sync.engine import sync_running
from ...sync.mmd_tools_link import mmd_tools_available
from ...sync.progress import progress_state
from ...sync.projects import title
from ...sync.rigs import studio_camera_rigs
from ...sync.scale import current_scale, scale_warning_active
from ...sync.sync_state import find_scene_rig
from ...sync.targets import item_state, item_status_text
from ..helpers import (
    draw_dependency_notices,
    draw_field,
    draw_fx_notice,
    draw_wrapped,
    status_icon,
)
from ..relink import STALE_SETTINGS_MESSAGE, schedule_relink, settings_outdated


_scale_icon = None


def scale_warning_icon():
    global _scale_icon
    if _scale_icon is None:
        # Blender's status icons inherit the text color. Draw an amber triangle
        # with a dark exclamation mark without altering the user's theme.
        triangle = bytes((6, 20, 250, 20, 128, 240))
        stem = bytes((114, 90, 142, 90, 142, 164, 114, 90, 142, 164, 114, 164))
        dot = bytes((114, 45, 142, 45, 142, 73, 114, 45, 142, 73, 114, 73))
        colors = bytes((255, 179, 36, 255)) * 3 + bytes((35, 28, 16, 255)) * 12
        # Geometry icons use a two-unit canvas. Center the glyph in its first slot.
        coords = bytes(v // 2 + (64 if i % 2 else 0) for i, v in enumerate(triangle + stem + dot))
        _scale_icon = bpy.app.icons.new_triangles((0, 255), coords, colors)
    return _scale_icon


def release_scale_icon():
    global _scale_icon
    if _scale_icon is not None:
        bpy.app.icons.release(_scale_icon)
        _scale_icon = None


class MMDBRIDGE_PT_main(Panel):
    bl_label = NINESYNC_MAIN_LABEL
    bl_idname = "NINESYNC_PT_main"
    bl_order = 0
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = NINESYNC_CATEGORY

    def draw(self, context):
        layout = self.layout
        if settings_outdated(context.scene):
            box = layout.box()
            box.alert = True
            draw_wrapped(box, iface_(STALE_SETTINGS_MESSAGE))
            schedule_relink()
            return
        settings = context.scene.mmd_bridge
        draw_dependency_notices(layout)
        if not mmd_tools_available():
            return
        running = sync_running()
        if running:
            state = progress_state()
            if state["stage"]:
                layout.label(text=state["stage"], translate=False)
                layout.progress(factor=state["fraction"], type="BAR", text=f'{state["fraction"]:.0%}')
                draw_wrapped(layout, state["text"])
                layout.label(text="Esc to cancel", icon="INFO")
                return
        if settings.filepath:
            projects = layout.row(align=True)
            projects.enabled = not running
            projects.operator("ninesync.switch_project", text=title(settings), icon="DOWNARROW_HLT", translate=False)
            projects.operator("ninesync.one_click_setup", text="", icon="ADD")
            projects.operator("ninesync.manage_projects", text="", icon="PREFERENCES")
        else:
            setup = layout.row()
            setup.enabled = not running
            setup.scale_y = 1.5
            setup.operator("ninesync.one_click_setup", icon="IMPORT")
            tools = layout.row(align=True)
            if (find_scene_rig(context.scene, "camera") or find_scene_rig(context.scene, "light")
                    or studio_camera_rigs(context.scene)):
                clean = tools.operator("ninesync.clean", icon="TRASH")
                clean.animation = clean.pose = clean.uv = clean.fx = clean.audio = False
                clean.scene = True
            tools.operator("ninesync.copy_report", icon="COPYDOWN")
            return
        row = layout.row(align=True)
        row.enabled = not running
        row.scale_y = 1.5
        row.operator("ninesync.sync_now", icon="FILE_REFRESH")
        row.operator("ninesync.preview", icon="VIEWZOOM")
        if running:
            state = progress_state()
            layout.progress(factor=state["fraction"], type="BAR", text=state["text"])
        else:
            draw_wrapped(layout, settings.status)
        if scale_warning_active(settings):
            box = layout.box()
            header = box.row()
            header.label(
                text=iface_("Import scale is %g, not %.1f") % (current_scale(settings), UNIT_SCALE),
                icon_value=scale_warning_icon(),
            )
            header.operator(
                "ninesync.dismiss_scale_warning", text="", icon="X", emboss=False
            )
            draw_wrapped(
                box,
                iface_("Camera keyframe interpolation may not match MMD exactly because of the different distance scale."),
            )
            fix = box.operator("ninesync.set_import_scale", text="Use Scale 1.0 for Future Imports", icon="IMPORT")
            fix.scale = UNIT_SCALE
            fix.dismiss = True
        header, box = layout.panel("ninesync_models", default_closed=False)
        header.label(text=iface_("PMX Models (%d)") % len(settings.targets))
        header.operator("ninesync.scan", text="", icon="FILE_REFRESH", emboss=False)
        if box is not None and not len(settings.targets):
            box.label(text="Press the refresh icon to read the PMM")
        crowded = len(settings.targets) > 3
        for item in (settings.targets if box is not None else ()):
            state = item_state(item)
            # One collapsible panel per PMM model, titled with the MMD model's name; the
            # tick and the status stay visible in the header while it is closed.
            header, body = box.panel("ninesync_model_" + item.key, default_closed=crowded)
            header.prop(item, "enabled", text="")
            header.label(text=item.pmm_name, icon=status_icon(state))
            if body is None:
                continue
            draw_field(body, item, "target", "Model", "ARMATURE_DATA")
            note = item_status_text(item)
            if note:
                note_row = body.row()
                note_row.alert = state == "ERROR"
                note_row.label(text=note)
            if item.target is not None:
                draw_field(body, item, "clip", "Motion", "NLA")
                draw_field(body, item, "shape_clip", "Shapekey", "SHAPEKEY_DATA")
                draw_field(body, item, "solve_leg_ik", "MMD Leg IK", "CON_KINEMATIC")
                if settings.use_physics_vmd:
                    draw_field(body, item, "physics_vmd", "Physics", "PHYSICS")
        draw_fx_notice(layout, settings)
