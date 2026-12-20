"""Project selection changes settings only. Sync Now applies the selected project."""
import os

import blf
import bpy
from bpy.props import BoolProperty, CollectionProperty, EnumProperty, IntProperty, StringProperty
from bpy.types import Operator, Panel, PropertyGroup, UIList

from ..project_readers import PROJECT_EXTENSIONS, PROJECT_GLOB
from ..sync.engine import sync_running
from ..sync.analysis import clear_analysis
from ..sync.projects import activate, path_key, title, unlink, unlink_plan


def profiles(scene):
    entries = [(-1, scene.mmd_bridge), *enumerate(scene.ninesync_projects)]
    return sorted(entries, key=lambda pair: (title(pair[1]).casefold(), path_key(pair[1].filepath)))


# Keep dynamic enum strings alive while Blender displays the search menu.
_items = []


def project_items(self, context):
    global _items
    _items = []
    if context:
        for index, p in profiles(context.scene):
            label = title(p)
            icon = "CHECKMARK" if index == -1 else "FILE"
            _items.append((str(index), label, p.filepath, icon, index + 1))
    return _items


class ProjectOperator:
    @classmethod
    def poll(cls, context):
        return bool(context.scene.mmd_bridge.filepath) and not sync_running()


class NINESYNC_OT_switch_project(ProjectOperator, Operator):
    bl_idname = "ninesync.switch_project"
    bl_label = "Switch Project"
    bl_description = "Choose the active project without syncing or changing animation"
    bl_property = "project"
    bl_options = {"UNDO"}

    project: EnumProperty(name="Project", items=project_items, options={"SKIP_SAVE"})

    def invoke(self, context, event):
        context.window_manager.invoke_search_popup(self)
        return {"FINISHED"}

    def execute(self, context):
        index = int(self.project)
        scene = context.scene
        if 0 <= index < len(scene.ninesync_projects):
            activate(scene, scene.ninesync_projects[index].filepath)
        return {"FINISHED"}


class NINESYNC_OT_manage_projects(ProjectOperator, Operator):
    bl_idname = "ninesync.manage_projects"
    bl_label = "Manage Projects"
    bl_description = "Relink or unlink projects in this scene"

    def execute(self, context):
        return bpy.ops.wm.call_panel(name="NINESYNC_PT_manage_projects", keep_open=False)


def wrapped_lines(text, width, *, filename=False):
    """Wrap a continuous path or label against the available UI width."""
    blf.size(0, bpy.context.preferences.ui_styles[0].widget.points)
    while blf.dimensions(0, text)[0] > width:
        low, high = 1, len(text)
        while low + 1 < high:
            mid = (low + high) // 2
            if blf.dimensions(0, text[:mid])[0] <= width:
                low = mid
            else:
                high = mid
        if filename:
            # Prefer a word boundary and keep the extension with the final word.
            boundary = max(text.rfind(c, 0, low) for c in "-_ ") + 1
            if boundary:
                low = boundary
            elif 0 < text.rfind(".") < low:
                low = text.rfind(".")
        yield text[:low]
        text = text[low:]
    if text:
        yield text


class NINESYNC_PT_manage_projects(Panel):
    bl_idname = "NINESYNC_PT_manage_projects"
    bl_label = "Manage Projects"
    bl_space_type = "VIEW_3D"
    bl_region_type = "WINDOW"
    bl_ui_units_x = 24

    def draw(self, context):
        layout = self.layout
        layout.label(text="Manage Projects", icon="FILE_FOLDER")
        entries = profiles(context.scene)
        width = 20 * self.bl_ui_units_x / min(2, len(entries)) - 24
        grid = layout.grid_flow(row_major=True, columns=2, even_columns=True, even_rows=True)
        for index, p in entries:
            box = grid.box()
            row = box.row(align=True)
            filename = row.column(align=True)
            for part in wrapped_lines(title(p), width - 42, filename=True):
                filename.label(text=part, translate=False)
            row.operator_context = "INVOKE_DEFAULT"
            row.operator("ninesync.relink_project", text="", icon="FILE_REFRESH").index = index
            row.operator("ninesync.unlink_project", text="", icon="UNLINKED").index = index
            missing = not os.path.isfile(bpy.path.abspath(p.filepath))
            path = box.column(align=True)
            path.alert = missing
            path.scale_y = 0.85
            for part in wrapped_lines(p.filepath, width):
                path.label(text=part, translate=False)


class ProjectEntry(ProjectOperator):
    index: IntProperty(default=-1, min=-1, options={"HIDDEN", "SKIP_SAVE"})

    def profile(self, scene):
        if self.index == -1:
            return scene.mmd_bridge
        if self.index < len(scene.ninesync_projects):
            return scene.ninesync_projects[self.index]
        return None


def unlink_counts(deleted, kept):
    if kept:
        return f"Delete {deleted} and keep {kept} " + ("object" if kept == 1 else "objects")
    return f"Delete {deleted} " + ("object" if deleted == 1 else "objects")


def unlink_summary(summary, other_projects):
    kept = sum(bool(reason) for _, reason in summary)
    if kept < len(summary):
        return "", unlink_counts(len(summary) - kept, kept)
    if not kept:
        return "No linked objects.", ""
    if not all(reason.startswith("Shared with ") for _, reason in summary):
        return "All linked objects will be kept.", ""
    shared = "This object is shared" if kept == 1 else f"All {kept} objects are shared"
    if all(other_projects.intersection(reason.removeprefix("Shared with ").split(", "))
           for _, reason in summary):
        shared += " with other projects"
    return shared + " and will be kept.", ""


class NineSyncUnlinkItem(PropertyGroup):
    keep: BoolProperty()
    label: StringProperty()
    icon: StringProperty()


class NineSyncUnlinkPreview(PropertyGroup):
    index: IntProperty()
    filepath: StringProperty()
    items: CollectionProperty(type=NineSyncUnlinkItem)
    counts: StringProperty()
    notice: StringProperty()
    delete_objects: BoolProperty(
        name="Delete linked objects",
        description="Remove exclusive models, accessories, camera and light rigs. Shared objects and source files are kept")
    active_item: IntProperty(default=-1)


UNLINK_ROWS = 5


class NINESYNC_UL_unlink_objects(UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        layout.alert = not item.keep
        layout.label(text=item.label, icon=item.icon, translate=False)


class NINESYNC_PT_unlink_project(Panel):
    bl_idname = "NINESYNC_PT_unlink_project"
    bl_label = "Unlink Project"
    bl_space_type = "VIEW_3D"
    bl_region_type = "WINDOW"
    bl_ui_units_x = 20

    def draw(self, context):
        preview = context.window_manager.ninesync_unlink
        body = self.layout.column(align=True)
        for i, line in enumerate(wrapped_lines("Unlink " + title(preview), 354)):
            body.label(text=line, icon="UNLINKED" if not i else "BLANK1", translate=False)
        body.separator(factor=1.4)
        deleting = preview.delete_objects and not preview.notice
        if preview.notice:
            for i, line in enumerate(wrapped_lines(preview.notice, 354)):
                body.label(text=line, icon="INFO" if not i else "BLANK1", translate=False)
        else:
            body.prop(preview, "delete_objects")
        if deleting or (preview.notice and preview.items):
            body.separator(factor=1.4)
            details = body.box().column(align=True)
            if preview.counts:
                details.label(text=preview.counts)
            if len(preview.items) > UNLINK_ROWS:
                details.template_list("NINESYNC_UL_unlink_objects", "", preview, "items", preview, "active_item",
                                      rows=UNLINK_ROWS, maxrows=UNLINK_ROWS, sort_lock=True,
                                      item_dyntip_propname="label")
            else:
                for item in preview.items:
                    row = details.row()
                    row.alert = not item.keep
                    row.label(text=item.label, icon=item.icon, translate=False)
        self.draw_actions(body, preview, deleting)

    @staticmethod
    def draw_actions(body, preview, deleting):
        body.separator(factor=1.4)
        buttons = body.split(factor=0.5)
        buttons.operator_context = "EXEC_DEFAULT"
        buttons.column().template_popup_confirm(
            "ninesync.close_popup", text="Cancel", cancel_text="", cancel_default=True)
        action = buttons.column()
        action.alert = deleting
        action.active_default = bool(preview.notice)
        confirm = action.template_popup_confirm(
            "ninesync.unlink_project", text="Unlink and Delete" if deleting else "Unlink",
            cancel_text="", cancel_default=True)
        confirm.index = preview.index
        confirm.delete_objects = deleting
        confirm.expected_path = preview.filepath


class NINESYNC_OT_unlink_project(ProjectEntry, Operator):
    bl_idname = "ninesync.unlink_project"
    bl_label = "Unlink Project"
    bl_description = "Remove this project from the Syncer"
    bl_options = {"UNDO"}

    delete_objects: BoolProperty(name="Delete linked objects", options={"SKIP_SAVE"})
    expected_path: StringProperty(options={"HIDDEN", "SKIP_SAVE"})

    def invoke(self, context, event):
        preview = context.window_manager.ninesync_unlink
        preview.delete_objects = False
        preview.active_item = -1
        preview.filepath = self.profile(context.scene).filepath
        preview.index = self.index
        preview.items.clear()
        _, summary = unlink_plan(context.scene, self.index)
        for name, reason in sorted(summary, key=lambda item: bool(item[1])):
            obj = context.scene.objects.get(name)
            item = preview.items.add()
            item.name, item.keep = name, bool(reason)
            item.label = f"Keep {name} ({reason[0].lower() + reason[1:]})" if reason else f"Delete {name}"
            item.icon = "ARMATURE_DATA"
            if obj and getattr(obj, "mmd_type", "") in {"CAMERA", "LIGHT"}:
                item.icon = "CAMERA_DATA" if obj.mmd_type == "CAMERA" else "LIGHT_DATA"
            if obj and obj.get("mmd_bridge_accessory") is not None:
                item.icon = "SHADERFX" if obj.get("mme_fx") else "MESH_DATA"
        others = {title(p) for i, p in profiles(context.scene) if i != self.index}
        preview.notice, preview.counts = unlink_summary(summary, others)
        # A panel anchors at its first control as the details expand.
        return bpy.ops.wm.call_panel(name="NINESYNC_PT_unlink_project", keep_open=True)

    def execute(self, context):
        profile = self.profile(context.scene)
        if profile is None or (self.expected_path and profile.filepath != self.expected_path):
            return {"CANCELLED"}
        unlink(context.scene, self.index, delete_objects=self.delete_objects)
        return {"FINISHED"}


class NINESYNC_OT_relink_project(ProjectEntry, Operator):
    bl_idname = "ninesync.relink_project"
    bl_label = "Relink Project"
    bl_description = "Locate a moved source file and keep this project's assignments"
    bl_options = {"UNDO"}

    filepath: StringProperty(subtype="FILE_PATH", options={"SKIP_SAVE"})
    filter_glob: StringProperty(default=PROJECT_GLOB, options={"HIDDEN"})

    def invoke(self, context, event):
        self.filepath = bpy.path.abspath(self.profile(context.scene).filepath)
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        scene = context.scene
        path = bpy.path.abspath(self.filepath)
        if not path.lower().endswith(PROJECT_EXTENSIONS) or not os.path.isfile(path):
            self.report({"ERROR"}, "Choose an existing project file")
            return {"CANCELLED"}
        if any(i != self.index and path_key(p.filepath) == path_key(path) for i, p in profiles(scene)):
            self.report({"ERROR"}, "That file is already linked to another project")
            return {"CANCELLED"}
        p = self.profile(scene)
        if p is None:
            return {"CANCELLED"}
        p.filepath = self.filepath
        if self.index == -1:
            clear_analysis()
            fx = getattr(scene, "ninesync_fx", None)
            if fx is not None and hasattr(fx, "filepath"):
                fx.filepath = self.filepath
        return {"FINISHED"}
