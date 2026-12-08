import bpy

from ...common.animation import iter_fcurves, remove_action, rewrite_fcurve
from ...common.constants import CAMERA_APERTURE_TRACK
from ..clips import clear_empty_clip, find_bridge_clip, place_clip
from ..rigs import ensure_camera_rig


FSTOP = "dof.aperture_fstop"
BASE = "NineSync Base F-Stop"
MULTIPLIER = "NineSync Aperture Scale"
BASE_PATH = '["%s"]' % BASE
MULTIPLIER_PATH = '["%s"]' % MULTIPLIER
DRIVER = "base / max(aperture, 1e-12)"


def aperture_keys(project):
    keys = project.focus_keys
    return keys if keys is None or any(key.aperture != 1.0 for key in keys) else []


def fstop_driver(owner):
    anim = owner.animation_data
    return anim.drivers.find(FSTOP) if anim else None


def managed_driver(owner, curve):
    return curve is not None and curve.driver.expression == DRIVER and all(
        variable is not None and variable.type == "SINGLE_PROP" and variable.targets[0].id == owner
        and variable.targets[0].data_path == path
        for variable, path in ((curve.driver.variables.get("base"), BASE_PATH),
                               (curve.driver.variables.get("aperture"), MULTIPLIER_PATH))
    )


def strip_actions(strips):
    for strip in strips:
        if strip.action is not None:
            yield strip.action, strip.action_slot
        yield from strip_actions(strip.strips)


def artist_aperture(owner):
    anim = owner.animation_data
    if anim is None:
        return False
    driver = fstop_driver(owner)
    if driver is not None and not managed_driver(owner, driver):
        return True
    actions = [(anim.action, anim.action_slot)] if anim.action is not None else []
    for track in anim.nla_tracks:
        actions.extend(strip_actions(track.strips))
    return any(curve.data_path == FSTOP for action, slot in actions for curve in iter_fcurves(action, slot))


def apply_aperture_driver(owner, enable):
    curve = fstop_driver(owner)
    if not enable:
        if managed_driver(owner, curve):
            owner.driver_remove(FSTOP)
            if BASE in owner:
                owner.dof.aperture_fstop = owner[BASE]
        return
    if managed_driver(owner, curve):
        return
    if BASE not in owner:
        owner[BASE] = float(owner.dof.aperture_fstop)
        owner.id_properties_ui(BASE).update(min=0.0, soft_min=0.1, soft_max=128.0,
                                            description="Blender f-stop at Studio aperture scale 1")
    curve = owner.driver_add(FSTOP)
    driver = curve.driver
    driver.type = "SCRIPTED"
    for name, path in (("base", BASE_PATH), ("aperture", MULTIPLIER_PATH)):
        variable = driver.variables.new()
        variable.name = name
        variable.targets[0].id_type = "CAMERA"
        variable.targets[0].id = owner
        variable.targets[0].data_path = path
    driver.expression = DRIVER


def import_camera_aperture(scene, project, settings):
    _, camera = ensure_camera_rig(scene, settings, rebuild=False)
    owner = camera.data
    anim = owner.animation_data_create()
    before, slot = anim.action, anim.action_slot
    old = find_bridge_clip(owner, CAMERA_APERTURE_TRACK)
    keys = aperture_keys(project)
    conflict = artist_aperture(owner)
    if not keys:
        clear_empty_clip(owner, old, (CAMERA_APERTURE_TRACK,), before)
        if old is not None and old.users == 0:
            remove_action(old)
        apply_aperture_driver(owner, False)
        for prop in (BASE, MULTIPLIER):
            if prop in owner:
                del owner[prop]
        return

    if MULTIPLIER not in owner:
        owner[MULTIPLIER] = 1.0
        owner.id_properties_ui(MULTIPLIER).update(min=0.0, max=3.0, default=1.0,
                                                  description="Studio aperture multiplier")
    action = bpy.data.actions.new(CAMERA_APERTURE_TRACK)
    anim.action = action
    try:
        curve = action.fcurve_ensure_for_datablock(owner, MULTIPLIER_PATH, index=0)
        rewrite_fcurve(curve, [key.frame for key in keys], [key.aperture for key in keys])
        clip = place_clip(owner, old, CAMERA_APERTURE_TRACK, CAMERA_APERTURE_TRACK, before)
        for track in anim.nla_tracks:
            if track.name == CAMERA_APERTURE_TRACK:
                for strip in track.strips:
                    if strip.action == clip:
                        strip.extrapolation = "HOLD"
        apply_aperture_driver(owner, not conflict)
    finally:
        anim.action = before
        if slot is not None:
            anim.action_slot = slot
