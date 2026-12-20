import bpy
import os
import time
from bpy.props import BoolProperty, FloatProperty, IntProperty, StringProperty
from bpy.types import Operator
from bpy.app.translations import pgettext_iface as iface_, pgettext_rpt as rpt_

from .. import hooks
from ..common.constants import REPORT_TEXT_NAME, UNIT_SCALE
from ..common.logger import log
from ..common.scene_utils import redraw_all
from ..pmm import PmmError
from ..project_readers import PROJECT_EXTENSIONS, PROJECT_GLOB, read_project_file
from ..sync.accessory_export import refresh_prop_colors
from ..sync.audio import describe_audio, find_audio_file
from ..sync.clean import run_clean
from ..sync.analysis import analyze, clear_analysis
from ..sync.engine import SyncDriver, sync_running
from ..sync.mmd_tools_link import mmd_tools_available, mmd_tools_notice, mmd_tools_status
from ..sync.project_export import create_pmm, refresh_export_items
from ..sync.progress import preview_model
from ..sync.projects import activate, path_key, profile_for
from ..sync.rigs import ensure_camera_rig
from ..sync.report import build_report
from ..sync.root_motion import convert_root_motion
from ..sync.scale import current_scale
from ..sync.setup import setup_model_steps
from ..sync.targets import refresh_targets
from .setup_review import SetupChoices, copy_options, fx_provider, review_token, rig_kind, selected
from .helpers import draw_wrapped
from .panels.preview import draw_preview
from .preferences import addon_preferences, apply_import_scale
from .properties import ExportOptions
from .relink import refuse_if_outdated


class DriverOperator:
    # FINISHED whenever the scene may have changed, so the undo step is pushed for a
    # failed or cancelled sync that imported part of the models too.
    def conclude(self, context, driver):
        status = driver.status
        run = driver.run
        changed = run.setup_changed or run.imported or run.synced or run.failed
        if driver.outcome == "cancelled":
            self.report({"WARNING"}, rpt_(status))
        elif driver.ok and run.hook_failed:
            self.report({"WARNING"}, rpt_(status))
        else:
            self.report({"INFO"} if driver.ok else {"ERROR"}, rpt_(status))
        return {"FINISHED"} if driver.ok or changed else {"CANCELLED"}

    def drive(self, context, driver, interactive):
        if not interactive:
            try:
                while driver.step():
                    pass
            finally:
                driver.close()
            return self.conclude(context, driver)

        self._driver = driver
        manager = context.window_manager
        self._timer = manager.event_timer_add(0.01, window=context.window)
        manager.modal_handler_add(self)
        return {"RUNNING_MODAL"}

    def modal(self, context, event):
        if event.type == "ESC" and event.value == "PRESS":
            self._driver.cancel()
        elif event.type == "TIMER":
            if not self._driver.step():
                self.release(context)
                return self.conclude(context, self._driver)
        return {"RUNNING_MODAL"}

    def cancel(self, context):
        # Blender also cancels the file picker before the sync driver exists.
        if not hasattr(self, "_driver"):
            return
        self.release(context)
        self._driver.close()

    def release(self, context):
        context.window_manager.event_timer_remove(self._timer)


# UNDO makes each sync one undo step. REGISTER is left out on purpose: the redo panel
# would re-run a whole blocking sync on every option tweak.
class MMDBRIDGE_OT_sync_now(DriverOperator, Operator):
    bl_idname = "ninesync.sync_now"
    bl_label = "Sync Now"
    bl_description = "Sync the selected models from the PMM. Unchanged models are skipped. Esc cancels between models; Ctrl+Z undoes the whole sync"
    bl_options = {"UNDO"}

    force: BoolProperty(
        name="Force Resync",
        description="Import every selected model even when nothing changed",
        default=False,
        options={"SKIP_SAVE"},
    )
    force_key: StringProperty(options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def description(cls, context, properties):
        if properties.force or properties.force_key:
            return "Import again even though nothing changed. Inside the PMM frame span this replaces any edits made in Blender; keys outside it are kept"
        return cls.bl_description

    def ready(self, context):
        if refuse_if_outdated(self, context):
            return False
        if sync_running():
            self.report({"WARNING"}, "A sync is already running")
            return False
        path = bpy.path.abspath(context.scene.mmd_bridge.filepath)
        log.info("Sync Now pressed")
        if not mmd_tools_available():
            self.report({"ERROR"}, mmd_tools_notice())
            log.error("mmd_tools unusable: %s", mmd_tools_status()[1])
            return False
        if not os.path.isfile(path):
            self.report({"ERROR"}, "PMM file not found")
            log.error("PMM file not found: %s", path)
            return False
        return True

    def force_keys(self):
        return (self.force_key,) if self.force_key else ()

    def execute(self, context):
        if not self.ready(context):
            return {"CANCELLED"}
        return self.drive(context, SyncDriver(context.scene, self.force, self.force_keys()), False)

    def invoke(self, context, event):
        if not self.ready(context):
            return {"CANCELLED"}
        return self.drive(context, SyncDriver(context.scene, self.force, self.force_keys()), True)


# The model import scale. With Sync Camera on it is always 1.0, the
# one scale at which the camera's keyframe interpolation matches MMD. Otherwise the Set
# Import Scale preference when it is on, else the Options scale (0.08 by default, the
# same as mmd_tools' importer).
def setup_scale(settings):
    if settings.sync_camera:
        return UNIT_SCALE
    prefs = addon_preferences()
    if prefs is not None and prefs.use_import_scale:
        return prefs.import_scale
    return settings.scale


class NINESYNC_OT_one_click_setup(SetupChoices, DriverOperator, Operator):
    bl_idname = "ninesync.one_click_setup"
    bl_label = "Import Project"
    bl_description = "Review an MMD, MikuMikuStudio, MMDX12 Studio or nanoem project and import selected models with mmd_tools. Imports at scale 1.0 while Sync Camera is on. Accessories and effects require NineSync FX"
    bl_options = {"UNDO"}

    filepath: StringProperty(subtype="FILE_PATH", options={"SKIP_SAVE"})
    filter_glob: StringProperty(default=PROJECT_GLOB, options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def poll(cls, context):
        return mmd_tools_available() and not sync_running()

    def invoke(self, context, event):
        if refuse_if_outdated(self, context):
            return {"CANCELLED"}
        # Only a drop or an explicit path bypasses the shared project picker.
        self._interactive = True
        if self.filepath and os.path.isfile(bpy.path.abspath(self.filepath)):
            self._review_cursor = (event.mouse_x, event.mouse_y)
            return self.execute(context)
        # Blender otherwise pre-fills the import field with the .blend filename.
        folder = os.path.dirname(bpy.data.filepath) or os.path.expanduser("~")
        self.filepath = os.path.join(folder, "")
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        if refuse_if_outdated(self, context):
            return {"CANCELLED"}
        interactive = getattr(self, "_interactive", False)
        path = self.filepath
        if not path and not interactive:
            path = context.scene.mmd_bridge.filepath
        path = bpy.path.abspath(path)
        if not path.lower().endswith(PROJECT_EXTENSIONS):
            self.report({"ERROR"}, "Choose a project file ending in " + ", ".join(PROJECT_EXTENSIONS))
            return {"CANCELLED"}
        if not os.path.isfile(path):
            self.report({"ERROR"}, "Project file not found")
            return {"CANCELLED"}
        # Near a window edge Blender can shift the footer under the pointer.
        # Reopen review if a file-picker double-click reached Import.
        if self.reviewed and self.review_deadline and time.monotonic() < float(self.review_deadline):
            self.reviewed = ""
            for items in (self.models, self.accessories, self.effects):
                items.clear()
            interactive = True
        if interactive and not self.reviewed:
            # File selection and early confirmation arrive via execute without
            # an event. Get the current pointer in the destination window.
            if not hasattr(self, "_review_cursor"):
                bpy.ops.ninesync.one_click_setup("INVOKE_DEFAULT", filepath=path)
                return {"CANCELLED"}
            try:
                stamp = os.stat(path).st_mtime_ns
                project = read_project_file(path)
            except (OSError, PmmError) as error:
                self.report({"ERROR"}, str(error))
                log.error("project import failed: %s", error)
                return {"CANCELLED"}
            return self.review(context, project, path, stamp)

        # The popup confirms with EXEC_DEFAULT on a new operator. Scripts
        # without a review and background jobs still finish in one call.
        driver = SyncDriver(context.scene, path=path, prepare=self.prepare, one_time=not self.link_syncer)
        return self.drive(context, driver, bool(self.reviewed) and not bpy.app.background)

    def prepare(self, scene, project, path, run):
        settings = run.settings_for(scene)
        if run.one_time:
            source = profile_for(scene, path)
            copy_options(source, settings)
            if path_key(source.filepath) == path_key(path):
                settings.audio_path = source.audio_path
            settings.sync_camera = source.sync_camera
            settings.sync_light = source.sync_light
            settings.sync_audio = source.sync_audio
        choices = None
        assignments = {}
        if self.reviewed:
            provider = fx_provider()
            if self.reviewed != review_token(os.stat(path).st_mtime_ns, provider):
                raise PmmError(rpt_("Project or FX changed. Open Import Project again."))
            choices = selected(self.models)
            for item in self.models:
                if item.key not in choices:
                    continue
                root = scene.objects.get(item.rig_name) if item.source == "RIG" else None
                if item.source == "RIG" and not rig_kind(root, scene):
                    raise PmmError(rpt_("The selected rig is no longer available. Open Import Project again."))
                if root is not None and root in assignments.values():
                    raise PmmError(rpt_("Select a different rig for each model."))
                assignments[item.key] = root
        run.setup_changed = True
        if not run.one_time:
            activate(scene, path)
        if self.reviewed:
            if provider:
                provider.apply_selection(scene, project, selected(self.accessories), selected(self.effects))
            settings.sync_camera = self.sync_camera
            settings.sync_light = self.sync_light
            settings.sync_audio = self.sync_audio
            copy_options(self, settings)
        log.info("Importing project %s", path)
        if os.path.normcase(bpy.path.abspath(settings.filepath)) != os.path.normcase(path):
            settings.filepath = path
        scale = setup_scale(settings)
        settings.scale = scale
        imported, missing, failed = yield from setup_model_steps(
            settings, project, path, scale, choices, assignments, run=run,
            preview=preview_model if self.reviewed and not bpy.app.background else None,
        )
        others = sorted(
            t.target.name
            for t in settings.targets
            if t.enabled and t.target is not None
            and t.pmm_name not in imported
            and abs(t.target.empty_display_size * 0.2 - scale) > 1e-6
        )
        if others:
            self.report({"WARNING"}, rpt_("Already in the scene at another scale than %g, so their motion will not line up: %s") % (scale, ", ".join(others)))
        settings.pmm_accessory_count = len(project.accessories)
        if not self.reviewed and find_audio_file(project, settings):
            settings.sync_audio = True
        settings.audio_note = describe_audio(project, settings)
        clear_analysis()
        self.report(
            {"INFO"},
            rpt_("Imported %d model(s) at scale %g, %d already in the scene")
            % (len(imported), scale, sum(t.enabled and t.target is not None for t in settings.targets) - len(imported)),
        )
        if missing:
            self.report({"WARNING"}, rpt_("PMX not found for: %s") % ", ".join(missing))
        if failed:
            self.report({"WARNING"}, rpt_("mmd_tools could not import: %s") % ", ".join(failed))


class NINESYNC_FH_project(bpy.types.FileHandler):
    bl_idname = "NINESYNC_FH_project"
    bl_label = "MikuMikuDance Project (.pmm)"
    bl_import_operator = NINESYNC_OT_one_click_setup.bl_idname
    bl_file_extensions = ";".join(PROJECT_EXTENSIONS)

    @classmethod
    def poll_drop(cls, context):
        return context.area is not None and context.area.type == "VIEW_3D" and NINESYNC_OT_one_click_setup.poll(context)


class NINESYNC_OT_preview(Operator):
    bl_idname = "ninesync.preview"
    bl_label = "Preview"
    bl_description = "Read the PMM and show which PMX models changed since the last sync. Changes nothing in the scene"

    confirmed: BoolProperty(options={"HIDDEN", "SKIP_SAVE"})

    # Preview itself never syncs: only the dialog's own button sets confirmed. A plain
    # execute just reads the PMM, which is how the Inspector refreshes.
    def execute(self, context):
        if refuse_if_outdated(self, context):
            return {"CANCELLED"}
        if self.confirmed:
            bpy.ops.ninesync.sync_now("INVOKE_DEFAULT")
            return {"FINISHED"}
        result = analyze(context.scene)
        if result.error:
            self.report({"WARNING"}, rpt_(result.error))
        redraw_all()
        return {"FINISHED"}

    def invoke(self, context, event):
        if refuse_if_outdated(self, context):
            return {"CANCELLED"}
        analyze(context.scene)
        self.confirmed = True
        return context.window_manager.invoke_props_dialog(
            self, width=640, title="Sync Preview", confirm_text="Sync Now"
        )

    def draw(self, context):
        draw_preview(self.layout, context.scene)


class MMDBRIDGE_OT_scan(Operator):
    bl_idname = "ninesync.scan"
    bl_label = "Read Models"

    def execute(self, context):
        if refuse_if_outdated(self, context):
            return {"CANCELLED"}
        settings = context.scene.mmd_bridge
        try:
            project = read_project_file(bpy.path.abspath(settings.filepath))
        except (OSError, PmmError) as error:
            self.report({"ERROR"}, str(error))
            log.error("scan failed: %s", error)
            return {"CANCELLED"}
        refresh_targets(settings, project)
        settings.pmm_accessory_count = len(project.accessories)
        settings.audio_note = describe_audio(project, settings)
        self.report(
            {"INFO"},
            rpt_("Models found: %d, accessories found: %d")
            % (len(project.models), len(project.accessories)),
        )
        return {"FINISHED"}


class MMDBRIDGE_OT_clean(Operator):
    bl_idname = "ninesync.clean"
    bl_label = "Clean"
    bl_description = "Remove data created by this add-on. Your own actions, clips and shape keys are never touched"
    bl_options = {"REGISTER", "UNDO"}

    animation: BoolProperty(
        name="Model animation clips",
        description="Remove bridge-created motion, shapekey and physics clips and their NLA tracks",
        default=True,
    )
    pose: BoolProperty(
        name="Reset bones and shape keys the clips animated",
        description="Return only the bones and shape keys that the removed clips animated to their rest values",
        default=True,
    )
    uv: BoolProperty(
        name="UV morph data",
        description="Remove the MMDUV_ shape keys, offset attributes, shader nodes and drivers",
        default=True,
    )
    scene: BoolProperty(
        name="Camera and light rigs",
        description="Delete the MMD camera and sun rigs and their animation",
        default=False,
    )
    fx: BoolProperty(
        name="Accessories & effects (NineSync: FX)",
        description="Delete imported accessory objects, their effects and their animation",
        default=False,
    )
    audio: BoolProperty(
        name="Audio strip",
        description="Remove the sound strip added by the bridge",
        default=False,
    )

    @classmethod
    def poll(cls, context):
        return mmd_tools_available()

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=380)

    def draw(self, context):
        layout = self.layout
        draw_wrapped(
            layout,
            iface_("Only data created by this add-on is removed. Actions, clips and shape keys you made or picked yourself are kept."),
            52,
        )
        layout.prop(self, "animation")
        row = layout.row()
        row.enabled = self.animation
        row.prop(self, "pose")
        layout.prop(self, "uv")
        layout.prop(self, "scene")
        if hooks.fx_installed():
            layout.prop(self, "fx")
        layout.prop(self, "audio")

    def execute(self, context):
        if refuse_if_outdated(self, context):
            return {"CANCELLED"}
        settings = context.scene.mmd_bridge
        options = {
            "animation": self.animation,
            "pose": self.pose,
            "uv": self.uv,
            "scene": self.scene,
            "fx": self.fx and hooks.fx_installed(),
            "audio": self.audio,
        }
        counts = run_clean(context.scene, settings, options)
        settings.status = rpt_("Cleaned at %s") % time.strftime("%H:%M:%S")
        clear_analysis()
        self.report(
            {"INFO"},
            rpt_("Removed clips: %d, UV keys: %d, rigs: %d, accessories: %d, audio strips: %d. Channels reset: %d")
            % (
                counts["clips"],
                counts["uv_keys"],
                counts["rigs"],
                counts["accessories"],
                counts["audio"],
                counts["reset"],
            ),
        )
        redraw_all()
        return {"FINISHED"}


class MMDBRIDGE_OT_copy_report(Operator):
    bl_idname = "ninesync.copy_report"
    bl_label = "Support Report"
    bl_description = "Copy a support report with versions, settings, model status and the recent log to the clipboard. User folders are redacted, but check it before posting"

    def execute(self, context):
        text = build_report(context)
        context.window_manager.clipboard = text
        block = bpy.data.texts.get(REPORT_TEXT_NAME) or bpy.data.texts.new(
            REPORT_TEXT_NAME
        )
        block.clear()
        block.write(text)
        self.report(
            {"INFO"},
            rpt_("Support report copied (%d lines) and saved to the %s text")
            % (len(text.splitlines()), REPORT_TEXT_NAME),
        )
        return {"FINISHED"}


class NINESYNC_OT_set_import_scale(Operator):
    bl_idname = "ninesync.set_import_scale"
    bl_label = "Set Import Scale"
    bl_description = "Import new MMD models and motions at this scale from now on (presets mmd_tools' importers, remembers it in the add-on preferences and shares it with NineSync: FX when installed). Models already in the scene keep their scale; re-import them to clear the camera warning"

    scale: FloatProperty(default=1.0, options={"HIDDEN", "SKIP_SAVE"})
    dismiss: BoolProperty(default=False, options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        if self.dismiss and context.scene is not None:
            settings = context.scene.mmd_bridge
            settings.scale_warning_dismissed_for = current_scale(settings)
            redraw_all()
        prefs = addon_preferences()
        if prefs is not None:
            prefs.use_import_scale = True
            prefs.import_scale = self.scale
            context.preferences.is_dirty = True
        applied = apply_import_scale(self.scale)
        log.info("import scale preset to %g for %s", self.scale, applied)
        self.report({"INFO"}, rpt_("New imports will use scale %g (%s)") % (self.scale, ", ".join(applied) or rpt_("saved for next start")))
        return {"FINISHED"}


class MMDBRIDGE_OT_dismiss_scale_warning(Operator):
    bl_idname = "ninesync.dismiss_scale_warning"
    bl_label = "Dismiss"
    bl_options = {"INTERNAL"}

    def execute(self, context):
        settings = context.scene.mmd_bridge
        settings.scale_warning_dismissed_for = current_scale(settings)
        redraw_all()
        return {"FINISHED"}


class NINESYNC_OT_spawn_camera(Operator):
    bl_idname = "ninesync.spawn_camera"
    bl_label = "Spawn MMD Camera"
    bl_description = "Create the MMD camera rig that the Syncer uses, or select the existing one, and pick it as Create PMM's MMD Camera if none is picked"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return mmd_tools_available()

    def execute(self, context):
        if refuse_if_outdated(self, context):
            return {"CANCELLED"}
        settings = context.scene.mmd_bridge
        try:
            root, camera = ensure_camera_rig(context.scene, settings, rebuild=False)
        except Exception as error:
            self.report({"ERROR"}, rpt_("Could not create the MMD camera: %s") % error)
            log.error("spawn camera failed: %s", error)
            return {"CANCELLED"}
        context.scene.camera = camera
        if settings.export_camera_object is None:
            settings.export_camera_object = root
        for obj in context.selected_objects:
            obj.select_set(False)
        if root.name in context.view_layer.objects:
            root.select_set(True)
            context.view_layer.objects.active = root
        self.report({"INFO"}, rpt_("MMD camera rig: %s") % root.name)
        redraw_all()
        return {"FINISHED"}


class NINESYNC_OT_refresh_export(Operator):
    bl_idname = "ninesync.refresh_export"
    bl_label = "Find MMD Armatures"
    bl_description = "List the mmd_tools models in this file and find the PMX each was loaded from"

    def execute(self, context):
        if refuse_if_outdated(self, context):
            return {"CANCELLED"}
        refresh_export_items(context.scene.mmd_bridge)
        redraw_all()
        return {"FINISHED"}


# True for a mesh that belongs to an mmd_tools model; those travel with the PMX.
def inside_mmd_model(obj):
    while obj is not None:
        if getattr(obj, "mmd_type", "") == "ROOT":
            return True
        obj = obj.parent
    return False


class NINESYNC_OT_add_export_props(Operator):
    bl_idname = "ninesync.add_export_props"
    bl_label = "Add Selected Meshes"
    bl_description = "List the selected mesh objects to be written as .x accessories (blocking props). Meshes that belong to an mmd_tools model are skipped"

    def execute(self, context):
        if refuse_if_outdated(self, context):
            return {"CANCELLED"}
        settings = context.scene.mmd_bridge
        listed = {i.target for i in settings.export_props}
        added = 0
        for obj in context.selected_objects:
            if obj.type != "MESH" or obj in listed or inside_mmd_model(obj):
                continue
            item = settings.export_props.add()
            item.target = obj
            refresh_prop_colors(item)
            added += 1
        if not added:
            self.report({"WARNING"}, "No new mesh objects are selected")
        redraw_all()
        return {"FINISHED"}


class NINESYNC_OT_remove_export_prop(Operator):
    bl_idname = "ninesync.remove_export_prop"
    bl_label = "Remove Prop"
    bl_description = "Take this mesh off the prop list (the object itself is not touched)"

    index: IntProperty()

    def execute(self, context):
        settings = context.scene.mmd_bridge
        if 0 <= self.index < len(settings.export_props):
            settings.export_props.remove(self.index)
        redraw_all()
        return {"FINISHED"}


class NINESYNC_OT_refresh_prop_colors(Operator):
    bl_idname = "ninesync.refresh_prop_colors"
    bl_label = "Read Materials"
    bl_description = "List this mesh's materials. New ones start from their texture's average colour; colours already picked are kept"

    index: IntProperty()

    def execute(self, context):
        settings = context.scene.mmd_bridge
        if 0 <= self.index < len(settings.export_props):
            refresh_prop_colors(settings.export_props[self.index])
        redraw_all()
        return {"FINISHED"}


class NINESYNC_OT_convert_root_motion(Operator):
    bl_idname = "ninesync.convert_root_motion"
    bl_label = "Bake Root Motion"
    bl_description = "Move this model's root empty motion onto its parent bone and reset the root. Changes the .blend. Keys already on the bone are kept, and new keys are made only on existing keyframes"
    bl_options = {"REGISTER", "UNDO"}

    index: IntProperty(options={"HIDDEN"})

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        settings = context.scene.mmd_bridge
        if not 0 <= self.index < len(settings.export_items):
            return {"CANCELLED"}
        root = settings.export_items[self.index].target
        if root is None:
            return {"CANCELLED"}
        try:
            keys, stretched = convert_root_motion(context.scene, root)
        except RuntimeError as error:
            self.report({"ERROR"}, str(error))
            log.error("convert root motion failed: %s", error)
            return {"CANCELLED"}
        self.report({"INFO"}, rpt_("'%s': root motion moved onto the parent bone, %d key(s)") % (root.name, keys))
        if stretched:
            self.report({"WARNING"}, rpt_("'%s' is scaled; the scale stays in Blender but MMD bones cannot hold it") % root.name)
        redraw_all()
        return {"FINISHED"}


class NINESYNC_OT_create_pmm(ExportOptions, Operator):
    bl_idname = "ninesync.create_pmm"
    bl_label = "Create PMM"
    bl_description = "Write an MMD project with the checked models, the chosen camera and optionally the existing animation. Reads the scene only; Link to Syncer also sets it as the Syncer's PMM so MMD changes can be synced back"

    filepath: StringProperty(subtype="FILE_PATH")
    filter_glob: StringProperty(default="*.pmm", options={"HIDDEN"})

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = False
        layout.use_property_decorate = False
        layout.prop(self, "export_animation")
        animation = layout.column(align=True)
        animation.enabled = self.export_animation
        for name in ("export_bones", "export_morphs", "export_visibility", "export_markers", "export_initial_keys"):
            animation.prop(self, name)
        layout.separator()
        layout.prop(self, "export_mmd_labels")
        layout.prop(self, "export_link_syncer")

    @classmethod
    def poll(cls, context):
        return mmd_tools_available()

    def invoke(self, context, event):
        if refuse_if_outdated(self, context):
            return {"CANCELLED"}
        settings = context.scene.mmd_bridge
        for name in ExportOptions.__annotations__:
            if not self.properties.is_property_set(name, ghost=False):
                setattr(self, name, getattr(settings, name))
        self.filepath = bpy.path.abspath(settings.export_path) or (
            os.path.splitext(bpy.data.filepath)[0] + ".pmm"
            if bpy.data.filepath
            else "project.pmm"
        )
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        if refuse_if_outdated(self, context):
            return {"CANCELLED"}
        settings = context.scene.mmd_bridge
        path = bpy.path.abspath(self.filepath)
        if not path.lower().endswith(".pmm"):
            path += ".pmm"
        # File browser edits stay local until confirmation. Direct calls can
        # override individual options and inherit the rest from the scene.
        for name in ExportOptions.__annotations__:
            if self.properties.is_property_set(name, ghost=False):
                setattr(settings, name, getattr(self, name))
        try:
            models, camera_keys, props, warnings = create_pmm(context.scene, settings, path)
        except (OSError, PmmError) as error:
            self.report({"ERROR"}, str(error))
            log.error("create PMM failed: %s", error)
            return {"CANCELLED"}
        settings.export_path = path
        settings.status = rpt_("Created %s at %s") % (os.path.basename(path), time.strftime("%H:%M:%S"))
        self.report(
            {"INFO"},
            rpt_("Created %s with %d model(s), %d camera key(s), %d prop(s)")
            % (os.path.basename(path), models, camera_keys, props),
        )
        for warning in warnings:
            self.report({"WARNING"}, warning)
        redraw_all()
        return {"FINISHED"}
