from math import radians

from mathutils import Matrix, Vector

from ..common.animation import describe_action, find_fcurve, iter_fcurves, offset_active_keys
from ..common.constants import ACTION_PREFIX, FOLLOW_PREFIX, TEMP_PREFIX
from ..common.logger import log
from ..common.scene_utils import find_armature, model_key, pose_bone_name
from ..pmm import build_scene_vmd
from .mmd_tools_link import run_importer
from .outside_parent import rest_rotation_inverse
from .rigs import ensure_camera_rig
from .scale import current_scale
from .tempfiles import remove_file, write_temp_vmd


# Maps each (model, bone) that camera keys follow to an armature and pose bone, with
# a message per pair that cannot be resolved (mapped to None, so the camera still
# imports). Read-only, so the plan can use it too.
def follow_table(project, settings):
    table = {}
    problems = []
    if not settings.follow_camera:
        return table, problems
    items = {t.key: t for t in settings.targets}
    by_index = {m.index: m for m in project.models}
    for key in project.camera_keys:
        if key.parent_model < 0 or key.parent_bone < 0:
            continue
        pair = (key.parent_model, key.parent_bone)
        if pair in table:
            continue
        table[pair] = None
        model = by_index.get(key.parent_model)
        if model is None:
            problems.append("camera follows model %d which is not in the PMM" % key.parent_model)
            continue
        item = items.get(model_key(model))
        if item is None or item.target is None:
            problems.append(
                "camera follows '%s' but that model has no Blender target assigned" % model.name
            )
            continue
        armature = find_armature(item.target)
        if armature is None:
            problems.append("camera follow: root '%s' has no armature" % item.target.name)
            continue
        if key.parent_bone >= len(model.bone_names):
            problems.append(
                "camera follow: bone index %d out of range for '%s'" % (key.parent_bone, model.name)
            )
            continue
        mmd_name = model.bone_names[key.parent_bone]
        bone = pose_bone_name(armature, mmd_name)
        if bone is None:
            problems.append(
                "camera follow: bone '%s' not found on armature '%s'" % (mmd_name, armature.name)
            )
            continue
        table[pair] = (armature, bone)
    return table, problems


# follow_table with its outcome logged, for the import.
def resolve_follow(project, settings):
    table, problems = follow_table(project, settings)
    for problem in problems:
        log.warning("%s", problem)
    for pair, resolved in table.items():
        if resolved is not None:
            log.info(
                "camera follow resolved: model %d bone %d -> %s / %s",
                pair[0],
                pair[1],
                resolved[0].name,
                resolved[1],
            )
    return table


# Constant interpolation, so a follow constraint switches on or off instantly
# instead of blending.
def make_constant(obj, path):
    anim = obj.animation_data
    action = anim.action if anim else None
    if action is None:
        log.warning("no action on '%s' to set constant interpolation", obj.name)
        return
    for fcurve in iter_fcurves(action, anim.action_slot):
        if fcurve.data_path == path:
            for point in fcurve.keyframe_points:
                point.interpolation = "CONSTANT"


# One Child Of constraint per followed bone. Its influence is keyed 1 on the camera
# keys that use it and 0 on the rest, which reproduces MMD's per-key parent.
def apply_follow(root, project, plan, settings):
    for constraint in [c for c in root.constraints if c.name.startswith(FOLLOW_PREFIX)]:
        root.constraints.remove(constraint)
    keys = sorted(project.camera_keys, key=lambda k: k.frame)
    for pair, resolved in plan.items():
        if resolved is None:
            continue
        armature, bone = resolved
        constraint = root.constraints.new(type="CHILD_OF")
        constraint.name = FOLLOW_PREFIX + "_%d_%d" % pair
        constraint.target = armature
        constraint.subtarget = bone
        constraint.use_rotation_x = settings.follow_rotation
        constraint.use_rotation_y = settings.follow_rotation
        constraint.use_rotation_z = settings.follow_rotation
        constraint.use_scale_x = False
        constraint.use_scale_y = False
        constraint.use_scale_z = False
        constraint.set_inverse_pending = False
        constraint.inverse_matrix = (
            rest_rotation_inverse(armature, bone) if settings.follow_rotation else Matrix.Identity(4)
        )
        constraint.influence = 1.0
        path = 'constraints["%s"].influence' % constraint.name
        for key in keys:
            active = (key.parent_model, key.parent_bone) == pair
            constraint.influence = 1.0 if active else 0.0
            constraint.keyframe_insert("influence", frame=key.frame)
        make_constant(root, path)
        log.info(
            "follow constraint '%s' -> %s / %s (rotation=%s)",
            constraint.name,
            armature.name,
            bone,
            settings.follow_rotation,
        )


def apply_exact_fov(root, keys):
    """Restore fractional project FOV values and their incoming Bézier curves."""
    if not any(key.fov != round(key.fov) for key in keys):
        return
    curve = find_fcurve(root, "mmd_camera.angle", 0)
    points = curve.keyframe_points
    # Use the generated Blender frame times and keep MMD Tools' constant cuts.
    # Rebuild the handles from the source because an integer VMD can turn a
    # fractional segment into a flat one and discard its easing.
    ordered = sorted(keys, key=lambda key: key.frame)
    for point, key in zip(points, ordered, strict=True):
        point.co.y = radians(key.fov)
    for previous, point, key in zip(points[:-1], points[1:], ordered[1:], strict=True):
        x1, y1, x2, y2 = key.interpolation[20:24]
        delta = point.co - previous.co
        if abs(delta.y) < 1e-4 or (x1 == y1 and x2 == y2):
            x1, y1, x2, y2 = 20, 20, 107, 107
        previous.handle_right = previous.co + Vector((delta.x * x1 / 127, delta.y * y1 / 127))
        point.handle_left = previous.co + Vector((delta.x * x2 / 127, delta.y * y2 / 127))
    points[0].handle_left.y = points[0].co.y
    points[-1].handle_right.y = points[-1].co.y
    curve.update()


def import_camera_track(root, camera, keys, settings, action_name):
    frame_offset = max(0, -keys[0].frame) if keys else 0
    data = build_scene_vmd(keys, frame_offset)
    tmp_path = write_temp_vmd(data, TEMP_PREFIX + "camera_")
    try:
        run_importer(
            tmp_path,
            current_scale(settings),
            [camera],
            action_name,
            True,
        )
    finally:
        remove_file(tmp_path)
    if frame_offset:
        for obj in (root, camera):
            offset_active_keys(obj, -frame_offset)
            anim = obj.animation_data
            for curve in iter_fcurves(anim.action, anim.action_slot):
                if curve.data_path == "mmd_camera.is_perspective":
                    continue
                for point in curve.keyframe_points:
                    if point.co.x < 0:
                        point.interpolation = "LINEAR"
    apply_exact_fov(root, keys)
    describe_action("camera root", root)
    describe_action("camera distance", camera)


# Camera keys go through a temp VMD that mmd_tools turns into rig animation, then
# the follow constraints are applied.
def import_camera(scene, project, settings):
    root, camera = ensure_camera_rig(scene, settings)
    import_camera_track(root, camera, project.camera_keys, settings, ACTION_PREFIX + "Scene")
    apply_follow(root, project, resolve_follow(project, settings), settings)
    if scene.camera != camera:
        scene.camera = camera
        log.info("scene camera set to '%s'", camera.name)
