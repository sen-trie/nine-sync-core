import bpy
from bpy.props import (
    BoolProperty,
    CollectionProperty,
    EnumProperty,
    FloatVectorProperty,
    FloatProperty,
    IntProperty,
    PointerProperty,
    StringProperty,
)
from bpy.types import PropertyGroup

from ..common.constants import ACTION_PREFIX
from ..common.logger import log
from ..sync.analysis import current_analysis
from ..sync.rigify import remap_default


_inspect_items = []


# The Inspector's model picker: one entry per model of the last PMM read, numbered by
# PMM slot so the choice survives a re-read. Blender only keeps pointers to the
# strings, so the list is held here until the next call.
def inspect_model_items(self, context):
    global _inspect_items
    result = current_analysis(self.id_data)
    _inspect_items = [
        (s.key, "#%d %s" % (s.index, s.name), s.name_en or s.name, "ARMATURE_DATA", s.index)
        for s in (result.summaries if result is not None else ())
    ]
    return _inspect_items


# Poll for the target picker: only mmd_tools model roots.
def is_mmd_root(self, obj):
    return getattr(obj, "mmd_type", "") == "ROOT" and self.id_data.objects.get(obj.name) == obj


# Poll for the export camera picker: only mmd_tools camera rig roots, the one form
# mmd_tools' VMD exporter can read.
def is_mmd_camera(self, obj):
    return (obj.type == "EMPTY" and getattr(obj, "mmd_type", "") == "CAMERA"
            and self.id_data.objects.get(obj.name) == obj)


# Hides scene and light actions from the per-model clip pickers.
def clip_poll(self, action):
    return not (
        action.name.startswith(ACTION_PREFIX + "Scene")
        or action.name.startswith(ACTION_PREFIX + "Light")
    )


# A new target makes the old clips and state meaningless, so they are cleared.
def on_target_changed(self, context):
    name = self.target.name if self.target else None
    log.info("target for PMM model '%s' (%s) set to %s", self.pmm_name, self.key, name)
    if self.clip is not None:
        self.clip = None
    if self.shape_clip is not None:
        self.shape_clip = None
    if self.rigify_clip is not None:
        self.rigify_clip = None
    self.state = "NEW"
    self.status_text = ""
    self.sync_record = ""


RIGIFY_MODES = (
    ("NOTHING", "Nothing", "Leave the motion on the MMD bones, as an MMD focused rig takes it there"),
    ("RIGIFY", "Rigify focused", "Carry the PMM motion over onto the Rigify controls"),
)


# Stored as a plain int on the row once the user picks one; until then the value comes
# from the rig, so an MMD focused target reads Nothing without being touched.
def rigify_mode_get(self):
    stored = self.get("rigify_mode_v")
    return stored if stored is not None else int(remap_default(self))


def rigify_mode_set(self, value):
    self["rigify_mode_v"] = value


# One mapping slot of the Rigify Remap editor: the MMD bone (Blender name), fixed, and the
# Rigify control chosen for it, empty for none. base is the control the built-in table
# gives that bone, empty for a slot the user added, so a differing control is an edit.
class MMDBridgeRemapSlot(PropertyGroup):
    bone: StringProperty()
    control: StringProperty()
    base: StringProperty()


# A Rigify control a slot can choose, for the search field. Held on the window manager.
class MMDBridgeControlName(PropertyGroup):
    name: StringProperty()


# Puts the control chosen for a PMM bone that had none into the target's mapping, as a
# slot of its own; clearing it switches the slot off.
def free_control_changed(self, context):
    targets = context.scene.mmd_bridge.targets
    index = context.window_manager.ninesync_rigify_target
    if not 0 <= index < len(targets):
        return
    slots = targets[index].rigify_slots
    slot = next((s for s in slots if s.bone == self.mmd and not s.base), None)
    if slot is None:
        if not self.control:
            return
        slot = slots.add()
        slot.bone = self.mmd
    slot.control = self.control


# One PMM bone no control follows, as the Rigify Remap editor lists it while its Only
# Missing switch is on, and the control being chosen for it. Held on the window manager.
class MMDBridgeFreeBone(PropertyGroup):
    mmd: StringProperty()
    control: StringProperty(update=free_control_changed)


class MMDBridgeTarget(PropertyGroup):
    key: StringProperty()
    pmm_name: StringProperty()
    enabled: BoolProperty(name="Enabled", default=True)
    target: PointerProperty(
        name="Target", type=bpy.types.Object, poll=is_mmd_root, update=on_target_changed
    )
    clip: PointerProperty(
        name="Motion Clip",
        description="Action that receives this model's armature (bone) animation on every sync. Leave empty to create a new clip on its own NLA track",
        type=bpy.types.Action,
        poll=clip_poll,
    )
    shape_clip: PointerProperty(
        name="Shapekey Clip",
        description="Action that receives this model's shape key (morph) animation on every sync, for the main body mesh. Leave empty to create a new clip on its own NLA track. Other shape key holders such as the morph placeholder keep automatic clips",
        type=bpy.types.Action,
        poll=clip_poll,
    )
    # The old checkbox, kept only so a .blend that turned it off still reads as off.
    rigify_remap: BoolProperty(options={"HIDDEN"}, default=True)
    rigify_mode: EnumProperty(
        name="Remap",
        description="For a Rigify rig converted with MMD Tools Append. Until chosen, it follows the kind of rig: Nothing for an MMD focused one, whose imported keys already land on the controls",
        items=RIGIFY_MODES,
        get=rigify_mode_get,
        set=rigify_mode_set,
    )
    rigify_clip: PointerProperty(
        name="Rigify Clip",
        description="Action that receives the Rigify controls' keys from the remap on every sync. Leave empty to create a new clip on its own NLA track",
        type=bpy.types.Action,
        poll=clip_poll,
    )
    rigify_slots: CollectionProperty(type=MMDBridgeRemapSlot)
    solve_leg_ik: BoolProperty(
        name="MMD Leg IK",
        description="Solve the leg IK the way MMD does and key the thigh and knee as FK, so the knees land where MMD puts them. Blender's IK solver can pick a different knee position on fast leg lifts. This replaces the thigh and knee keys inside the PMM span with one key per frame, so it is off by default",
        default=False,
    )
    state: StringProperty(default="NEW")
    status_text: StringProperty()
    # JSON state of the last successful sync per part. It lives on the row so it is
    # saved, undone and copied with the .blend and cannot leak into another file.
    sync_record: StringProperty(options={"HIDDEN"})
    physics_vmd: StringProperty(
        name="Baked Physics VMD",
        description="Experimental: VMD baked from MMD with MMDBridge. Applied as a clip above the PMM clip",
        subtype="FILE_PATH",
    )


# One row of the Create MMD Project checklist: an mmd_tools model and the PMX it
# was loaded from.
class MMDBridgeExportItem(PropertyGroup):
    enabled: BoolProperty(name="Include", default=True)
    target: PointerProperty(name="Model", type=bpy.types.Object, poll=is_mmd_root)
    pmx_path: StringProperty(
        name="PMX File",
        description="Original PMX the model was loaded from. MMD loads the model from this path when it opens the project",
        subtype="FILE_PATH",
    )


# One colour of a prop's palette; name is the material's. A .x from this add-on has no
# textures, so this is all a material looks like in MMD.
class MMDBridgePropColor(PropertyGroup):
    name: StringProperty()
    color: FloatVectorProperty(
        name="Color",
        subtype="COLOR",
        size=3,
        min=0.0,
        max=1.0,
        default=(0.8, 0.8, 0.8),
    )


# One row of the Create MMD Project prop list: a mesh object that is written as an
# .x accessory.
class MMDBridgeExportProp(PropertyGroup):
    enabled: BoolProperty(name="Include", default=True)
    target: PointerProperty(
        name="Mesh",
        type=bpy.types.Object,
        poll=lambda self, obj: obj.type == "MESH" and self.id_data.objects.get(obj.name) == obj,
    )
    colors: CollectionProperty(type=MMDBridgePropColor)
    show_colors: BoolProperty(name="Colors", default=False)


# Shared by the saved scene and the temporary import review.
class ImportOptions:
    auto_scale: BoolProperty(
        name="Auto Scale From Model",
        description="Use the scale the first enabled model was imported with in mmd_tools",
        default=True,
    )
    scale: FloatProperty(
        name="Scale",
        description="Motion scale passed to the mmd_tools VMD importer when Auto Scale is off",
        default=0.08,
        min=0.001,
    )
    use_physics_vmd: BoolProperty(
        name="MMDBridge Physics (Experimental)",
        description="Layer a VMD baked with MMDBridge above the PMM clip to reproduce MMD's own rigid body results",
        default=False,
    )
    retime_fps: BoolProperty(
        name="Retime to Scene FPS",
        description="PMM keyframes are 30 fps. Scale every key frame by scene fps / 30 so motion keeps its real speed in a scene with a different frame rate",
        default=True,
    )
    uv_morphs: BoolProperty(
        name="UV Morphs",
        description="Apply UV morphs, including the ones inside group morphs, by offsetting the base texture in the material nodes. Needed for effects such as the > < eyes",
        default=True,
    )
    sync_visibility: BoolProperty(
        name="Sync Model Visibility",
        description="Hide and show each model's meshes where the PMM hides and shows the model, in the viewport and in renders. The keys play from their own NLA track, so your own visibility keys stay on top",
        default=False,
    )
    nanoem_match_pmm_visibility: BoolProperty(
        name="PMM Bone Visibility for nanoem",
        description="For PMM projects converted to nanoem NMM or NMA, apply stock MMD's hidden-bone playback rules using the source PMX",
        default=False,
    )
    follow_camera: BoolProperty(
        name="Sync Constraints",
        description="Make the camera follow the model and bone stored in each PMM camera keyframe, and the model that bone is bound to through MMD's outside parent (a controller riding on another model)",
        default=True,
    )
    sync_model_constraints: BoolProperty(
        name="Sync Model Constraints",
        description="Bind the bones MMD binds to another model's bone (outside parent), such as a weapon riding on the body or a controller on a model",
        default=True,
    )
    follow_rotation: BoolProperty(
        name="Follow Bone Rotation",
        description="Also inherit the bone rotation, not only its position",
        default=True,
    )


class ExportOptions:
    export_link_syncer: BoolProperty(
        name="Link to Syncer",
        description="Set the new PMM as the Syncer's PMM and map its models to these objects. Off leaves the .blend exactly as it is",
        default=False,
    )
    export_mmd_labels: BoolProperty(
        name="Clean MMD Labels",
        description="Write a copy of each PMX to a models folder beside the PMM with English names, so MMD shows no Null_xx or garbled rows, and with keyed hidden bones unhidden so they play. The original PMX is not touched",
        default=True,
    )
    export_animation: BoolProperty(
        name="Export Animation",
        description="Write the animation Blender already has into the project. Off creates the models and camera at their initial pose",
        default=True,
    )
    export_bones: BoolProperty(name="Bones", default=True)
    export_morphs: BoolProperty(name="Morphs", default=True)
    export_visibility: BoolProperty(
        name="Visibility",
        description="Hide the model in MMD where all of its meshes are hidden in Blender (Disable in Viewports or in Renders), keyed or not",
        default=True,
    )
    export_initial_keys: BoolProperty(
        name="Initial Keys",
        description="Write the current pose of everything that has no keyframes (camera, bones, morphs) as its frame 0 key, so a camera moved or a model posed without keying still reaches MMD. The scene is not changed",
        default=True,
    )
    export_markers: BoolProperty(
        name="Markers",
        description="Write the timeline markers as keyframes on a hidden 'Markers' accessory, at MMD's 30 fps frames. MMD has no markers of its own; Sync does not read them back",
        default=True,
    )


class MMDBridgeSettings(ImportOptions, ExportOptions, PropertyGroup):
    # Preserve aliases stored by earlier versions without using them as filenames.
    project_name: StringProperty(options={"HIDDEN"})
    project_fx: StringProperty(options={"HIDDEN"})
    filepath: StringProperty(name="PMM File", subtype="FILE_PATH")
    status: StringProperty(default="Idle")
    scale_warning_dismissed_for: FloatProperty(default=-1.0)
    pmm_accessory_count: IntProperty(default=0, options={"HIDDEN"})
    sync_audio: BoolProperty(
        name="Sync Audio",
        description="Add the audio file stored in the PMM to the video sequencer, starting at frame 0, as MMD plays it",
        default=False,
    )
    audio_path: StringProperty(
        name="Audio File",
        description="Audio file to use instead of the one stored in the PMM. Leave empty to use the PMM path, then the PMM folder",
        subtype="FILE_PATH",
    )
    audio_note: StringProperty()
    sync_camera: BoolProperty(name="Sync Camera", default=True)
    sync_light: BoolProperty(name="Sync Light", default=True)
    # Camera and light counterpart of MMDBridgeTarget.sync_record.
    scene_record: StringProperty(options={"HIDDEN"})
    inspect_model: EnumProperty(
        name="Model",
        description="PMM model shown in the PMM Motion Inspector",
        items=inspect_model_items,
    )
    targets: CollectionProperty(type=MMDBridgeTarget)
    export_items: CollectionProperty(type=MMDBridgeExportItem)
    export_props: CollectionProperty(type=MMDBridgeExportProp)
    export_path: StringProperty(
        name="PMM File",
        description="Where Create PMM saves the project",
        subtype="FILE_PATH",
    )
    export_camera_object: PointerProperty(
        name="MMD Camera",
        description="MMD camera rig whose motion is written into the project. Leave empty to keep MMD's default camera",
        type=bpy.types.Object,
        poll=is_mmd_camera,
    )
