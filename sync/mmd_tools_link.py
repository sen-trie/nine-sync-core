import bpy
import importlib
import inspect
import logging
import sys
from functools import lru_cache
from bpy.app.translations import pgettext_iface as iface_, pgettext_n as n_
from mathutils import Vector

from ..common.constants import MMD_TOOLS_URL
from ..common.logger import log
from ..common.timing import PROFILE_DETAIL, count, detail_phase
from .frames import internal_frames, restore_scene_frame


# Oldest mmd_tools this bridge is tested against. mmd_tools is a separate extension that the user installs
# and updates; this add-on never installs, replaces or unregisters it. There is no upper bound: the API check
# below decides, so a newer release that keeps these names keeps working.
MMD_TOOLS_MIN_VERSION = (4, 5, 5)

# (submodule, names) this add-on calls directly. A release that drops one is reported as incompatible
# instead of failing in the middle of a sync.
REQUIRED_API = (
    ("core.vmd.importer", ("VMDImporter",)),
    ("core.vmd.exporter", ()),
    ("core.model", ("Model",)),
    ("core.camera", ("MMDCamera",)),
    ("core.light", ("MMDLight",)),
    ("core.pmx", ("load",)),
    ("core.pmd", ("load",)),
    ("core.pmd.importer", ("import_pmd_to_pmx",)),
    ("translations", ("translateFromJp",)),
    ("auto_scene_setup", ()),
    ("utils", ("makePmxBoneMap",)),
)

_status_cache = {}
_notice = ["", ()]


# The VMD import operator is the one hard dependency; its presence means mmd_tools
# is enabled.
def mmd_tools_installed():
    return hasattr(bpy.types, "MMD_TOOLS_OT_import_vmd")


# mmd_tools is installed under different package names (extension or legacy add-on),
# so its package is derived from its operator's module.
def mmd_tools_base():
    return bpy.types.MMD_TOOLS_OT_import_vmd.__module__.rsplit(".operators", 1)[0]


# Imports a submodule of whichever mmd_tools package is installed.
def mmd_module(name):
    return importlib.import_module(mmd_tools_base() + "." + name)


# The version as a tuple, from the attribute mmd_tools' own __init__ sets (extension), else bl_info (legacy
# add-on); None when it cannot be read.
def mmd_tools_version_tuple():
    try:
        base = mmd_tools_base()
        module = sys.modules.get(base) or importlib.import_module(base)
        raw = getattr(module, "MMD_TOOLS_VERSION", None)
        if raw is None:
            info = getattr(module, "bl_info", None)
            raw = info.get("version") if info else None
        if raw is None:
            return None
        if isinstance(raw, str):
            raw = raw.split(".")
        return tuple(int("".join(c for c in str(part) if c.isdigit()) or 0) for part in raw)
    except Exception:
        return None


# Returns (state, detail). State is "ok", "missing" (not installed or not enabled) or "incompatible"
# (too old, or an API this add-on calls is gone). Read-only: nothing of mmd_tools is touched. The result is
# cached per registered operator class, so a re-enable or update re-checks.
def mmd_tools_status():
    operator = getattr(bpy.types, "MMD_TOOLS_OT_import_vmd", None)
    if operator is None:
        _status_cache.clear()
        _notice[:] = [n_("mmd_tools is not installed or enabled"), ()]
        return "missing", "mmd_tools is not installed or enabled"
    key = (operator.__module__, id(operator))
    if key in _status_cache:
        return _status_cache[key]
    result = ("ok", "")
    notice = ["", ()]
    version = mmd_tools_version_tuple()
    wanted = ".".join(str(v) for v in MMD_TOOLS_MIN_VERSION)
    if version is not None and version < MMD_TOOLS_MIN_VERSION:
        notice = [n_("mmd_tools %s is too old; update it to %s or newer"), (".".join(map(str, version)), wanted)]
        result = ("incompatible", notice[0] % notice[1])
    else:
        for name, attributes in REQUIRED_API:
            try:
                module = mmd_module(name)
            except Exception as error:
                notice = [n_("mmd_tools has no usable module '%s' (%s); this version is not supported, use %s or newer"), (name, error, wanted)]
                result = ("incompatible", notice[0] % notice[1])
                break
            absent = [a for a in attributes if not hasattr(module, a)]
            if absent:
                notice = [n_("mmd_tools '%s' lacks %s; this version is not supported, use %s or newer"), (name, ", ".join(absent), wanted)]
                result = ("incompatible", notice[0] % notice[1])
                break
    _status_cache.clear()
    _status_cache[key] = result
    _notice[:] = notice
    return result


# The message of mmd_tools_status() in the UI language. The English text stays what the log and the
# support report show.
def mmd_tools_notice():
    mmd_tools_status()
    msgid, args = _notice
    return iface_(msgid) % args if args else iface_(msgid)


# True only when mmd_tools is enabled and passes the version and API checks.
def mmd_tools_available():
    return mmd_tools_status()[0] == "ok"


# (name, message, url) for each missing or unusable dependency, shown as notices in the panel.
def missing_dependencies():
    state, detail = mmd_tools_status()
    if state == "ok":
        return []
    return [("mmd_tools", mmd_tools_notice(), MMD_TOOLS_URL)]


# The importer, model and utils modules the bridge drives directly.
def mmd_tools_modules():
    return (
        mmd_module("core.vmd.importer"),
        mmd_module("core.model"),
        mmd_module("utils"),
    )


# For the support report; 'unknown' when it cannot be read.
def mmd_tools_version():
    version = mmd_tools_version_tuple() if mmd_tools_installed() else None
    return ".".join(str(v) for v in version) if version else "unknown"


# Captures mmd_tools' log output during an import so its summary and warnings are
# relayed through our own logger.
class CollectHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.summary = []
        self.warnings = []

    def emit(self, record):
        message = record.getMessage()
        if record.levelno >= logging.WARNING:
            self.warnings.append(message)
        elif message.startswith("----"):
            self.summary.append(message)


def use_cached_curve_lookup(importer, importer_module):
    # MMD Tools 4.5.14 searches for a curve both in its importer and in its
    # compatibility writer. Use the same channel bag for known-new curves.
    attr = "_VMDImporter__get_or_create_fcurve"
    original = getattr(importer, attr, None)
    compat = getattr(importer_module, "action_compat", None)
    create = getattr(compat, "new_fcurve", None)
    access = getattr(compat, "get_action_fcurves", None)
    if original is None or create is None:
        return
    curves_by_action = {}

    def get_or_create(action, data_path, index, action_group_name="", id_type="OBJECT"):
        cached = curves_by_action.get(action)
        if cached is None:
            wrapper = access(action) if access is not None else None
            get_channelbag = getattr(wrapper, "_get_channelbag", None)
            channelbag = get_channelbag(ensure=True, id_type=id_type) if get_channelbag is not None else None
            existing = channelbag.fcurves if channelbag is not None else action.fcurves
            curves = {(curve.data_path, curve.array_index) for curve in existing}
            cached = curves_by_action[action] = (channelbag, curves)
        channelbag, curves = cached
        key = (data_path, index)
        if key in curves:
            return original(action, data_path, index, action_group_name, id_type)
        if channelbag is not None:
            try:
                curve = channelbag.fcurves.new(data_path, index=index, group_name=action_group_name)
            except RuntimeError:
                # The compatibility writer handles a curve created outside this lookup.
                pass
            else:
                curves.add(key)
                return curve
        curve = create(action, data_path, index=index, group_name=action_group_name, id_type=id_type)
        curves.add(key)
        return curve

    setattr(importer, attr, get_or_create)


@lru_cache(maxsize=2048)
def flat_handle_offsets(width):
    # Store offsets with the same float precision as the original Vector math.
    return tuple(Vector((width * 20 / 127.0, width * 107 / 127.0)))


def set_vmd_interpolation(bezier, previous, current):
    """Match MMD Tools 4.5.14 while reusing offsets on flat VMD channels."""
    previous.interpolation = "BEZIER"
    previous.handle_right_type = "FREE"
    current.handle_left_type = "FREE"
    start = previous.co
    end = current.co
    start_x, start_y = start
    end_x, end_y = end
    dy = end_y - start_y
    # VMD keys are integral. This bound keeps their time difference exactly
    # representable in Blender's float vectors, even across frame zero.
    if start_y == end_y and abs(start_x) <= 2**23 and abs(end_x) <= 2**23:
        right, left = flat_handle_offsets(end_x - start_x)
        height = start_y + dy
        previous.handle_right = (start_x + right, height)
        current.handle_left = (start_x + left, height)
        return
    dx, dy = end - start
    x1, y1, x2, y2 = bezier
    if abs(dy) < 1e-4 or (x1 == y1 and x2 == y2):
        x1, y1, x2, y2 = 20, 20, 107, 107
    previous.handle_right = start + Vector((dx * x1 / 127.0, dy * y1 / 127.0))
    current.handle_left = start + Vector((dx * x2 / 127.0, dy * y2 / 127.0))


# Drives mmd_tools' VMDImporter directly instead of the operator, so one VMD can be
# assigned to several objects. Constructor arguments are filtered by signature to
# tolerate mmd_tools versions that differ. Root logging is swapped for a collector
# and the frame forced to 0 during the import, then both are restored. bone_mapper
# replaces mmd_tools' own name table (armature -> {VMD name: pose bone}).
def run_importer(tmp_path, scale, targets, action_name, detect_changes, bone_mapper=None):
    importer_mod, _model_mod, utils_mod = mmd_tools_modules()
    wanted = dict(
        filepath=tmp_path,
        scale=scale,
        bone_mapper=bone_mapper or utils_mod.makePmxBoneMap,
        use_pose_mode=False,
        frame_margin=0,
        use_mirror=False,
        use_nla=False,
        detect_camera_changes=detect_changes,
        detect_light_changes=detect_changes,
    )
    accepted = inspect.signature(importer_mod.VMDImporter.__init__).parameters
    scene = bpy.context.scene
    original_frame = (scene.frame_current, scene.frame_subframe)
    root_logger = logging.getLogger()
    previous_level = root_logger.level
    previous_handlers = list(root_logger.handlers)
    collector = CollectHandler()
    for handler in previous_handlers:
        root_logger.removeHandler(handler)
    root_logger.addHandler(collector)
    root_logger.setLevel(logging.INFO)
    try:
        # The frame is parked at 0 for the importer; FX's frame handler must not treat that as user navigation.
        with internal_frames():
            if original_frame != (0, 0.0):
                with detail_phase("importer_frame_zero", action_name):
                    if original_frame[1]:
                        scene.frame_set(0)
                    else:
                        scene.frame_current = 0
                if PROFILE_DETAIL:
                    count("importer_frame_writes")
            with detail_phase("importer_construct", action_name):
                importer = importer_mod.VMDImporter(
                    **{k: v for k, v in wanted.items() if k in accepted}
                )
                if bone_mapper is not None and mmd_tools_version_tuple() == (4, 5, 14):
                    use_cached_curve_lookup(importer, importer_mod)
                    if hasattr(importer, "_VMDImporter__setInterpolation"):
                        importer._VMDImporter__setInterpolation = set_vmd_interpolation
            accepts_action = "action_name" in inspect.signature(importer.assign).parameters
            for obj in targets:
                log.debug("assign -> %s (%s)", obj.name, obj.type)
                with detail_phase("importer_assign_" + obj.type.lower(), action_name + "/" + obj.name):
                    if accepts_action:
                        importer.assign(obj, action_name)
                    else:
                        importer.assign(obj)
    finally:
        root_logger.removeHandler(collector)
        for handler in previous_handlers:
            root_logger.addHandler(handler)
        root_logger.setLevel(previous_level)
        if (scene.frame_current, scene.frame_subframe) != original_frame:
            with internal_frames(), detail_phase("importer_frame_restore", action_name):
                if scene.frame_subframe or original_frame[1]:
                    restore_scene_frame(scene, *original_frame)
                else:
                    scene.frame_current = original_frame[0]
            if PROFILE_DETAIL:
                count("importer_frame_writes")
    for line in collector.summary:
        log.info("mmd_tools: %s", line)
    if collector.warnings:
        log.warning(
            "mmd_tools reported %d warning(s); first 10: %s",
            len(collector.warnings),
            collector.warnings[:10],
        )
    return collector
