from ...common.animation import is_bridge_action, iter_fcurves
from .camera_aperture import strip_actions


ORTHO_SCALE = "ortho_scale"
DISTANCE = "empty_distance"
MMD_EXPRESSION = "25*abs(empty_distance)/45"
NANOEM_TAG = "ninesync_nanoem_ortho"
ASPECT_PATHS = {
    "render_width": "render.resolution_x",
    "render_height": "render.resolution_y",
    "pixel_width": "render.pixel_aspect_x",
    "pixel_height": "render.pixel_aspect_y",
}
ASPECT = "(render_width*pixel_width)/(render_height*pixel_height)"
# nanoem fits the distance-sized extent along the longer output axis.
# Blender's sensor fit decides which axis uses ortho_scale.
NANOEM_EXPRESSIONS = {
    "AUTO": "abs(empty_distance)",
    "HORIZONTAL": f"abs(empty_distance)*min(1,{ASPECT})",
    "VERTICAL": f"abs(empty_distance)*min(1,1/({ASPECT}))",
}


def projection_driver(camera):
    anim = camera.data.animation_data
    curve = anim.drivers.find(ORTHO_SCALE) if anim else None
    return curve.driver if curve is not None else None


def distance_driver(driver, camera):
    variable = driver.variables.get(DISTANCE) if driver is not None else None
    if variable is None or driver.type != "SCRIPTED" or variable.type != "TRANSFORMS":
        return False
    target = variable.targets[0]
    return (target.id == camera and target.transform_type == "LOC_Y"
            and target.transform_space == "LOCAL_SPACE")


def bridge_projection(camera):
    driver = projection_driver(camera)
    if not distance_driver(driver, camera):
        return ""
    names = {variable.name for variable in driver.variables}
    if driver.expression == MMD_EXPRESSION and names == {DISTANCE}:
        return "MMD"
    fit = camera.data.get(NANOEM_TAG)
    if fit not in NANOEM_EXPRESSIONS or driver.expression != NANOEM_EXPRESSIONS[fit]:
        return ""
    if names != ({DISTANCE} if fit == "AUTO" else {DISTANCE, *ASPECT_PATHS}):
        return ""
    return "nanoem"


def projection_matches(camera, scene):
    if bridge_projection(camera) != "nanoem" or camera.data[NANOEM_TAG] != camera.data.sensor_fit:
        return False
    if camera.data.sensor_fit == "AUTO":
        return True
    driver = projection_driver(camera)
    return all(
        (var := driver.variables[name]).type == "SINGLE_PROP"
        and var.targets[0].id == scene and var.targets[0].data_path == path
        for name, path in ASPECT_PATHS.items()
    )


def artist_projection(camera):
    anim = camera.data.animation_data
    if anim is None:
        return False
    curve = anim.drivers.find(ORTHO_SCALE)
    if curve is not None and (curve.mute or not bridge_projection(camera)):
        return True
    actions = [(anim.action, anim.action_slot)]
    for track in anim.nla_tracks:
        actions.extend(strip_actions(track.strips))
    return any(curve.data_path == ORTHO_SCALE
               for action, slot in actions if action is not None and not is_bridge_action(action)
               for curve in iter_fcurves(action, slot))


def apply_projection(camera, scene, nanoem):
    mode = bridge_projection(camera)
    if artist_projection(camera) or (not nanoem and mode != "nanoem"):
        return
    driver = projection_driver(camera)
    if driver is None:
        driver = camera.data.driver_add(ORTHO_SCALE).driver
        driver.type = "SCRIPTED"
        distance = driver.variables.new()
        distance.name = DISTANCE
        distance.type = "TRANSFORMS"
        target = distance.targets[0]
        target.id = camera
        target.transform_type = "LOC_Y"
        target.transform_space = "LOCAL_SPACE"
    for variable in list(driver.variables):
        if variable.name in ASPECT_PATHS:
            driver.variables.remove(variable)
    if not nanoem:
        driver.expression = MMD_EXPRESSION
        del camera.data[NANOEM_TAG]
        return
    fit = camera.data.sensor_fit
    if fit != "AUTO":
        for name, path in ASPECT_PATHS.items():
            variable = driver.variables.new()
            variable.name = name
            variable.type = "SINGLE_PROP"
            target = variable.targets[0]
            target.id_type = "SCENE"
            target.id = scene
            target.data_path = path
    camera.data[NANOEM_TAG] = fit
    driver.expression = NANOEM_EXPRESSIONS[fit]
