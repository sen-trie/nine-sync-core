import traceback

from ..common.animation import (
    clear_bridge_nla,
    collect_owners,
    frame_span,
    is_bridge_action,
    purge_actions,
    reset_animation,
    restore_points,
    snapshot_outside,
    tag_actions,
)
from ..common.constants import ACTION_PREFIX, CAMERA_APERTURE_TRACK, CAMERA_FOCUS_TRACK, STUDIO_CAMERA_PART
from ..common.logger import log
from .camera import import_camera
from .camera_channels.camera_aperture import import_camera_aperture
from .camera_channels.camera_focus import import_camera_focus
from .camera_channels.camera_projection import apply_projection
from .light import import_light
from .plan import BLOCKED
from .rigs import ensure_camera_rig, ensure_light_rig
from .mmdx12.studio_cameras import import_studio_camera
from .sync_state import find_scene_rig, forget_scene_part, write_scene_part


# (rig builder, key attribute, action base name, importer) per scene element.
ELEMENTS = {
    "camera": (ensure_camera_rig, "camera_keys", "Scene", import_camera),
    "light": (ensure_light_rig, "light_keys", "Light", import_light),
}


def log_first_keys(project, plan):
    camera = plan.get("camera")
    if camera is not None and camera.runs:
        first = project.camera_keys[0]
        log.info(
            "first camera key: frame=%d distance=%.3f look_at=%s angle=%s fov=%.6g parent=(%d,%d) perspective_raw=%d",
            first.frame,
            first.distance,
            tuple(round(v, 3) for v in first.look_at),
            tuple(round(v, 3) for v in first.angle),
            first.fov,
            first.parent_model,
            first.parent_bone,
            first.perspective,
        )
    light = plan.get("light")
    if light is not None and light.runs:
        first = project.light_keys[0]
        log.info(
            "first light key: frame=%d color=%s direction=%s",
            first.frame,
            first.color,
            first.direction,
        )


# Rebuilds one element. Like models, it saves the user's keys outside the PMM span
# first and restores them afterwards. Only this element's IDs are reset, and only its
# own unused actions are purged, so the other element's animation is never touched.
def rebuild_element(scene, project, settings, kind, previous_span=None, previous_source_range=None):
    ensure_rig, attribute, base, importer = ELEMENTS[kind]
    root, child = ensure_rig(scene, settings)
    owners = collect_owners([root, child])
    artist_camera_data = None
    if kind == "camera" and (anim := child.data.animation_data) is not None:
        if anim.action is not None and not is_bridge_action(anim.action):
            artist_camera_data = (anim, anim.action, anim.action_slot)
            owners.remove(child.data)
    low, high = frame_span(k.frame for k in getattr(project, attribute))
    if previous_span is not None:
        low, high = min(low, previous_span[0]), max(high, previous_span[1])
    kept = snapshot_outside(owners, low, high, exclude_span=previous_source_range)
    log.info("%s: keeping keys outside the PMM span on %d curve(s)", kind, len(kept))
    keep = (CAMERA_FOCUS_TRACK, CAMERA_APERTURE_TRACK) if kind == "camera" else ()
    clear_bridge_nla(owners, keep=keep)
    reset_animation([root, child])
    purge_actions(ACTION_PREFIX + base)
    try:
        importer(scene, project, settings)
    finally:
        if artist_camera_data is not None:
            anim, action, slot = artist_camera_data
            anim.action = action
            if slot is not None:
                anim.action_slot = slot
    restored = restore_points(kept)
    tag_actions(owners, base)
    log.info("%s: restored %d preserved key(s)", kind, restored)


# A skipped camera still becomes the scene camera when that option asks for it; that
# changes no animation.
def keep_scene_camera(scene):
    rig = find_scene_rig(scene, "camera")
    if rig is not None and scene.camera != rig[1]:
        scene.camera = rig[1]
        log.info("scene camera set to '%s'", rig[1].name)


# Camera and light sync as the plan decided, each element on its own: an unchanged one
# is not touched, and a failure in one leaves the other free to import. A record moves
# forward only for an element that imported. Returns how many elements were imported.
def import_scene_elements(scene, project, settings, plan):
    if project.scene_error:
        log.warning("camera/light section could not be read: %s", project.scene_error)
        return 0
    log.info(
        "scene elements: camera keys=%d (sync=%s), light keys=%d (sync=%s)",
        len(project.camera_keys),
        settings.sync_camera,
        len(project.light_keys),
        settings.sync_light,
    )
    log_first_keys(project, plan.scene)
    done = 0
    for kind, part in plan.scene.items():
        level = log.warning if part.operation == BLOCKED else log.info
        level("plan %s: %s -> %s (%s)", kind, part.operation, part.destination, part.reason)
        for warning in part.warnings:
            log.warning("plan %s: %s", kind, warning)
        if not part.runs:
            continue
        try:
            if kind == "focus":
                import_camera_focus(scene, project, settings, part)
            elif kind == "aperture":
                import_camera_aperture(scene, project, settings)
            elif kind == "projection":
                rig = find_scene_rig(scene, "camera")
                if rig is None:
                    raise RuntimeError("Camera projection has no usable camera")
                apply_projection(rig[1], scene, part.binding)
            elif part.part == STUDIO_CAMERA_PART:
                import_studio_camera(scene, settings, part)
            else:
                previous_span = part.before[1] if part.before else None
                rebuild_element(scene, project, settings, kind,
                                previous_span if previous_span and previous_span[0] < 0 else None,
                                part.previous_source_range)
        except Exception as error:
            log.error("%s failed: %s\n%s", kind, error, traceback.format_exc())
            forget_scene_part(settings, kind)
            continue
        write_scene_part(settings, plan.source, kind, part)
        done += 1
    camera = plan.scene.get("camera")
    if settings.sync_camera and camera is not None and not camera.runs:
        keep_scene_camera(scene)
    return done
