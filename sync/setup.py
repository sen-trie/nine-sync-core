import os
import re

import bpy

from ..common.logger import log
from ..common.scene_utils import model_key
from .rigging.pmx_visibility import file_stamp, remember_visibility
from .targets import refresh_targets, target_usable


SEARCH_DEPTH = 4
SEARCH_LIMIT = 4000
_SCALAR_SDEF_SKIP = re.compile(
    r"mmd_sdef_driver\(self, obj, bulk_update=False, use_skip=True, use_scale=(?:True|False)\)"
)


# True once any PMM model is linked to a Blender model; Import Project is offered
# until then.
def pmm_linked(settings):
    return any(item.target is not None for item in settings.targets)


# The PMX a PMM model was saved with, or None. The stored path first, then by file name
# in the PMM's folder and a few levels below it, because projects move between machines
# and MMD often stores paths relative to its own folder.
def find_model_file(model, pmm_path):
    stored = model.path.replace("\\", os.sep)
    if getattr(model, "source_id", ""):
        return os.path.normpath(stored) if os.path.isfile(stored) else None
    base = os.path.basename(stored).lower()
    pmm_dir = os.path.dirname(pmm_path)
    for candidate in (stored, os.path.join(pmm_dir, stored), os.path.join(pmm_dir, base)):
        if candidate and os.path.isfile(candidate):
            return os.path.normpath(candidate)
    if not base:
        return None
    seen = 0
    for folder, dirs, files in os.walk(pmm_dir):
        depth = os.path.relpath(folder, pmm_dir).count(os.sep)
        if depth >= SEARCH_DEPTH:
            dirs[:] = []
        seen += 1
        if seen > SEARCH_LIMIT:
            break
        for name in files:
            if name.lower() == base:
                return os.path.normpath(os.path.join(folder, name))
    return None


def mmd_roots():
    return {o for o in bpy.data.objects if getattr(o, "mmd_type", "") == "ROOT"}


# Imports one PMX with mmd_tools' own importer and returns the root it made, or None.
# The importer reports its errors and still returns FINISHED, so the new root is what
# tells success apart.
def import_pmx(path, scale):
    before = mmd_roots()
    try:
        bpy.ops.mmd_tools.import_model(filepath=path, scale=scale)
    except RuntimeError as error:
        log.error("mmd_tools could not import %s: %s", path, error)
        return None
    made = [o for o in mmd_roots() - before if o.parent is None]
    return made[0] if made else None


def bind_pmx_sdef(root):
    """Activate the SDEF data MMD Tools stored during PMX import."""
    if not getattr(getattr(root, "mmd_root", None), "use_sdef", False):
        return
    meshes = []
    repairs = {}
    for obj in root.children_recursive:
        if obj.type != "MESH" or obj.data.shape_keys is None:
            continue
        keys = obj.data.shape_keys.key_blocks
        if not obj.data.shape_keys.is_editable or not all(
            name in keys for name in ("mmd_sdef_c", "mmd_sdef_r0", "mmd_sdef_r1")
        ):
            continue
        modifier = obj.modifiers.get("mmd_armature")
        if modifier is None or modifier.type != "ARMATURE" or modifier.object is None:
            continue
        skinning = keys.get("mmd_sdef_skinning")
        if skinning is not None:
            anim = obj.data.shape_keys.animation_data
            curve = anim.drivers.find(skinning.path_from_id("value")) if anim else None
            if not curve or curve.driver.type != "SCRIPTED" or not curve.driver.use_self:
                continue
            driver = curve.driver
            variable = driver.variables.get("obj")
            if (not _SCALAR_SDEF_SKIP.fullmatch(driver.expression) or variable is None
                    or variable.type != "SINGLE_PROP" or variable.targets[0].id != obj
                    or variable.targets[0].data_path != "name"):
                continue
            repairs[obj] = driver
        meshes.append(obj)
    if not meshes:
        return
    # MMD Tools' driver references the object, so a shared mesh cannot have two bindings.
    users = bpy.data.user_map(subset={obj.data for obj in meshes}, value_types={"OBJECT"})
    meshes = [obj for obj in meshes if not any(
        other != obj and other.type == "MESH" and other.data == obj.data for other in users.get(obj.data, ())
    )]
    unbound = []
    for obj in meshes:
        driver = repairs.get(obj)
        if driver is None:
            unbound.append(obj)
        else:
            # Keep the existing key, mask and bone dependencies. The scalar cache
            # can skip writing vertices after switching evaluation graphs.
            driver.expression = driver.expression.replace("use_skip=True", "use_skip=False")
            log.info("disabled the scalar SDEF cache shortcut on '%s'", obj.name)
    if not unbound:
        return
    try:
        with bpy.context.temp_override(selected_objects=unbound):
            # The bone cache spans evaluation graphs, but the deformed vertices do not.
            bpy.ops.mmd_tools.sdef_bind(use_skip=False)
    except RuntimeError as error:
        log.warning("project import: could not bind SDEF on '%s': %s", root.name, error)


# Reads the PMM's models into the target list, then imports each one no Blender model
# matched and links it to its row. A PMM that uses one PMX twice gets two imports, one
# per row. Returns (imported names, PMM names whose PMX was not found, failed names).
def setup_models(settings, project, pmm_path, scale, selected=None, assignments=None):
    refresh_targets(settings, project, assignments)
    by_key = {model_key(m): m for m in project.models}
    imported, missing, failed = [], [], []
    for item in settings.targets:
        if selected is not None:
            item.enabled = item.key in selected
            if not item.enabled:
                continue
        if item.target is not None and target_usable(item.target):
            continue
        model = by_key.get(item.key)
        if model is None:
            continue
        path = find_model_file(model, pmm_path)
        if path is None:
            log.warning("project import: PMX for '%s' not found (%s)", item.pmm_name, model.path)
            missing.append(item.pmm_name)
            continue
        try:
            stamp = file_stamp(path)
        except OSError:
            stamp = None
        root = import_pmx(path, scale)
        if root is None:
            failed.append(item.pmm_name)
            continue
        root["ninesync_pmx_path"] = path
        remember_visibility(root, model, path, stamp)
        if path.lower().endswith(".pmx"):
            bind_pmx_sdef(root)
        item.target = root
        item.enabled = True
        imported.append(item.pmm_name)
        log.info("project import: imported '%s' from %s at scale %g as '%s'", item.pmm_name, path, scale, root.name)
    return imported, missing, failed
