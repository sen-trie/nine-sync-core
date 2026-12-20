"""The active profile stays in Scene.mmd_bridge for existing files and callers."""
from collections import defaultdict
import json
import os

import bpy

from .analysis import clear_analysis


def path_key(path):
    return os.path.normcase(os.path.normpath(bpy.path.abspath(path))) if path else ""


def saved_index(scene, path):
    key = path_key(path)
    return next((i for i, p in enumerate(scene.ninesync_projects) if path_key(p.filepath) == key), -1)


def profile_for(scene, path):
    index = saved_index(scene, path)
    return scene.ninesync_projects[index] if index >= 0 else scene.mmd_bridge


def title(profile):
    return bpy.path.basename(profile.filepath)


def _copy_fields(source, dest):
    # RNA pointers survive object renames and file reloads. Assign target before
    # its clips and records because on_target_changed clears them.
    for prop in dest.bl_rna.properties:
        name = prop.identifier
        if prop.is_readonly or name.startswith("export_") or name in {"name", "inspect_model", "rigify_mode"}:
            continue
        if source is not None and source.is_property_set(name):
            setattr(dest, name, getattr(source, name))
        else:
            dest.property_unset(name)


def _load(dest, source):
    dest.targets.clear()
    dest.property_unset("inspect_model")
    _copy_fields(source, dest)
    if source is None:
        return
    for item in source.targets:
        row = dest.targets.add()
        _copy_fields(item, row)
        if "rigify_mode_v" in item:
            row["rigify_mode_v"] = item["rigify_mode_v"]
        for slot in item.rigify_slots:
            _copy_fields(slot, row.rigify_slots.add())


# FX owns its RNA types. Retain only the project rows, leaving standalone
# accessories and renderer preferences alone, even when FX loads separately.
_FX_FIELDS = ("key", "display", "enabled", "effect_checked", "use_effect",
              "effect_path", "effect_note", "show_controls", "parent_bone")


def capture_fx(scene):
    fx = getattr(scene, "ninesync_fx", None)
    if fx is None or not hasattr(fx, "accessories"):
        return scene.mmd_bridge.project_fx
    rows = [{k: getattr(row, k) for k in _FX_FIELDS if hasattr(row, k)}
            for row in fx.accessories if not row.standalone]
    return json.dumps({"sync": fx.sync_accessories, "rows": rows}, ensure_ascii=False)


def restore_fx(scene, data):
    fx = getattr(scene, "ninesync_fx", None)
    if fx is None or not hasattr(fx, "accessories"):
        return
    settings = scene.mmd_bridge
    state = json.loads(data) if data else {}
    for i in reversed(range(len(fx.accessories))):
        if not fx.accessories[i].standalone:
            fx.accessories.remove(i)
    fx.sync_accessories = state.get("sync", True)
    for values in state.get("rows", ()):
        row = fx.accessories.add()
        for key in _FX_FIELDS:
            if key in values and hasattr(row, key):
                setattr(row, key, values[key])
    fx.filepath = settings.filepath
    fx.targets.clear()
    for row in settings.targets:
        link = fx.targets.add()
        link.key, link.pmm_name, link.target = row.key, row.pmm_name, row.target


def activate(scene, path, *, discard=False):
    """Select a stored or new source without reading it or applying animation."""
    active = scene.mmd_bridge
    if not discard and path_key(active.filepath) == path_key(path):
        return
    saved = scene.ninesync_projects
    index = saved_index(scene, path)
    if active.filepath and not discard:
        previous = saved.add()
        _load(previous, active)
        previous.project_fx = capture_fx(scene)
    if index >= 0:
        _load(active, saved[index])
        saved.remove(index)
    else:
        if active.filepath or discard:
            _load(active, None)
        active.filepath = path
    restore_fx(scene, active.project_fx)
    clear_analysis()


def _descendants(root, children):
    pending = list(children.get(root, ()))
    while pending:
        child = pending.pop()
        yield child
        pending.extend(children.get(child, ()))


def _model_parts(root, children):
    """Follow MMD Tools' model structure without recursively deleting user props."""
    for child in children.get(root, ()):
        if child.type == "ARMATURE":
            yield child
            for mesh in children.get(child, ()):
                if mesh.type == "MESH" and mesh.find_armature() == child:
                    yield mesh
        elif getattr(child, "mmd_type", "") in {"JOINT_GRP_OBJ", "RIGID_GRP_OBJ", "TEMPORARY_GRP_OBJ"}:
            yield child
            for part in _descendants(child, children):
                if getattr(part, "mmd_type", "NONE") in {"JOINT", "RIGID_BODY"}:
                    yield part


def _project_rigs(scene, index, owners):
    from ..common.constants import STUDIO_CAMERA_PART
    from .plan import source_identity
    from .rigs import studio_camera_rigs
    from .sync_state import find_scene_rig, output_sources, read_scene_record

    profiles = [(-1, scene.mmd_bridge), *enumerate(scene.ninesync_projects)]
    source = source_identity(dict(profiles)[index])
    outputs = output_sources(scene)
    rigs = {kind: find_scene_rig(scene, kind) for kind in ("camera", "light")}
    rigs.update({f"{STUDIO_CAMERA_PART}:{uid}": pair for uid, pair in studio_camera_rigs(scene).items()})
    for kind, pair in rigs.items():
        if not pair or "mmd_bridge_scale" not in pair[0]:
            continue
        parts = {kind}
        if kind == "camera":
            parts.update(("focus", "aperture", "projection"))
        # The last writer can be a one-time import with no linked profile.
        if outputs.get(kind, {}).get("source") != source:
            continue
        for i, profile in profiles:
            if i == index or not profile.filepath:
                continue
            record = read_scene_record(profile, source_identity(profile)) or {}
            if parts.intersection(record.get("parts", {})):
                owners[pair[0]].add(title(profile))
        if any(outputs[p].get("source") != source for p in parts if p in outputs):
            owners[pair[0]].add("another source")
        yield pair[0], (pair[1], parts)


def unlink_plan(scene, index):
    objects, summary, _ = _unlink_plan(scene, index)
    return objects, summary


def _unlink_plan(scene, index):
    models, keys = set(), set()
    owners, key_owners = defaultdict(set), defaultdict(set)
    fx = getattr(scene, "ninesync_fx", None)
    collection = getattr(fx, "accessory_collection", None)
    for i, profile in [(-1, scene.mmd_bridge), *enumerate(scene.ninesync_projects)]:
        for row in profile.targets:
            if row.target:
                if i == index:
                    models.add(row.target)
                else:
                    owners[row.target].add(title(profile))
        if collection:
            data = capture_fx(scene) if i == -1 else profile.project_fx
            for row in json.loads(data).get("rows", ()) if data else ():
                if i == index:
                    keys.add(row["key"])
                else:
                    key_owners[row["key"]].add(title(profile))

    accessories = set()
    if collection:
        for row in fx.accessories:
            if row.standalone:
                key_owners[row.key].add("standalone FX")
        for obj in collection.objects:
            key = obj.get("mmd_bridge_accessory")
            if key in keys:
                accessories.add(obj)
            if key in key_owners:
                owners[obj].update(key_owners[key])

    rigs = dict(_project_rigs(scene, index, owners))
    if not models and not accessories and not rigs:
        return set(), [], {}

    # Blender's Object.users_scene and children_recursive each scan the file.
    # Index once per plan, including a fresh check on confirmation.
    children = defaultdict(list)
    for obj in bpy.data.objects:
        if (parent := obj.parent) is not None:
            children[parent].append(obj)
    local = set(scene.objects)
    others = [(other.name, set(other.objects)) for other in bpy.data.scenes if other != scene]
    fx_objects = set(collection.objects) if accessories else set()
    result, summary = set(), []
    for root in sorted(models | accessories | rigs.keys(), key=lambda obj: obj.name.casefold()):
        group = {root}
        if root in rigs:
            group.add(rigs[root][0])
        elif root in accessories:
            group.update(child for child in _descendants(root, children) if child in fx_objects)
        elif getattr(root, "mmd_type", "") == "ROOT":
            group.update(_model_parts(root, children))
        shared = {name for obj in group for name in owners.get(obj, ())}
        shared.update(name for name, objects in others if not group.isdisjoint(objects))
        reason = ""
        if shared:
            reason = "Shared with " + ", ".join(sorted(shared, key=str.casefold))
        elif not group.issubset(local) or any(obj.library or obj.override_library for obj in group):
            reason = "Linked or outside this scene"
        else:
            result.update(group)
        summary.append((root.name, reason))
    return result, summary, rigs


def unlink(scene, index, *, delete_objects=False):
    objects = set()
    if delete_objects:
        from .rigs import remove_rig
        from .sync_state import output_sources

        objects, _, rigs = _unlink_plan(scene, index)
        outputs = output_sources(scene)
        for root, (child, parts) in rigs.items():
            if root not in objects:
                continue
            objects.difference_update((root, child))
            collections = list(root.users_collection)
            if remove_rig(scene, root):
                for part in parts:
                    outputs.pop(part, None)
                for collection in collections:
                    if collection.get("ninesync_collection") and not collection.objects and not collection.children:
                        bpy.data.collections.remove(collection)
        scene.ninesync_output_sources = json.dumps(outputs)
    if index >= 0:
        scene.ninesync_projects.remove(index)
    else:
        saved = scene.ninesync_projects
        activate(scene, saved[0].filepath if saved else "", discard=True)
    if objects:
        bpy.data.batch_remove(ids=objects)
