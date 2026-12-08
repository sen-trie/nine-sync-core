from ...common.animation import frame_span, is_bridge_action, purge_actions, restore_points, snapshot_outside, tag_actions
from ...common.constants import ACTION_PREFIX, STUDIO_CAMERA_COLLECTION, STUDIO_CAMERA_UID
from ...common.scene_utils import ensure_collection
from ..camera import import_camera_track
from ..rigs import create_camera_rig, studio_camera_rigs
from ..scale import current_scale


def import_studio_camera(scene, settings, planned):
    uid, source = planned.binding
    keys = source.keys if source else []
    rig = studio_camera_rigs(scene).get(uid)
    scale = current_scale(settings)
    if rig is None:
        if not keys:
            return
        collection = ensure_collection(scene, STUDIO_CAMERA_COLLECTION)
        rig = create_camera_rig(collection, source.name, source.name, scale)
        rig[0][STUDIO_CAMERA_UID] = uid
    root, camera = rig
    if source:
        camera.name = source.name
        root.name = camera.name + " Target"
    if root.get("mmd_bridge_scale") != scale:
        camera.data.clip_end = 500 * scale
        root["mmd_bridge_scale"] = scale

    if keys:
        owners = [root, camera]
    else:
        # An empty or removed source clears just the managed motion. The camera
        # remains available to scene references and to a later Studio save.
        owners = [obj for obj in rig if obj.animation_data and is_bridge_action(obj.animation_data.action)]
    low, high = frame_span(key.frame for key in keys)
    previous = planned.before[1] if planned.before else None
    if previous:
        low, high = min(low, previous[0]), max(high, previous[1])
    kept = snapshot_outside(owners, low, high)
    for obj in owners:
        anim = obj.animation_data
        if anim is not None:
            if anim.use_tweak_mode:
                anim.use_tweak_mode = False
            anim.action = None
    name = "StudioCamera_%d" % uid
    purge_actions(ACTION_PREFIX + name + "_")
    if keys:
        import_camera_track(root, camera, keys, settings, ACTION_PREFIX + name)
    restore_points(kept)
    tag_actions(owners, name)
    visible = bool(keys and source.visible)
    root.hide_set(not visible)
    camera.hide_set(not visible)
