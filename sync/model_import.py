import copy
import logging
import traceback

import bpy

from ..common.animation import (
    clear_bridge_nla,
    collect_owners,
    describe_action,
    frame_span,
    offset_active_keys,
    purge_actions,
    reset_animation,
    restore_points,
    snapshot_outside,
    tag_actions,
)
from ..common.constants import ACTION_PREFIX, TEMP_PREFIX
from ..common.logger import log
from ..common.scene_utils import find_armature, short_text
from ..common.timing import PROFILE_DETAIL, count, phase
from ..pmm import bone_track_moves, build_vmd
from .clips import (
    clip_track_names,
    clear_empty_clip,
    find_bridge_clip,
    find_bridge_clip_any,
    model_label,
    owned_clip,
    place_clip,
    primary_key_owner,
    release_stash,
)
from .mmd_tools_link import mmd_tools_modules, run_importer
from .morph_keys import ensure_morph_keys
from .morphs import report_morphs, resolve_morph_names
from .bone_morphs import apply_bone_morphs
from .rigging.arm_ik import bake_wrist_ik
from .rigging.early_ik import PHYSICS_OVERLAY, install_early_ik, set_physics_overlay
from .rigging.grants import fix_partial_grants
from .ik import apply_ik_keys
from .rigging.ik_translation import correct_ik_translation
from .rigging.twist_ik import install_twist_aims, twist_aims
from .rigging.twist_easing import correct_twist_easing
from .leg_ik import solve_leg_ik
from .motion import ik_switches, vmd_bone_name
from .rigging.neo_gaze import apply_gaze_feedback, bake_gaze_feedback, ensure_gaze_helper, gaze_curve_paths
from .outside_parent import apply_outside_parents
from .physics import clear_physics_clip, import_physics_clip, physics_track_name
from .rigify import clear_remap, is_rigify_armature, remap_on, retarget
from .plan import bone_mapping, vmd_bone_table
from .scale import current_scale, model_scale, studio_instance_scale
from .retime import retime_factor
from .mmdx12.studio_placement import apply_studio_placement
from .sync_state import forget_parts, rig_layout, write_parts
from .targets import target_usable
from .tempfiles import remove_file, write_temp_vmd
from .uv_morphs import prepare_uv_channels
from .visibility import apply_visibility, visibility_track_name


ALL_PARTS = ("motion", "shape")


# Logs how many PMM bones match the armature's original bone names. The first thing
# to check when a model does not move.
def diagnose_bones(armature, model, table, aliases):
    reached = [
        (aliases.get(i) or vmd_bone_name(n)) in table for i, n in enumerate(model.bone_names)
    ]
    matched = [n for n, ok in zip(model.bone_names, reached) if ok]
    unmatched = [n for n, ok in zip(model.bone_names, reached) if not ok]
    log.info(
        "armature '%s': %d/%d PMM bones reach a bone through the VMD",
        armature.name,
        len(matched),
        len(model.bone_names),
    )
    losing = [
        name for name, keys, ok in zip(model.bone_names, model.bones, reached)
        if not ok and bone_track_moves(keys)
    ]
    if losing:
        log.warning("unmatched PMM bones with motion (first 15): %s", losing[:15])
    if len(unmatched) > len(losing):
        log.info(
            "unmatched PMM bones holding only the rest pose, nothing lost (first 15): %s",
            [n for n in unmatched if n not in losing][:15],
        )
    animated = [n for n, keys in zip(model.bone_names, model.bones) if len(keys) > 1]
    log.info("bones with more than one keyframe: %d (%s)", len(animated), animated[:10])


# Every key frame of a model, bones, morphs and IK switches, to find its PMM frame span.
def model_frames(model):
    for keys in model.bones:
        for key in keys:
            yield key.frame
    for keys in model.morphs:
        for key in keys:
            yield key.frame
    for points in ik_switches(model).values():
        for frame, _state in points:
            yield frame
    if model.outside_model_ids:
        for key in model.outside_keys:
            yield key.frame


# Imports one PMM model onto its mmd_tools rig. The PMM keys go through a temp VMD
# that mmd_tools applies, then the parts it skips (shape keys, UV morphs) are filled
# in, the user's keys outside the PMM span are restored and, with clips on, results
# are moved into reusable NLA clips. parts limits the import to "motion" or "shape":
# the other part's IDs are left out of the targets, so its actions stay as they are.
# rebuild (Force Resync) also rebuilds a UV morph setup that looks unchanged.
def import_model(root, model, settings, item, parts=ALL_PARTS, rebuild=False,
                 previous_spans=None, bone_maps=None, omit_bones=()):
    if not target_usable(root):
        raise RuntimeError(
            "target '%s' has no armature or is not in the scene; reassign the model"
            % root.name
        )
    _importer_mod, model_mod, _utils_mod = mmd_tools_modules()
    rig = model_mod.Model(root)
    armature = rig.armature()
    placeholder = rig.morph_slider.placeholder()
    meshes = list(rig.meshes())
    motion = "motion" in parts
    shape = "shape" in parts
    instance_scale = studio_instance_scale(root) if model.placement else 1.0
    scale = model_scale(settings, armature, instance_scale)
    targets = [root] if motion else []
    for extra in ([armature] if motion else []) + ([placeholder] + meshes if shape else []):
        if extra is not None and extra not in targets:
            targets.append(extra)
    log.info(
        "importing '%s' into root '%s', targets: %s",
        model.name,
        root.name,
        [(o.name, o.type) for o in targets],
    )
    label = model_label(model)
    aliases = {}
    table = {}
    if motion and armature is not None:
        with phase("import_mapping", label):
            table, aliases, _ambiguous = bone_mapping(armature, model.name_addressed, bone_maps)
            diagnose_bones(armature, model, table, aliases)
    morph_map, morph_available = resolve_morph_names(root, meshes, model)
    if shape:
        report_morphs(model, morph_map, morph_available)
    frame_offset = 0
    if getattr(model, "signed_frames", False):
        tracks = ([keys for index, keys in enumerate(model.bones) if index not in omit_bones] if motion else [])
        if shape:
            tracks.extend(model.morphs)
        frame_offset = max(0, -min((keys[0].frame for keys in tracks if keys), default=0))
    with phase("vmd_build", label):
        data = build_vmd(
            model,
            morph_map,
            bones=motion,
            morphs=shape,
            aliases=None if model.name_addressed else aliases,
            omit_bones=omit_bones,
            frame_offset=frame_offset,
        )
    if shape:
        try:
            with phase("uv_morphs", label):
                prepare_uv_channels(
                    root, meshes, model, morph_map, settings.uv_morphs, rebuild
                )
        except Exception as error:
            log.error("UV morph setup failed: %s\n%s", error, traceback.format_exc())
    owners = collect_owners(targets)
    use_clips = armature is not None
    arm_track, shape_track, legacy_shape_track, _legacy_arm = clip_track_names(label)
    key_owners = [o for o in owners if hasattr(o, "key_blocks")] if use_clips else []
    primary_keys = primary_key_owner(key_owners, placeholder)
    arm_clip = (
        owned_clip(armature, item.clip, (arm_track, _legacy_arm))
        if use_clips and motion
        else None
    )
    stash = {}
    sources = {}
    if use_clips:
        for owner in ([armature] if motion else []) + key_owners:
            anim = owner.animation_data or owner.animation_data_create()
            action = anim.action
            stash[owner.as_pointer()] = (
                owner,
                action,
                action.use_fake_user if action else False,
            )
            if action is not None:
                action.use_fake_user = True
        if motion:
            sources[armature.as_pointer()] = arm_clip
        for owner in key_owners:
            found = find_bridge_clip_any(owner, (shape_track, legacy_shape_track))
            if (
                primary_keys is not None
                and owner == primary_keys
                and item.shape_clip is not None
            ):
                found = owned_clip(
                    owner, item.shape_clip, (shape_track, legacy_shape_track)
                )
            sources[owner.as_pointer()] = found
    # Two owners can end up playing one clip (a remap that hijacked a strip). Replacing a
    # clip remaps and deletes it, so only one owner may keep it as its source; the primary
    # shape owner wins and the others get a clip of their own.
    claimed = set()
    ordered = sorted(sources, key=lambda ptr: 0 if primary_keys is not None and stash[ptr][0] == primary_keys else 1)
    for ptr in ordered:
        clip = sources[ptr]
        if clip is None:
            continue
        if clip.as_pointer() in claimed:
            sources[ptr] = None
        else:
            claimed.add(clip.as_pointer())
    low, high = frame_span(model_frames(model))
    kept = []
    for owner in owners:
        part = "motion" if owner == armature else "shape" if owner in key_owners else None
        previous = previous_spans.get(part) if previous_spans else None
        start, end = low, high
        if part == "motion" and model.outside_parents and model.outside_keys:
            start = min(start, model.outside_keys[0].frame)
            end = max(end, model.outside_keys[-1].frame)
        if previous:
            start, end = min(start, previous[0]), max(end, previous[1])
        kept.extend(snapshot_outside([owner], start, end, sources if use_clips else None))
    if motion and armature is not None:
        gaze_paths = gaze_curve_paths(armature)
        if gaze_paths:
            kept = [channel for channel in kept if channel[0] != armature or channel[1] not in gaze_paths]
    log.info(
        "PMM frame span for '%s': %s-%s; keeping keys outside it on %d curve(s); motion clip=%s; shapekey clip=%s",
        model.name,
        low,
        high,
        len(kept),
        arm_clip.name if arm_clip else None,
        item.shape_clip.name if item.shape_clip else None,
    )
    plain_owners = [
        o for o in owners if not (use_clips and (o == armature or o in key_owners))
    ]
    clear_bridge_nla(plain_owners, keep=(visibility_track_name(label),))
    reset_animation(targets, keep_keys=use_clips)
    for owner in key_owners:
        owner.animation_data.action = None
    purge_actions(ACTION_PREFIX)
    # The temporary VMD has no display keys. Keep the root and all shape owners
    # in the cleanup above even when they have no channels to assign.
    bone_tracks = [keys for index, keys in enumerate(model.bones) if keys and index not in omit_bones] if motion else []
    morph_tracks = [keys for keys in model.morphs if keys] if shape else []
    assignment_targets = []
    if bone_tracks and armature is not None:
        assignment_targets.append(armature)
    if morph_tracks:
        assignment_targets.extend(
            obj for obj in targets if getattr(obj.data, "shape_keys", None) is not None
        )
    bone_keys = sum(map(len, bone_tracks))
    morph_keys = sum(map(len, morph_tracks))
    count("importer_bone_tracks", len(bone_tracks))
    count("importer_bone_keys", bone_keys)
    count("importer_morph_tracks", len(morph_tracks))
    count("importer_morph_keys", morph_keys)
    if PROFILE_DETAIL:
        log.debug("importer workload '%s': %d bone tracks/%d keys, %d morph tracks/%d keys, %d assignments",
                  label, len(bone_tracks), bone_keys, len(morph_tracks), morph_keys, len(assignment_targets))
    placed = False
    try:
        if assignment_targets:
            with phase("vmd_write", label):
                tmp_path = write_temp_vmd(data, TEMP_PREFIX)
            try:
                with phase("importer", label):
                    run_importer(
                        tmp_path,
                        scale,
                        assignment_targets,
                        ACTION_PREFIX + label,
                        False,
                        lambda _obj: table,
                    )
                    if frame_offset:
                        for owner in owners:
                            offset_active_keys(owner, -frame_offset)
            finally:
                remove_file(tmp_path)
        if shape:
            with phase("morph_keys", label):
                ensure_morph_keys(meshes, model, morph_map, root)
        if motion and armature is not None:
            try:
                with phase("rotation_grants", label):
                    fix_partial_grants(armature)
            except Exception as error:
                log.error("rotation grants failed: %s\n%s", error, traceback.format_exc())
            with phase("ik_keys", label):
                correct_ik_translation(armature, model, table, aliases, omit_bones, scale)
                correct_twist_easing(armature, model, table, aliases, omit_bones)
                install_twist_aims(armature, twist_aims(armature, model))
                apply_ik_keys(armature, model, table)
                bake_wrist_ik(armature, model, table, aliases, scale, omit_bones, low, high)
                try:
                    parent_table = vmd_bone_table
                    if model.outside_model_ids:
                        parent_table = lambda rig: bone_mapping(rig, True, bone_maps)[0]
                    apply_outside_parents(armature, model, table, settings, parent_table)
                except Exception as error:
                    log.error("outside parents failed: %s\n%s", error, traceback.format_exc())
                # A converted Rigify rig needs the solved legs too: its MMD bones have their
                # IK at influence 0, so they show the FK keys, and the controls are baked from them.
                if getattr(item, "solve_leg_ik", False):
                    try:
                        solve_leg_ik(armature, model, table, scale, omit_bones)
                    except Exception as error:
                        log.error("MMD leg IK failed: %s\n%s", error, traceback.format_exc())
                try:
                    apply_bone_morphs(armature, root, model)
                except Exception as error:
                    log.error("bone morphs failed: %s\n%s", error, traceback.format_exc())
                bake_gaze_feedback(armature, model, table, aliases, omit_bones)
        restored = restore_points(kept)
        tag_actions(plain_owners, label)
        log.info("restored %d preserved key(s) for '%s'", restored, model.name)
        if motion:
            describe_action("armature", armature)
        if use_clips:
            if motion:
                arm_ptr = armature.as_pointer()
                active_arm = stash[arm_ptr][1]
                keep_active = (
                    arm_clip is not None
                    and active_arm is not None
                    and active_arm == arm_clip
                )
                if armature.animation_data.action is None and not bone_tracks:
                    clear_empty_clip(armature, arm_clip, (arm_track, _legacy_arm), active_arm)
                    item.clip = None
                else:
                    item.clip = place_clip(
                        armature,
                        arm_clip,
                        arm_track,
                        ACTION_PREFIX + label + "_motion_clip",
                        active_arm,
                        keep_active,
                    )
            for owner in key_owners:
                ptr = owner.as_pointer()
                is_primary = primary_keys is not None and owner == primary_keys
                clip_name = (
                    ACTION_PREFIX
                    + label
                    + ("_shapekey_clip" if is_primary else "_shapekey_" + owner.name)
                )
                if owner.animation_data.action is None and not morph_tracks:
                    clear_empty_clip(owner, sources[ptr], (shape_track, legacy_shape_track), stash[ptr][1])
                    shape_result = None
                else:
                    shape_result = place_clip(
                        owner, sources[ptr], shape_track, clip_name, stash[ptr][1]
                    )
                if is_primary:
                    item.shape_clip = shape_result
            placed = True
    finally:
        release_stash(stash, restore=not placed)
    if motion and settings.use_physics_vmd and armature is not None:
        try:
            import_physics_clip(item, armature, settings, label)
        except Exception as error:
            log.error("physics clip failed: %s\n%s", error, traceback.format_exc())
    if motion and is_rigify_armature(armature):
        remap_rigify(armature, model, item, label)


# A Rigify rig made by MMD Tools Append cannot take the PMM motion on its MMD bones, as
# the Rigify controls drive them. The motion is carried over onto the controls from the
# MMD bones the plain import just keyed. Failing here leaves the plain import in place.
def remap_rigify(armature, model, item, label):
    if not remap_on(item):
        log.info("Rigify remap is off for '%s'", model.name)
        clear_remap(armature, label)
        return
    try:
        with phase("rigify", label):
            retarget(armature, model, label, item)
    except Exception as error:
        log.error("Rigify remap failed: %s\n%s", error, traceback.format_exc())


# Collects warnings logged during one model's sync so its row can show the WARN
# state.
class WarningCapture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.messages = []

    def emit(self, record):
        text = record.getMessage()
        if not text.startswith("mmd_tools reported"):
            self.messages.append(text)


# Show/hide keys for one model. Kept apart from the import so a failure here costs only
# the visibility record, and the motion that already imported keeps its own.
def sync_visibility(target, model, settings, entry):
    label = model_label(model)
    try:
        with phase("visibility", label):
            layout = rig_layout(target.target)
            apply_visibility(layout.meshes, model, label)
        write_parts(target, entry, layout, settings, label, ("visible",))
    except Exception as error:
        log.error(
            "visibility for '%s' failed: %s\n%s", target.pmm_name, error, traceback.format_exc()
        )
        forget_parts(target, ("visible",))


# Syncs one model row and records OK, WARN or ERROR on it. A failure is contained so
# the other models still sync. With a plan entry only its running parts import, and the
# row's record moves forward only once they all succeeded.
def sync_target(target, model, settings, entry=None, bone_maps=None):
    capture = WarningCapture()
    log.addHandler(capture)
    parts = entry.run_parts if entry is not None else ALL_PARTS
    imported = tuple(p for p in parts if p in ALL_PARTS)
    rebuild = entry is None or any(entry.parts[p].forced for p in imported)
    try:
        if "physics_clip" in parts:
            clear_physics_clip(find_armature(target.target), model_label(model))
        baking_gaze = entry is not None and entry.gaze_bake and "motion" in imported
        if baking_gaze:
            ensure_gaze_helper(find_armature(target.target))
        elif entry is not None and entry.gaze_feedback and ("motion" in imported or "rotation_grants" in parts):
            with phase("rotation_grants", model_label(model)):
                apply_gaze_feedback(find_armature(target.target), entry.gaze_feedback)
        if "placement" in parts:
            with phase("placement", model_label(model)):
                apply_studio_placement(target.target, model, current_scale(settings), entry.parts["placement"],
                                       retime_factor(bpy.context.scene, settings))
        if "rotation_grants" in parts:
            with phase("rotation_grants", model_label(model)):
                fix_partial_grants(find_armature(target.target))
        if "twist_aims" in parts:
            with phase("ik_keys", model_label(model)):
                armature = find_armature(target.target)
                install_twist_aims(armature, twist_aims(armature, model))
        if imported:
            previous_spans = {
                name: entry.parts[name].before[1]
                for name in imported if entry is not None and entry.parts[name].before
            }
            with phase("model", model_label(model)):
                if "motion" in imported and entry is not None and entry.saved_poses:
                    # Share the parsed source with Preview and hooks. Only the
                    # imported motion uses the static transforms of hidden bones.
                    model = copy.copy(model)
                    model.bones = list(model.bones)
                    for index, pose in entry.saved_poses.items():
                        model.bones[index] = [pose]
                import_model(
                    target.target, model, settings, target, imported, rebuild,
                    previous_spans, bone_maps, entry.omit_bones if entry is not None else (),
                )
            if entry is not None:
                layout = rig_layout(target.target)
                write_parts(target, entry, layout, settings, model_label(model), imported)
        if "early_ik" in parts or "motion" in imported or "physics_clip" in parts:
            armature = find_armature(target.target)
            if armature is not None:
                if "early_ik" in parts:
                    install_early_ik(armature, entry.parts["early_ik"].binding)
                if PHYSICS_OVERLAY in armature:
                    clip = find_bridge_clip(armature, physics_track_name(model_label(model)))
                    set_physics_overlay(armature, clip is not None)
        if "visible" in parts:
            sync_visibility(target, model, settings, entry)
    except Exception as error:
        log.error(
            "model '%s' failed: %s\n%s", target.pmm_name, error, traceback.format_exc()
        )
        forget_parts(target, imported)
        target.state = "ERROR"
        target.status_text = short_text(error)
        return False
    finally:
        log.removeHandler(capture)
    if capture.messages:
        target.state = "WARN"
        target.status_text = "%d warning(s): %s" % (
            len(capture.messages),
            short_text(capture.messages[0], 70),
        )
    else:
        target.state = "OK"
        target.status_text = ""
    return True
