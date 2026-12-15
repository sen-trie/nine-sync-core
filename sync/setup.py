import os
import re

import bpy
from bpy.app.translations import pgettext_iface as iface_

from ..common.logger import log
from ..common.scene_utils import model_key
from .import_acceleration import ModelImports
from .rigging.pmx_visibility import file_stamp, remember_visibility
from .targets import refresh_targets, target_usable


SEARCH_DEPTH = 4
SEARCH_LIMIT = 4000
_SCALAR_SDEF_SKIP = re.compile(
    r"mmd_sdef_driver\(self, obj, bulk_update=False, use_skip=True, use_scale=(?:True|False)\)"
)
_AUTO_SDEF_RESULT = re.compile(
    r"mmd_sdef_driver\(self, obj, bulk_update=(True|False), use_skip=False, use_scale=False\)"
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


def _sdef_mode(obj):
    """Read the result of a fresh automatic bind without changing its driver."""
    keys = obj.data.shape_keys
    skinning = keys.key_blocks.get("mmd_sdef_skinning")
    if skinning is None or not keys.animation_data:
        return None
    curve = keys.animation_data.drivers.find(skinning.path_from_id("value"))
    if not curve or curve.driver.type != "SCRIPTED" or not curve.driver.use_self:
        return None
    match = _AUTO_SDEF_RESULT.fullmatch(curve.driver.expression)
    if not match:
        return None
    # The bind operator exposes "1" for Normal and "2" for Bulk.
    mode = "2" if match[1] == "True" else "1"
    prop = bpy.ops.mmd_tools.sdef_bind.get_rna_type().properties.get("mode")
    if prop and prop.type == "ENUM" and mode in prop.enum_items:
        return mode
    return None


def bind_pmx_sdef(root, *, modes=None, source=None):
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
    # Only freshly imported, single-mesh bindings have an unambiguous match.
    # Cache the operator option alone. Each copy still gets its own driver.
    key = None
    if modes is not None and source is not None and len(meshes) == len(unbound) == 1:
        key = (source, len(unbound[0].data.vertices))
    options = {"use_skip": False}
    if key is not None and key in modes:
        options["mode"] = modes[key]
    try:
        with bpy.context.temp_override(selected_objects=unbound):
            # The bone cache spans evaluation graphs, but the deformed vertices do not.
            result = bpy.ops.mmd_tools.sdef_bind(**options)
        if key is not None and key not in modes and "FINISHED" in result:
            mode = _sdef_mode(unbound[0])
            if mode is not None:
                modes[key] = mode
    except RuntimeError as error:
        log.warning("project import: could not bind SDEF on '%s': %s", root.name, error)


# Reads the PMM's models into the target list, then imports each one no Blender model
# matched and links it to its row. A PMM that uses one PMX twice gets two imports, one
# per row. Returns (imported names, PMM names whose PMX was not found, failed names).
def setup_models(settings, project, pmm_path, scale, selected=None, assignments=None):
    steps = setup_model_steps(settings, project, pmm_path, scale, selected, assignments)
    while True:
        try:
            next(steps)
        except StopIteration as done:
            return done.value


def setup_model_steps(settings, project, pmm_path, scale, selected=None, assignments=None, *, run=None, preview=None):
    if run:
        run.stage = 2
        yield from run.tick(0.06, iface_("Finding model files"))
    refresh_targets(settings, project, assignments)
    by_key = {model_key(m): m for m in project.models}
    pending = []
    resolved = {}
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
        # Source-ID models require an exact path. Only PMM slots can search
        # beside the project when the stored file has moved.
        lookup = (model.path, bool(getattr(model, "source_id", "")))
        if lookup not in resolved:
            resolved[lookup] = find_model_file(model, pmm_path)
        path = resolved[lookup]
        if path is None:
            log.warning("project import: PMX for '%s' not found (%s)", item.pmm_name, model.path)
            missing.append(item.pmm_name)
            continue
        pending.append((item, model, path))

    # MMD Tools builds physics inside import_pmx. Never yield with its temporary
    # bindings installed or before the new root has been linked to its row.
    skinning = []
    if pending:
        imports = ModelImports(path for _, _, path in pending)
    for index, (item, model, path) in enumerate(pending):
        if run:
            detail = iface_("Model %d of %d: %s") % (index + 1, len(pending), item.pmm_name)
            yield from run.tick(0.08 + 0.62 * index / len(pending), detail)
        try:
            stamp = file_stamp(path)
        except OSError:
            stamp = None
        with imports.model(path, preview):
            root = import_pmx(path, scale)
        if root is None:
            failed.append(item.pmm_name)
            continue
        root["ninesync_pmx_path"] = path
        remember_visibility(root, model, path, stamp)
        if path.lower().endswith(".pmx"):
            skinning.append((root, item.pmm_name, (path, stamp) if stamp is not None else None))
        item.target = root
        item.enabled = True
        imported.append(item.pmm_name)
        log.info("project import: imported '%s' from %s at scale %g as '%s'", item.pmm_name, path, scale, root.name)
    if run:
        run.stage = 3
        if not skinning:
            yield from run.tick(0.70, iface_("No new PMX models"))
    sdef_modes = {}
    for index, (root, name, source) in enumerate(skinning):
        if run:
            detail = iface_("Model %d of %d: %s") % (index + 1, len(skinning), name)
            yield from run.tick(0.70 + 0.08 * index / len(skinning), detail)
        bind_pmx_sdef(root, modes=sdef_modes, source=source)
    return imported, missing, failed
