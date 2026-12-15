import math
from bpy.app.translations import pgettext_iface as iface_

from ...sync.scale import current_scale
from ...sync.sync_state import find_scene_rig


def draw_readout(layout, context):
    scale = current_scale(context.scene.mmd_bridge)
    camera_rig = find_scene_rig(context.scene, "camera")
    if camera_rig:
        root, camera = camera_rig
        loc = root.location
        rot = root.rotation_euler
        layout.label(
            text=iface_("Camera position: %.2f, %.2f, %.2f")
            % (loc.x / scale, loc.z / scale, loc.y / scale)
        )
        layout.label(
            text=iface_("Camera angle: %.2f, %.2f, %.2f")
            % (-math.degrees(rot.x), math.degrees(rot.z), math.degrees(rot.y))
        )
        layout.label(text=iface_("Distance: %.2f") % (-camera.location.y / scale))
        mmd_camera = getattr(root, "mmd_camera", None)
        if mmd_camera is not None:
            layout.label(text=iface_("View angle: %.1f") % math.degrees(mmd_camera.angle))
    else:
        layout.label(text="No MMD camera yet")
    light_rig = find_scene_rig(context.scene, "light")
    if light_rig:
        light = light_rig[1]
        color = light.data.color
        pos = light.location
        layout.label(
            text=iface_("Light RGB: %d, %d, %d")
            % (round(color[0] * 255), round(color[1] * 255), round(color[2] * 255))
        )
        layout.label(
            text=iface_("Light position: %.2f, %.2f, %.2f") % (-pos.x, -pos.z, -pos.y)
        )
