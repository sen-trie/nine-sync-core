from contextlib import contextmanager

import bpy

from .constants import PMM_FPS
from .logger import log


def model_key(model):
    return getattr(model, "source_id", "") or "%d:%s" % (model.index, model.name)


def redraw_all():
    wm = bpy.context.window_manager
    if wm is None:
        return
    for window in wm.windows:
        for area in window.screen.areas:
            area.tag_redraw()


def find_armature(root):
    for child in root.children_recursive:
        if child.type == "ARMATURE":
            return child
    return None


def can_edit_armature(armature):
    view = bpy.context.view_layer
    return (bpy.context.mode == "OBJECT" and view.objects.get(armature.name) == armature
            and armature.visible_get() and not armature.library
            and not armature.override_library and not armature.data.library and armature.data.users == 1)


@contextmanager
def edit_armature_bones(armature):
    view = bpy.context.view_layer
    active = view.objects.active
    selected = list(bpy.context.selected_objects)
    try:
        for obj in selected:
            obj.select_set(False)
        armature.select_set(True)
        view.objects.active = armature
        if bpy.ops.object.mode_set(mode="EDIT") != {"FINISHED"}:
            raise RuntimeError("Could not edit the armature")
        yield armature.data.edit_bones
    finally:
        if armature.mode == "EDIT":
            bpy.ops.object.mode_set(mode="OBJECT")
        armature.select_set(False)
        for obj in selected:
            obj.select_set(True)
        view.objects.active = active


# Marks a collection the bridge made, so it is still found once Blender has renamed it
# (MMD_Camera.001 in a second scene).
COLLECTION_TAG = "ninesync_collection"


# The bridge's collection of that name inside this scene only, or None. Collections are
# looked up per scene: one found in another scene would share that scene's rig.
def find_scene_collection(scene, name):
    found = None
    for collection in scene.collection.children_recursive:
        if collection.get(COLLECTION_TAG) == name:
            return collection
        if found is None and collection.name == name:
            found = collection
    return found


# The scene's own bridge collection, created and linked to this scene when it has none.
# A collection of the same name in another scene is never linked in.
def ensure_collection(scene, name):
    collection = find_scene_collection(scene, name)
    if collection is None:
        collection = bpy.data.collections.new(name)
        collection[COLLECTION_TAG] = name
        scene.collection.children.link(collection)
        log.info("created collection '%s' in scene '%s'", collection.name, scene.name)
    return collection


def move_to_collection(obj, collection):
    for owner in list(obj.users_collection):
        if owner != collection:
            owner.objects.unlink(obj)
    if obj.name not in collection.objects:
        collection.objects.link(obj)


def find_rig_root(collection, mmd_type):
    for obj in collection.all_objects:
        if obj.type == "EMPTY" and getattr(obj, "mmd_type", "") == mmd_type:
            return obj
    return None


def child_of_type(root, object_type):
    for child in root.children:
        if child.type == object_type:
            return child
    return None


# Maps an original (Japanese) PMM bone name to the pose bone name. mmd_tools stores
# the original in mmd_bone.name_j and may rename the bone itself.
def pose_bone_name(armature, mmd_name):
    for pose_bone in armature.pose.bones:
        mmd_bone = getattr(pose_bone, "mmd_bone", None)
        if mmd_bone is not None and mmd_bone.name_j == mmd_name:
            return pose_bone.name
    if mmd_name in armature.pose.bones:
        return mmd_name
    return None


def scene_fps(scene):
    render = scene.render
    return render.fps / (render.fps_base or 1.0)


def fps_differs(scene):
    return abs(scene_fps(scene) - PMM_FPS) > 0.01


def short_text(text, limit=80):
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"
