"""Transient Import Project choices. Only confirmation writes scene settings."""
import os
import textwrap
from time import monotonic
from types import SimpleNamespace

import bpy
from bpy.props import BoolProperty, CollectionProperty, EnumProperty, IntProperty, StringProperty

from .. import hooks
from ..common.constants import PMM_FPS
from ..common.scene_utils import find_armature, model_key
from ..sync.audio import find_audio_file
from ..sync.model_import import model_frames
from ..sync.projects import path_key, profile_for
from ..sync.rigify import is_mmd_focused_rig, is_rigify_armature
from ..sync.setup import find_model_file
from ..sync.targets import match_roots, target_usable
from .panels.options import draw_options
from .properties import ImportOptions


# Blender retains references to the strings returned by dynamic enum callbacks.
FX_MISSING = "Install NineSync FX to import accessories and effects."
FX_LEGACY = "Older FX will use its existing accessory and effect settings."
MISSING_MODEL = "Model file not found. This model will be skipped during import."
LIST_ROWS = 6


def review_anchor_y(mouse_y, height, scale):
    # Blender places the top just above the pointer. Allow for the six-row
    # list, model controls, expanded options and footer near the bottom.
    return min(height - 1, max(mouse_y, round(540 * scale)))


SETUP_TABS = {
    notice: [("models", "Models", ""), ("accessories", "Accessories", ""), ("effects", "MME Effects", notice)]
    for notice in ("", FX_MISSING, FX_LEGACY)
}


def setup_tabs(self, context):
    return SETUP_TABS[self.fx_notice]


def rig_kind(root, scene):
    if getattr(root, "mmd_type", "") != "ROOT" or not target_usable(root, scene):
        return ""
    armature = find_armature(root)
    if is_rigify_armature(armature):
        return "MMD focused" if is_mmd_focused_rig(armature) else "Rigify focused"
    return "" if armature.data.get("rig_id") else "MMD"


def model_source_changed(item, context):
    item.selected = bool(item.rig_name) if item.source == "RIG" else item.available


def row_tip(item):
    if item.source == "RIG":
        if not item.rig_name:
            return "Choose a rig to include this model."
        kind = rig_kind(bpy.context.scene.objects.get(item.rig_name), bpy.context.scene)
        return f"{item.rig_name} ({kind})" if kind else item.rig_name
    if item.status == "Missing file":
        return MISSING_MODEL + "\n" + item.model_path
    return item.detail or item.status


class NineSyncSetupItem(bpy.types.PropertyGroup):
    key: StringProperty()
    selected: BoolProperty(name="Include", default=True)
    available: BoolProperty(default=True)
    status: StringProperty()
    detail: StringProperty()
    tooltip: StringProperty(get=row_tip)
    page: IntProperty(name="Page", min=1, default=1)
    parent_index: IntProperty(default=-1)
    source: EnumProperty(
        name="Model Source",
        items=(
            ("RIG", "Use Existing Rig", "Map motion to a rig in this scene"),
            ("FILE", "Create New", "Import a new model even if a matching rig already exists"),
        ),
        default="FILE", update=model_source_changed,
    )
    model_path: StringProperty()
    rig_name: StringProperty(
        name="Use Existing Rig", update=model_source_changed,
        description="Use an MMD model or an MMD Tools Append rig already in the scene",
    )


def selectable(op, item):
    if item.source == "RIG":
        return bool(item.rig_name)
    return item.available and (item.parent_index < 0 or op.accessories[item.parent_index].selected)


def matches(op, item):
    return op.query.casefold() in item.name.casefold()


def selectable_matches(op):
    return [item for item in getattr(op, op.tab) if matches(op, item) and selectable(op, item)]


def search_changed(op, context):
    if op.query:
        for index, item in enumerate(getattr(op, op.tab)):
            if matches(op, item):
                setattr(op, op.tab + "_index", index)
                break


def tab_changed(op, context):
    op.query = ""


# A momentary property keeps the popup open while changing the visible selection.
def bulk_select(op, context):
    if not op.select_all:
        return
    items = selectable_matches(op)
    select = not all(item.selected for item in items)
    for item in items:
        item.selected = select
    op.select_all = False


class NINESYNC_UL_setup(bpy.types.UIList):
    def draw_filter(self, context, layout):
        # The popup provides its own search field above the list.
        pass

    def filter_items(self, context, data, propname):
        if not data.query:
            return [], []
        return [self.bitflag_filter_item if matches(data, item) else 0 for item in getattr(data, propname)], []

    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row(align=True)
        toggle = row.row(align=True)
        enabled = selectable(data, item)
        toggle.enabled = enabled
        toggle.prop(item, "selected", text="")
        row.label(text=item.name, translate=False)
        status = row.row()
        status.alignment = "RIGHT"
        if data.tab == "models":
            if not enabled:
                if item.source == "RIG":
                    label = "Choose a rig"
                else:
                    extension = os.path.splitext(item.model_path)[1].lower()
                    label = f"Missing {extension}" if extension else "Missing file"
                status.label(text=label, icon="ERROR")
            else:
                status.label(text="", icon="ARMATURE_DATA" if item.source == "RIG" else "MESH_DATA")
        else:
            icon = "CHECKMARK" if item.available else "INFO"
            if item.status in {"Missing .x", "Partial"}:
                icon = "ERROR"
            status.label(text="Accessory off" if not enabled and item.available else item.status,
                         icon=icon)


def fx_provider():
    hook = hooks.registry()["post_sync"].get(hooks.FX_OWNER)
    if hooks.compatible() and hasattr(hook, "preview_project") and hasattr(hook, "apply_selection"):
        return hook
    return None


def add_item(items, key, name, status, available=True, detail=""):
    item = items.add()
    item.key = key
    item.name = name
    item.available = item.selected = available
    item.status = status
    item.detail = detail
    return item


def project_summary(project):
    tracks = [project.camera_keys, project.light_keys]
    tracks.extend(acc.keys for acc in project.accessories)
    tracks.extend(model.visibility for model in project.models)
    end = max((key.frame for track in tracks for key in track), default=0)
    for model in project.models:
        end = max(end, max(model_frames(model), default=0))
    playback = project.play_range
    if playback and playback.use_end:
        end = playback.end
    start = playback.start if playback and playback.use_start else 0
    frames = max(0, end - start)
    minutes, seconds = divmod(round(frames / PMM_FPS), 60)
    return f"{frames:,} frames · {minutes:02d}:{seconds:02d} · {PMM_FPS:g} FPS"


def probe_detail(warnings, accessory):
    messages = [
        f"{accessory} requires scene rendering." if msg.startswith("This effect requires scene rendering") else msg
        for msg in warnings if not msg.startswith("Skipped ")
    ]
    skipped = [msg.removeprefix("Skipped ") for msg in warnings if msg.startswith("Skipped ")]
    if skipped:
        messages.append("Skipped " + ", ".join(skipped))
    return "\n".join(messages)


# Prefer folder boundaries and leave room for full-width filenames.
def path_lines(path):
    while path:
        width = 64 if path[:64].isascii() else 38
        end = len(path)
        if end > width:
            split = max(path.rfind("\\", 0, width), path.rfind("/", 0, width))
            end = split + 1 if split > 0 else width
        yield path[:end]
        path = path[end:]


def copy_options(source, target):
    for name in ImportOptions.__annotations__:
        setattr(target, name, getattr(source, name))


def project_notes(project, audio_path, has_audio):
    if project.scene_error:
        yield "Camera, light, accessories and audio could not be read. " + project.scene_error
    elif project.accessory_error:
        yield "Accessories and audio could not be read. " + project.accessory_error
    elif project.audio_error:
        yield "Audio settings could not be read. " + project.audio_error
    elif audio_path and not has_audio:
        clip = os.path.basename(audio_path.replace("\\", "/"))
        if len(clip) > 40:
            clip = clip[:24] + "…" + clip[-15:]
        yield f"Audio file not found: {clip}"
    yield from dict.fromkeys(project.diagnostics)


def draw_warnings(layout, op, item, duplicate):
    if duplicate:
        layout.label(text="Select a different rig for each model.", icon="ERROR")
    if item is None:
        return
    if op.tab == "models" and not selectable(op, item):
        box = layout.box().column(align=True)
        if item.source == "RIG":
            box.label(text="Choose a rig to include this model.", icon="ERROR")
        else:
            box.label(text=MISSING_MODEL, icon="ERROR")
            for line in path_lines(item.model_path or "No file path stored for this model"):
                box.label(text=line, translate=False)
    elif item.status == "Missing .x" or item.detail == "Missing .x":
        accessory = op.accessories[item.parent_index] if item.parent_index >= 0 else item
        box = layout.box().column(align=True)
        box.label(text="Accessory file not found", icon="ERROR")
        for line in path_lines(accessory.detail):
            box.label(text=line, translate=False)
    elif op.tab == "accessories" and not item.available and not op.fx_notice:
        layout.box().label(text=item.status, icon="ERROR")
    elif op.tab == "effects" and item.detail:
        box = layout.box().column(align=True)
        lines = [line for message in item.detail.splitlines()
                 for line in ([message] if message.startswith("Skipped ") else textwrap.wrap(message, 72))]
        pages = (len(lines) + 4) // 5
        page = min(item.page, pages)
        for i, line in enumerate(lines[(page - 1) * 5:page * 5]):
            icon = "ERROR" if item.available else "INFO"
            box.label(text=line, icon="BLANK1" if i else icon, translate=False)
        if pages > 1:
            box.prop(item, "page", text=f"Page of {pages}")


def populate(op, scene, project, path):
    op.summary = project_summary(project)
    settings = profile_for(scene, path)
    existing = path_key(settings.filepath) == path_key(path)
    copy_options(settings, op)
    lookup = SimpleNamespace(filepath=path, audio_path=settings.audio_path if existing else "")
    op.has_camera = bool(project.camera_keys and not project.scene_error)
    op.has_light = bool(project.light_keys and not project.scene_error)
    audio_path = lookup.audio_path or (project.audio_path if project.audio_enabled else "")
    op.has_audio = bool(audio_path and find_audio_file(project, lookup))
    op.notes = "\n".join(project_notes(project, audio_path, op.has_audio))
    op.sync_camera = op.has_camera and settings.sync_camera
    op.sync_light = op.has_light and settings.sync_light
    op.sync_audio = op.has_audio and (not existing or settings.sync_audio)
    rigs = set()
    for root in scene.objects:
        kind = rig_kind(root, scene)
        if kind:
            rigs.add(root)
            add_item(op.rigs, root.name, root.name, kind)
    links = {t.key: t.target for t in settings.targets if t.target in rigs} if existing else {}
    excluded = {t.key for t in settings.targets if not t.enabled} if existing else set()
    reserved = {links[key] for model in project.models if (key := model_key(model)) in links}
    if not existing:
        reserved.update(t.target for t in scene.mmd_bridge.targets)
    models = []
    for model in project.models:
        key = model_key(model)
        linked = links.get(key)
        if not linked and rigs:
            linked = next((r for r in match_roots(model, scene) if r in rigs and r not in reserved), None)
        if linked:
            reserved.add(linked)
        file = find_model_file(model, path)
        models.append((model, key, linked, file))
    # Match in project order, then sort once so changing a selection never moves a row.
    for model, key, linked, file in sorted(models, key=lambda entry: not (entry[2] or entry[3])):
        item = add_item(op.models, key, model.name or model.name_en or key,
                        "Ready" if file else "Missing file", bool(file))
        item.model_path = file or model.path
        if linked:
            item.rig_name = linked.name
            item.source = "RIG"
        if key in excluded:
            item.selected = False
    provider = fx_provider()
    if not provider:
        op.fx_notice = FX_LEGACY if hooks.fx_installed() else FX_MISSING
        for acc in project.accessories:
            add_item(op.accessories, "", acc.name, "FX settings" if hooks.fx_installed() else "Requires FX", False)
        return
    rows = list(zip(project.accessories, provider.preview_project(scene, project, path), strict=True))
    parents = {}
    for acc, row in sorted(rows, key=lambda pair: bool(pair[1]["issue"])):
        parents[row["key"]] = len(op.accessories)
        detail = ""
        if row["issue"] == "Missing .x":
            stored = (acc.path or acc.name).replace("\\", os.sep)
            detail = os.path.normpath(os.path.join(os.path.dirname(path), stored))
        add_item(op.accessories, row["key"], acc.name, row["issue"] or "Ready", not row["issue"], detail)
    for acc, row in sorted(rows, key=lambda pair: not pair[1]["ready"]):
        if row["effect"]:
            warnings = row["warnings"]
            status = "Unavailable" if not row["ready"] else "Partial" if warnings else "Passes OK"
            effect = add_item(op.effects, row["key"], row["effect"], status, row["ready"],
                              probe_detail(warnings, acc.name or row["effect"]))
            effect.parent_index = parents[row["key"]]
    op.effects_index = 0


def selected(items):
    return {item.key for item in items if item.selected and (item.available or item.rig_name)}


def review_token(stamp, provider):
    return f"{stamp}:{id(provider)}"


class SetupChoices(ImportOptions):
    show_path: BoolProperty(name="Show Project Path", description="Show the full project path", options={"SKIP_SAVE"})
    advanced: BoolProperty(name="Advanced Options", options={"SKIP_SAVE"})
    link_syncer: BoolProperty(
        name="Link to Syncer", default=True, options={"SKIP_SAVE"},
        description="Keep this project and its model assignments for future syncs. Turn off to import once and keep the current Syncer link",
    )
    notes: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    show_warnings: BoolProperty(name="Project Warnings", options={"SKIP_SAVE"})
    warning_page: IntProperty(name="Page", min=1, default=1, options={"SKIP_SAVE"})
    query: StringProperty(name="Search", options={"SKIP_SAVE", "TEXTEDIT_UPDATE"}, update=search_changed)
    select_all: BoolProperty(
        name="Select All", description="Select all available matches. Click again to clear them",
        options={"SKIP_SAVE"}, update=bulk_select,
    )
    has_camera: BoolProperty(options={"HIDDEN", "SKIP_SAVE"})
    has_light: BoolProperty(options={"HIDDEN", "SKIP_SAVE"})
    has_audio: BoolProperty(options={"HIDDEN", "SKIP_SAVE"})
    sync_camera: BoolProperty(name="Camera", options={"SKIP_SAVE"})
    sync_light: BoolProperty(name="Light", options={"SKIP_SAVE"})
    sync_audio: BoolProperty(name="Audio", options={"SKIP_SAVE"})
    summary: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    review_deadline: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    reviewed: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    fx_notice: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    tab: EnumProperty(items=setup_tabs, options={"SKIP_SAVE"}, update=tab_changed)
    models: CollectionProperty(type=NineSyncSetupItem, options={"SKIP_SAVE"})
    rigs: CollectionProperty(type=NineSyncSetupItem, options={"SKIP_SAVE"})
    accessories: CollectionProperty(type=NineSyncSetupItem, options={"SKIP_SAVE"})
    effects: CollectionProperty(type=NineSyncSetupItem, options={"SKIP_SAVE"})
    models_index: IntProperty(options={"SKIP_SAVE"})
    accessories_index: IntProperty(options={"SKIP_SAVE"})
    effects_index: IntProperty(options={"SKIP_SAVE"})

    def review(self, context, project, path, stamp):
        self.filepath = path
        self.reviewed = review_token(stamp, fx_provider())
        populate(self, context.scene, project, path)
        self.review_deadline = str(monotonic() + context.preferences.inputs.mouse_double_click_time / 1000)
        # Leave room for expansion even when the picker closed near the
        # bottom edge. Blender captures the popup origin during invoke.
        window = context.window
        x, y = self._review_cursor
        anchor_y = review_anchor_y(y, window.height, context.preferences.system.ui_scale)
        if anchor_y == y:
            return context.window_manager.invoke_popup(self, width=560)
        window.cursor_warp(x, anchor_y)
        try:
            return context.window_manager.invoke_popup(self, width=560)
        finally:
            window.cursor_warp(x, y)

    def check(self, context):
        # Refresh the active tab, probe details and confirmation choices together.
        return bool(self.reviewed)

    def draw(self, context):
        if not self.reviewed:
            if context.space_data.type == "FILE_BROWSER":
                info = self.layout.column(align=True)
                info.label(text="Supported Projects", icon="INFO")
                info.label(text="• MikuMikuDance (.pmm)")
                info.label(text="• MikuMikuStudio (.pmm)")
                info.label(text="• MMDX12 Studio (.mmdxproj)")
                info.label(text="• nanoem (.nmm, .nma)")
            return
        layout = self.layout
        header = layout.column(align=True)
        heading = header.row()
        heading.emboss = "NONE"
        heading.label(text="Import Project")
        header.separator(type="LINE")
        title = header.row()
        title.alignment = "LEFT"
        title.prop(self, "show_path", text=os.path.basename(self.filepath), icon="FILE", emboss=False, translate=False)
        if self.show_path:
            for line in path_lines(self.filepath):
                header.label(text=line, translate=False)
        header.label(text=self.summary, translate=False)
        header.separator(factor=0.5, type="LINE")
        channels = header.row()
        channels.alignment = "LEFT"
        for name in ("camera", "light", "audio"):
            toggle = channels.row()
            toggle.alignment = "LEFT"
            toggle.enabled = getattr(self, "has_" + name)
            toggle.prop(self, "sync_" + name)
        tabs = layout.row(align=True)
        for name, label, _ in setup_tabs(self, context):
            tab = tabs.row(align=True)
            tab.enabled = name != "effects" or not self.fx_notice
            tab.prop_enum(self, "tab", name, text=f"{label} ({len(getattr(self, name))})")
        items = getattr(self, self.tab)
        active = self.tab + "_index"
        if items:
            tools = layout.row()
            if len(items) > LIST_ROWS:
                tools.prop(self, "query", text="", icon="VIEWZOOM", placeholder="Search")
            controls = tools.row(align=True)
            controls.alignment = "RIGHT"
            controls.enabled = bool(selectable_matches(self))
            controls.prop(self, "select_all", toggle=True)
        layout.template_list("NINESYNC_UL_setup", self.tab, self, self.tab, self, active,
                             item_dyntip_propname="tooltip", rows=LIST_ROWS, maxrows=LIST_ROWS)
        item = items[max(0, min(getattr(self, active), len(items) - 1))] if items else None
        if item and not matches(self, item):
            item = None
        if self.tab == "models" and item and item.available and self.rigs:
            source = layout.split(factor=0.52)
            source.row(align=True).prop(item, "source", expand=True)
            if item.source == "RIG":
                source.prop_search(item, "rig_name", self, "rigs", text="", icon="ARMATURE_DATA")
            else:
                filename = os.path.basename(item.model_path.replace("\\", "/"))
                source.label(text=filename or item.name, icon="FILE_NEW", translate=False)
        assigned = [entry.rig_name for entry in self.models if entry.selected and entry.source == "RIG"]
        duplicate = len(set(assigned)) != len(assigned)
        warnings = self.notes.splitlines()
        disclosure = layout.row()
        advanced = disclosure.row()
        advanced.alignment = "LEFT"
        advanced.prop(self, "advanced", icon="TRIA_DOWN" if self.advanced else "TRIA_RIGHT", emboss=False)
        if warnings:
            summary = disclosure.row()
            summary.alignment = "RIGHT"
            summary.prop(self, "show_warnings", text=f"Project Warnings ({len(warnings)})",
                         icon="TRIA_DOWN" if self.show_warnings else "TRIA_RIGHT", emboss=False)
        if self.advanced:
            box = layout.box()
            box.prop(self, "link_syncer")
            if not self.link_syncer:
                box.label(text="Import once. Selected rigs and scene animation may change.", icon="INFO")
            columns = box.row()
            draw_options(columns.column(align=True), self, context.scene, columns.column(align=True))
        if warnings and self.show_warnings:
            box = layout.box().column(align=True)
            pages = (len(warnings) + 3) // 4
            page = min(self.warning_page, pages)
            for message in warnings[(page - 1) * 4:page * 4]:
                for i, line in enumerate(textwrap.wrap(message, 72)):
                    box.label(text=line, icon="BLANK1" if i else "ERROR", translate=False)
            if pages > 1:
                box.prop(self, "warning_page", text=f"Page of {pages}")
        draw_warnings(layout, self, item, duplicate)
        footer = layout.row()
        if item is None:
            footer.label(text="No matches" if self.query else "No items in this project", icon="INFO")
        actions = footer.row()
        actions.alignment = "RIGHT"
        buttons = actions.split(factor=0.5)
        buttons.ui_units_x = 15
        buttons.operator_context = "EXEC_DEFAULT"
        # A default confirm button anchors Blender's popup to the footer.
        # Neither single-button template should claim that anchor.
        buttons.column().template_popup_confirm(
            "ninesync.close_popup", text="Cancel", cancel_text="", cancel_default=True)
        primary = buttons.column()
        primary.enabled = not duplicate
        confirm = primary.template_popup_confirm(
            self.bl_idname, text="Import Project", cancel_text="", cancel_default=True)
        confirm.filepath = self.filepath
        confirm.reviewed = self.reviewed
        confirm.review_deadline = self.review_deadline
        confirm.link_syncer = self.link_syncer
        confirm.sync_camera = self.sync_camera
        confirm.sync_light = self.sync_light
        confirm.sync_audio = self.sync_audio
        copy_options(self, confirm)
        for name in ("models", "accessories", "effects"):
            choices = getattr(confirm, name)
            for item in getattr(self, name):
                if item.selected and (item.available or item.rig_name):
                    choice = choices.add()
                    choice.key = item.key
                    if item.source == "RIG":
                        choice.rig_name = item.rig_name
                        choice.source = "RIG"


def draw_project_import(self, context):
    self.layout.operator("ninesync.one_click_setup", text="MikuMikuDance Project (.pmm)", icon="SCENE_DATA")


def menu_import_project(self, context):
    # A compatible FX draws both entries together, regardless of enable order.
    if not getattr(fx_provider(), "draws_project_import", False):
        draw_project_import(self, context)
