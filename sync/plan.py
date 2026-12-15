import bpy
import math
import os
import types
from typing import NamedTuple
from bpy.app.translations import pgettext_n as n_

from ..common.constants import ACTION_PREFIX, IMPORT_FORMAT, STUDIO_CAMERA_PART
from ..common.scene_utils import can_edit_armature, find_armature, model_key
from ..common.timing import count, phase
from ..pmm import bone_key_moves, encode_name
from .camera import follow_table
from .camera_channels.camera_aperture import aperture_keys, artist_aperture, fstop_driver, managed_driver
from .camera_channels.camera_projection import artist_projection, bridge_projection, projection_matches
from .clips import find_bridge_clip, model_label
from .mmd_tools_link import mmd_tools_version
from .morphs import group_morph_table, resolve_morph_names
from .rigging.neo_gaze import GAZE_BAKE_TAG, find_gaze_rig, gaze_feedback, planned_gaze_bake
from .rigging.twist_easing import twist_segments, twist_tracks
from .motion import (
    bone_track_moves,
    digest_values,
    fingerprint_and_digests,
    ik_fingerprint,
    outside_fingerprint,
    outside_parent_motion,
    bone_fingerprint,
    BONE_MORPH_TRACK,
    IK_TRACK,
    OUTSIDE_TRACK,
    keys_fingerprint,
    morph_track_moves,
    pack_bone_key,
    pack_aperture_key,
    pack_camera_key,
    pack_focus_key,
    pack_light_key,
    pack_morph_key,
    pack_visibility_key,
    track_range,
    visibility_hides,
    VISIBILITY_TRACK,
    track_bone,
    vmd_bone_name,
)
from .retime import retime_factor
from .outside_parent import outside_targets
from .bone_morphs import bone_morph_fingerprint
from .rigging.arm_ik import wrist_chains, wrist_signature
from .rigging.ik_translation import translation_segments, translation_tracks
from .rigging.grants import has_partial_grants, partial_grant_state
from .ik import driven_ik_links
from .rigging.early_ik import PRE_IK_SOURCE, early_ik_branches, early_ik_needs_repair
from .physics import physics_track_name
from .rigging.pmx_visibility import bone_hidden, hidden_tracks
from .rigify import rigify_signature
from .rigs import studio_camera_rigs
from .scale import PLACEMENT_KEY, PLACEMENT_PARENT_CONSTRAINT, current_scale, model_scale, studio_instance_scale
from .setup import find_model_file
from .mmdx12.studio_focus import focus_transition_windows, screen_dimensions
from .mmdx12.studio_placement import artist_rotation, keyed_parents, placement_clip
from .mmdx12.studio_opacity import animates_opacity, opacity_current
from .sync_state import (
    compare_outputs,
    find_scene_rig,
    part_outputs,
    read_record,
    read_scene_record,
    output_sources,
    rig_layout,
    scene_outputs,
)
from .targets import match_roots, target_usable
from .rigging.twist_ik import twist_aim_needs_repair, twist_aims
from .visibility import visibility_action_name


CREATE = n_("Create")
UPDATE = n_("Update")
SKIP = n_("Skip (Unchanged)")
UNCHANGED_REASON = n_("PMM unchanged since last sync")
BLOCKED = n_("Blocked")
PART_LABELS = {
    "motion": n_("Motion"),
    "shape": n_("Shapekey"),
    "visible": n_("Visibility"),
    "placement": n_("Placement"),
    "rotation_grants": n_("Rotation grants"),
    "twist_aims": n_("Twist IK"),
    "early_ik": n_("PMX sleeve evaluation"),
    "physics_clip": n_("Baked physics"),
    "camera": n_("Camera"),
    "focus": n_("Camera focus"),
    "aperture": n_("Camera aperture"),
    "projection": n_("Camera projection"),
    STUDIO_CAMERA_PART: n_("Studio camera"),
    "light": n_("Light"),
}
SCENE_KINDS = ("camera", "light")


# One destination: a model's bones, shape keys or visibility, or the camera or light.
class PartPlan:
    def __init__(self, part):
        self.part = part
        self.operation = BLOCKED
        self.reason = ""
        self.warnings = []
        self.destination = ""
        self.exists = False
        self.fingerprint = ""
        self.settings = ""
        self.frame_range = None
        self.keys = 0
        self.tracks = {}
        self.before = None
        self.previous_source_range = None
        self.changed = None
        self.forced = False
        self.legacy_settings = ()
        self.upgrade = False
        self.binding = None

    @property
    def runs(self):
        return self.operation in (CREATE, UPDATE)


# One PMM model. Holds names, not Blender references, so a cached preview never keeps a
# pointer that an undo could free; the engine looks rows up again by key.
class PlanItem:
    def __init__(self, key, name):
        self.key = key
        self.pmm_name = name
        self.source = ""
        self.target_name = ""
        self.selected = True
        self.mapping = "unassigned"
        self.reason = ""
        self.warnings = []
        self.parts = {}
        self.bones = None
        self.morphs = None
        self.omit_bones = frozenset()
        self.saved_poses = {}
        self.repair_grants = False
        self.gaze_feedback = ()
        self.gaze_bake = False

    @property
    def run_parts(self):
        return tuple(name for name, part in self.parts.items() if part.runs)

    @property
    def operation(self):
        if not self.parts:
            return BLOCKED if self.reason else SKIP
        operations = [part.operation for part in self.parts.values()]
        for wanted in (CREATE, UPDATE, BLOCKED):
            if wanted in operations:
                return wanted
        return SKIP


class SyncPlan:
    def __init__(self):
        self.items = []
        self.notes = []
        self.factor = 1.0
        self.source = ""
        self.scene = {}


# Target for a PMM row: the assigned one when usable, else what refresh_targets will
# auto-match. Read-only, so the preview agrees with a sync that has not assigned it yet.
def resolve_target(model, row, scene):
    root = row.target if row is not None else None
    if root is not None and target_usable(root, scene):
        return root, "assigned"
    tier = match_roots(model, scene)
    if not tier:
        return None, "unassigned"
    return tier[0], "ambiguous" if len(tier) > 1 else "auto"


# Original bone name to pose bone, the same key mmd_tools' makePmxBoneMap uses.
def bone_name_table(armature):
    table = {}
    for bone in armature.pose.bones:
        if bone.get(GAZE_BAKE_TAG) or bone.get(PRE_IK_SOURCE):
            continue
        mmd_bone = getattr(bone, "mmd_bone", None)
        name = mmd_bone.name_j if mmd_bone is not None else ""
        table[name or bone.get("mmd_bone_name_j", bone.get("name_j", bone.name))] = bone
    return table


# The PMX name of a bone whose name another bone already had: mmd_tools keeps it
# unique as name_j "左腕親1.001", but the PMM still calls both bones "左腕親1".
def shared_name(name, names):
    stem, dot, digits = name.rpartition(".")
    if dot and digits.isdigit() and stem in names:
        return stem
    return None


# True when two bones of the armature share a PMX name (see shared_name).
def repeats_bone_names(armature):
    if armature is None:
        return False
    names = set()
    for bone in armature.pose.bones:
        mmd_bone = getattr(bone, "mmd_bone", None)
        if mmd_bone is not None and mmd_bone.name_j:
            names.add(mmd_bone.name_j)
    return any(shared_name(name, names) for name in names)


# The name a bone's track carries in the VMD when its own cannot single it out: over 15
# bytes, or shared with another bone (NEO rigs repeat 左腕+, 左腕親1 and the like on
# separate chains, and the PMM keys them apart by index). It is the start of the name
# and the bone's PMX index, so the bones stay apart and the PMM's own cut name (which
# can end in half a character) is never what is matched.
def bone_aliases(armature):
    named = []
    for bone in armature.pose.bones:
        mmd_bone = getattr(bone, "mmd_bone", None)
        name = mmd_bone.name_j if mmd_bone is not None else ""
        index = getattr(mmd_bone, "bone_id", -1) if mmd_bone is not None else -1
        if not name or index < 0:
            continue
        named.append((name, index))
    return aliases_for_names(named)


def aliases_for_names(named):
    found = {}
    names = {name for name, _index in named}
    counts = {}
    pmx_names = []
    for name, index in named:
        name = shared_name(name, names) or name
        pmx_names.append((name, index))
        counts[name] = counts.get(name, 0) + 1
    for name, index in pmx_names:
        if counts[name] < 2 and len(name.encode("cp932", "replace")) <= 15:
            continue
        suffix = "~%d" % index
        stem = encode_name(name, 15 - len(suffix)).rstrip(b"\x00")
        found[index] = stem.decode("cp932", "replace") + suffix
    return found


# bone_name_table plus, for each bone whose name a VMD cannot hold whole (over 15 bytes,
# or characters cp932 lacks), the name the VMD carries instead, when no other bone
# carries the same one. The importer looks VMD names up in this table, so those bones
# get their motion; MMD itself keys bones by index and never loses them.
def vmd_bone_table(armature, aliases=None):
    if aliases is None:
        return bone_mapping(armature)[0]
    table = bone_name_table(armature)
    if aliases:
        by_id = {getattr(b.mmd_bone, "bone_id", -1): b for b in armature.pose.bones if getattr(b, "mmd_bone", None) is not None}
        for index, alias in aliases.items():
            table[alias] = by_id[index]
    return add_carried_names(table)


def add_carried_names(table):
    carried = {}
    for name, bone in table.items():
        short = vmd_bone_name(name)
        if short != name:
            carried.setdefault(short, []).append(bone)
    for short, bones in carried.items():
        if short not in table and len(bones) == 1:
            table[short] = bones[0]
    return table


def named_motion_table(armature):
    table, _aliases, ambiguous = bone_mapping(armature, name_addressed=True)
    return table, ambiguous


def name_addressed_table(names):
    repeated = {stem for name in names if (stem := shared_name(name, names))}
    ambiguous = repeated | {vmd_bone_name(stem) for stem in repeated}
    carried = {}
    for name, bone in names.items():
        short = vmd_bone_name(name)
        if short in carried:
            ambiguous.add(short)
        carried[short] = bone
    table = {name: bone for name, bone in (names | carried).items() if name not in ambiguous}
    return table, ambiguous


class BoneIdentity(NamedTuple):
    blender_name: str
    pointer: int
    pmx_name: str
    match_name: str
    index: int


def bone_mapping(armature, name_addressed=False, cache=None):
    bones = [bone for bone in armature.pose.bones if not (bone.get(GAZE_BAKE_TAG) or bone.get(PRE_IK_SOURCE))]
    inputs = []
    for bone in bones:
        metadata = getattr(bone, "mmd_bone", None)
        pmx_name = metadata.name_j if metadata is not None else ""
        original_name = pmx_name or bone.get("mmd_bone_name_j", bone.get("name_j", bone.name))
        index = getattr(metadata, "bone_id", -1)
        inputs.append(BoneIdentity(bone.name, bone.as_pointer(), pmx_name, original_name, index))
    key = armature.session_uid, armature.data.session_uid, name_addressed
    previous = cache.get(key) if cache is not None else None
    if previous is not None and previous[0] == inputs:
        count("bone_mapping_reused")
        return previous[1]

    count("bone_mapping_built")
    names = {row.match_name: bone for row, bone in zip(inputs, bones)}
    if name_addressed:
        table, ambiguous = name_addressed_table(names)
        mapping = table, {}, ambiguous
    else:
        aliases = aliases_for_names([(row.pmx_name, row.index) for row in inputs if row.pmx_name and row.index >= 0])
        if aliases:
            by_index = {row.index: bone for row, bone in zip(inputs, bones)}
            names.update((alias, by_index[index]) for index, alias in aliases.items())
        mapping = add_carried_names(names), aliases, set()
    if cache is not None:
        cache[key] = inputs, mapping
    return mapping


# Which source tracks reach the rig, given vmd_bone_table. 'cut' are names longer than a
# VMD can carry that another bone shares the carried name with: they exist on the rig
# but the importer cannot tell them apart. 'hidden' reflects the Blender viewport.
def map_bones(model, table, aliases):
    report = types.SimpleNamespace(
        tracks=len(model.bones),
        matched=0,
        renamed=0,
        missing=[],
        cut=[],
        losing=[],
        hidden=[],
        animated=0,
        animated_matched=0,
        mappable_keys=0,
        lost_keys=0,
    )
    for index, (name, keys) in enumerate(zip(model.bone_names, model.bones)):
        moves = bone_track_moves(keys)
        report.animated += 1 if moves else 0
        lookup = aliases.get(index) or vmd_bone_name(name)
        if lookup in table:
            report.matched += 1
            report.renamed += 1 if lookup != name else 0
            report.animated_matched += 1 if moves else 0
            report.mappable_keys += len(keys)
            if moves and bone_hidden(table[lookup]):
                report.hidden.append(name)
            continue
        (report.cut if name in table else report.missing).append(name)
        moving = sum(1 for k in keys if bone_key_moves(k))
        report.lost_keys += moving
        if moving:
            report.losing.append(name)
    return report


def map_morphs(model, resolved):
    report = types.SimpleNamespace(
        tracks=len(model.morphs),
        exact=0,
        remapped=[],
        missing=[],
        animated=0,
        animated_matched=0,
        mappable_keys=0,
        lost_keys=0,
    )
    for name, keys in zip(model.morph_names, model.morphs):
        moves = morph_track_moves(keys)
        report.animated += 1 if moves else 0
        target = resolved.get(name)
        if target is None:
            if moves:
                report.missing.append(name)
                report.lost_keys += len(keys)
            continue
        report.exact += 1 if target == name else 0
        if target != name:
            report.remapped.append((name, target))
        report.animated_matched += 1 if moves else 0
        report.mappable_keys += len(keys)
    return report


# What a baked physics VMD contributes to the import. None when off or unset.
def physics_state(row, settings):
    if not settings.use_physics_vmd or not row or not row.physics_vmd:
        return None
    path = bpy.path.abspath(row.physics_vmd)
    try:
        stat = os.stat(path)
    except OSError:
        return (row.physics_vmd, "missing")
    return (row.physics_vmd, stat.st_size, stat.st_mtime_ns)


# Add-on versions that saved records with their own version (and mmd_tools') in the
# settings hash, before IMPORT_FORMAT. A record that still matches under that rule is
# current, so updating the add-on or mmd_tools alone neither re-imports nor blocks.
LEGACY_VERSIONS = ((0, 4, 0), (0, 5, 0))


# Everything besides the PMM keys that shapes a part's action. A change here means the
# existing output no longer matches what a sync would produce. Returns the hash and the
# hashes a pre-IMPORT_FORMAT record would hold for the same import.
def part_settings(part, scene, settings, root, signature, row, instance_scale=1.0, has_grants=None, solved_legs=False,
                  *, armature=None, base_scale=None):
    retime = round(retime_factor(scene, settings), 6)
    if part == "visible":
        current = digest_values("format", IMPORT_FORMAT, part, retime, root.name, signature)
        legacy = [digest_values(v, retime, root.name, signature) for v in LEGACY_VERSIONS]
        return current, tuple(legacy)
    if armature is None:
        armature = find_armature(root)
    scale = round(model_scale(settings, armature, instance_scale, base_scale=base_scale), 6)
    # The removed Update Frame Range option, as records hashed it; always off now.
    frame_range = False
    physics = physics_state(row, settings) if part == "motion" else None
    extra = physics if part == "motion" else bool(settings.uv_morphs)
    remap = rigify_signature(armature, row, solved_legs) if part == "motion" else None
    if remap is not None:
        extra = (physics, remap)
    # Added only when on, so records of syncs made without it stay valid.
    if part == "motion" and getattr(row, "solve_leg_ik", False):
        extra = (extra, "mmd_leg_ik_v7")
    # Rigs that repeat bone names have imported differently since their tracks got index
    # aliases, so their older records no longer match; others' records stay valid.
    if part == "motion" and repeats_bone_names(armature):
        extra = (extra, "shared_names")
    # Likewise rigs with partial rotation grants, since those became MMD slerps.
    if part == "motion":
        if has_grants is None:
            has_grants = has_partial_grants(armature)
        if has_grants:
            extra = (extra, "grant_slerp")
    current = digest_values(
        "format", IMPORT_FORMAT, part, retime, scale, frame_range, root.name, extra, signature
    )
    legacy = []
    mmd = mmd_tools_version()
    for version in LEGACY_VERSIONS:
        # True is the removed NLA Clips option and "CURVE" the removed Interpolation
        # Layout option, as the old records hashed them.
        common = (version, mmd, retime, scale, True, frame_range, root.name)
        if part == "motion":
            legacy.append(digest_values(common, "CURVE", physics, signature))
        else:
            legacy.append(digest_values(common, extra, signature))
    return current, tuple(legacy)


# Action name shown in the preview, and whether it already exists.
def describe_destination(part, entries, label):
    names = list(dict.fromkeys(e["action"] for e in entries if e["action"]))
    if names:
        extra = " (+%d)" % (len(names) - 1) if len(names) > 1 else ""
        return names[0] + extra, True
    if part == "visible":
        return visibility_action_name(label), False
    suffix = "_motion_clip" if part == "motion" else "_shapekey_clip"
    return ACTION_PREFIX + label + suffix, False


# The decision table. An edit in Blender is never replaced because of a mere settings
# or version change; new PMM keys or an explicit selection are what authorize it.
# Without check_edits (a sync, not the preview) actions are hashed only where the
# answer changes what runs: settings changed while the PMM did not.
def decide(
    plan, record_part, record_note, current, source_changed, use_clips, changed_text="PMM motion changed", check_edits=True
):
    verb = UPDATE if plan.exists else CREATE
    if record_part is None:
        plan.operation = verb
        plan.reason = record_note
        return
    stored = record_part.get("settings")
    settings_changed = stored != plan.settings
    if settings_changed and stored in plan.legacy_settings:
        settings_changed = False
        plan.upgrade = True
    state, detail = compare_outputs(
        record_part["outputs"], current, use_clips, check_edits or (settings_changed and not source_changed)
    )
    if state == "missing":
        plan.operation = verb
        plan.reason = "Output '%s' is gone" % detail
    elif state == "switched":
        plan.operation = verb
        plan.reason = "Selected action changed to '%s'" % detail
    elif source_changed:
        plan.operation = UPDATE
        plan.reason = changed_text
        if state == "edited":
            plan.warnings.append(
                "'%s' was edited in Blender; keys inside the PMM span will be replaced" % detail
            )
    elif settings_changed and state == "edited":
        plan.operation = BLOCKED
        plan.reason = "Settings or rig changed, but '%s' was edited in Blender; use Force Resync in the PMM Motion Inspector to replace it" % detail
    elif settings_changed:
        plan.operation = UPDATE
        plan.reason = "Import settings or rig changed"
    elif state == "edited":
        plan.operation = SKIP
        plan.reason = "Your edits to '%s' are kept" % detail
    else:
        plan.operation = SKIP
        plan.reason = UNCHANGED_REASON


# Track names that differ from the last sync, or None for a record from before tracks
# were saved.
def changed_tracks(saved, current):
    if saved is None:
        return None
    names = [n for n, digest in current.items() if saved.get(n) != digest]
    return names + [n for n in saved if n not in current]


# (track names, tracks, key packer) a part is built from.
def part_source(part, model):
    if part == "motion":
        return model.bone_names, model.bones, pack_bone_key
    if part == "shape":
        return model.morph_names, model.morphs, pack_morph_key
    return [VISIBILITY_TRACK], [model.visibility], pack_visibility_key


CHANGED_TEXT = {
    "motion": "PMM motion changed",
    "shape": "PMM motion changed",
    "visible": "PMM show/hide keys changed",
}


# Plans one part of a mapped model. Every part lives on NLA tracks, so outputs are
# compared as clips.
def plan_part(part, item, model, row, root, layout, scene, settings, signature, record, force,
              check_edits=True, parent_motion=None, memo=None, has_grants=None, *, base_scale=None):
    label = model_label(model)
    plan = PartPlan(part)
    names, tracks, pack = part_source(part, model)
    with phase("fingerprint", label):
        if part == "motion":
            plan.fingerprint, digests = bone_fingerprint(model, memo)
            plan.tracks = dict(digests)
            if item.saved_poses:
                for index, key in item.saved_poses.items():
                    plan.tracks[model.bone_names[index]] = digest_values(key.location, key.rotation)[:8]
        else:
            plan.fingerprint, plan.tracks = fingerprint_and_digests(names, tracks, pack)
        ik = ik_fingerprint(model) if part == "motion" else ""
        if ik:
            plan.fingerprint = digest_values(plan.fingerprint, ik)
            plan.tracks[IK_TRACK] = ik[:8]
            if getattr(row, "solve_leg_ik", False):
                signature = digest_values(signature, "leg_ik_switch_holds")
        outside = outside_fingerprint(model) if part == "motion" else ""
        if outside:
            outside = digest_values(outside, outside_targets(model, settings))
            moved = parent_motion() if parent_motion is not None else ""
            if moved:
                outside = digest_values(outside, moved)
            plan.fingerprint = digest_values(plan.fingerprint, outside)
            plan.tracks[OUTSIDE_TRACK] = outside[:8]
        # Bone morphs are baked into the bones' keys, so their weights belong to the motion.
        morphs = bone_morph_fingerprint(root, model) if part == "motion" else ""
        if morphs:
            plan.fingerprint = digest_values(plan.fingerprint, morphs)
            plan.tracks[BONE_MORPH_TRACK] = morphs[:8]
    source_fingerprint = plan.fingerprint
    if part == "motion" and item.saved_poses:
        plan.fingerprint = digest_values(source_fingerprint, sorted(item.saved_poses.items()))
        signature = digest_values(signature, "saved_hidden_poses")
    span_tracks = (*tracks, model.outside_keys) if outside or (part == "motion" and model.outside_model_ids) else tracks
    plan.frame_range = track_range(span_tracks)
    plan.keys = sum(len(k) for k in tracks)
    instance_scale = studio_instance_scale(root) if getattr(model, "placement", None) else 1.0
    plan.settings, plan.legacy_settings = part_settings(
        part, scene, settings, root, signature, row, instance_scale, has_grants,
        bool(getattr(row, "solve_leg_ik", False) and model.constraints),
        armature=layout.armature, base_scale=base_scale,
    )
    current = part_outputs(row, layout, part, label, not check_edits) if row is not None else []
    plan.destination, plan.exists = describe_destination(part, current, label)
    saved = None
    note = "Not synced yet"
    if record is not None:
        if record.get("source") != item.source:
            note = "PMM file changed"
        elif record.get("target") != item.target_name:
            note = "Target changed"
        else:
            saved = record.get("parts", {}).get(part)
    if saved is not None:
        plan.before = (saved.get("keys"), saved.get("range"))
        plan.changed = changed_tracks(saved.get("tracks"), plan.tracks)
    if force:
        plan.operation = UPDATE if plan.exists else CREATE
        plan.reason = "Force Resync"
        plan.forced = True
        return plan
    # An older record may know every source key but predate saved-pose import.
    # Migrate it as a settings change so an artist-edited clip stays protected.
    changed = saved is not None and saved.get("fingerprint") not in (source_fingerprint, plan.fingerprint)
    decide(plan, saved, note, current, changed, True, CHANGED_TEXT[part], check_edits)
    if part == "visible" and plan.runs and not visibility_hides(model.visibility):
        plan.reason = "PMM no longer hides the model; its NineSync visibility keys will be removed"
    return plan


def hidden_playback(model, root, armature, table, aliases, settings):
    match_pmm = getattr(settings, "nanoem_match_pmm_visibility", False) and model.source_id.startswith("nanoem:")
    if (model.name_addressed and not match_pmm) or not model.path.lower().endswith(".pmx"):
        return frozenset(), {}
    path = find_model_file(model, bpy.path.abspath(settings.filepath))
    omitted = hidden_tracks(model, root, path, match_pmm=match_pmm)
    if omitted and model.constraints:
        controls = {
            bone.name for index in model.constraints
            if 0 <= index < len(model.bone_names)
            and (bone := track_bone(table, index, model.bone_names[index], aliases)) is not None
        }
        links = driven_ik_links(armature, controls)
        # Hidden IK links can still carry FK keys, even with the IK switch off.
        omitted = (index for index in omitted
                   if track_bone(table, index, model.bone_names[index], aliases) not in links)
    hidden = frozenset(omitted)
    poses = {i: model.saved_bone_poses[i] for i in hidden if i in model.saved_bone_poses}
    return hidden.difference(poses), poses


# Plans one PMM model into an item. Reads the rig and the record; writes nothing.
# parent_motion, when given, returns the hash of the motion of the other models this one
# is bound to; it is called only for a mapped model whose motion is planned. memo holds
# the plan's bone fingerprints (motion.bone_fingerprint).
def plan_model(model, row, scene, settings, source, force, check_edits=True,
               parent_motion=None, memo=None, studio_targets=None, bone_maps=None, *, base_scale=None):
    key = model_key(model)
    item = PlanItem(key, model.name or model.name_en or key)
    item.source = source
    item.selected = row.enabled if row is not None else True
    root, item.mapping = resolve_target(model, row, scene)
    if root is None:
        item.reason = "No target assigned"
        item.warnings.append("No mmd_tools model matches; assign a target")
        return item
    item.target_name = root.name
    if item.mapping == "ambiguous":
        item.warnings.append("Several models match '%s'; check the target" % item.pmm_name)
    layout = rig_layout(root)
    if layout is None:
        item.reason = "Target has no armature"
        return item
    with phase("mapping", item.pmm_name):
        table, aliases, ambiguous = bone_mapping(layout.armature, model.name_addressed, bone_maps)
        if ambiguous:
            lost = sorted({name for name in model.bone_names if vmd_bone_name(name) in ambiguous})
            if lost:
                item.warnings.append("VMD tracks match multiple target bones: %s" % ", ".join(lost))
        resolved = resolve_morph_names(root, layout.meshes, model)[0]
        item.bones = map_bones(model, table, aliases)
        item.morphs = map_morphs(model, resolved)
    if item.bones.lost_keys:
        item.warnings.append(
            "%d moving key(s) on bones the target lacks will be omitted" % item.bones.lost_keys
        )
    if item.morphs.missing:
        item.warnings.append(
            "%d animated morph(s) have no match on the target" % len(item.morphs.missing)
        )
    if not item.selected:
        return item
    if not settings.use_physics_vmd or row is None or not row.physics_vmd:
        track = physics_track_name(model_label(model))
        clip = find_bridge_clip(layout.armature, track)
        if clip is not None:
            physics = item.parts["physics_clip"] = PartPlan("physics_clip")
            physics.operation = UPDATE
            physics.destination = clip.name
            physics.reason = "Remove the baked physics clip because physics VMD is off or unset"
    item.omit_bones, item.saved_poses = hidden_playback(model, root, layout.armature, table, aliases, settings)
    if getattr(model, "placement", None) is not None:
        item.parts["placement"] = plan_studio_placement(
            model, root, settings, source, force, studio_targets, retime_factor(scene, settings), layout.meshes
        )
    record = read_record(row) if row is not None else None
    bone_signature = digest_values(layout.armature.name, sorted(table))
    wrist_bake = wrist_signature(wrist_chains(layout.armature, model, table, aliases))
    if wrist_bake:
        bone_signature = digest_values(bone_signature, "armikplus_wrist_ik_v2", wrist_bake)
    translation_controls = sorted({
        bone.name for bone, _, keys in translation_tracks(model, table, aliases, item.omit_bones)
        if next(translation_segments(keys), None) is not None
    })
    if translation_controls:
        bone_signature = digest_values(bone_signature, "ik_source_translation", translation_controls)
    eased_twists = sorted(
        bone.name for bone, keys in twist_tracks(model, table, aliases, item.omit_bones | item.saved_poses.keys())
        if next(twist_segments(keys), None) is not None
    )
    if eased_twists:
        bone_signature = digest_values(bone_signature, "pmx_twist_easing", eased_twists)
    aims = twist_aims(layout.armature, model)
    keyed_aims = tuple(aim.goal.name for aim in aims if aim.keyed)
    if keyed_aims:
        # Old actions contain switches for the original IK only.
        bone_signature = digest_values(bone_signature, "nuthouse_twist_aim", keyed_aims)
    if item.omit_bones:
        bone_signature = digest_values(bone_signature, "pmx_visibility", sorted(item.omit_bones))
    groups = sorted(
        (name, tuple((o.morph_type, o.name, round(o.factor, 6)) for o in group.data))
        for name, group in group_morph_table(root).items()
    )
    morph_signature = digest_values(sorted(resolved.items()), groups)
    saved_parts = record.get("parts", {}) if (
        record is not None and record.get("source") == source and record.get("target") == root.name
    ) else {}
    has_motion = getattr(model, "has_motion_sidecar", False)
    has_bones = bool(model.bones)
    if getattr(model, "name_addressed", False):
        has_bones = any(model.bones) or bool(model.ik_keys) or bool(model.outside_model_ids)
    if has_bones or (has_motion and "motion" in saved_parts):
        with phase("rotation_grant_check", item.pmm_name):
            has_grants, repair_grants = partial_grant_state(layout.armature)
            gaze = find_gaze_rig(layout.armature, model, table, aliases)
            if gaze is not None:
                item.gaze_bake = planned_gaze_bake(layout.armature, gaze, model) is not None
                item.gaze_feedback = gaze_feedback(layout.armature, gaze, model, item.gaze_bake)
                if item.gaze_bake:
                    bone_signature = digest_values(bone_signature, "neo_gaze_roll", model.gaze_source)
        item.repair_grants = repair_grants
        motion = item.parts["motion"] = plan_part(
            "motion", item, model, row, root, layout, scene, settings, bone_signature,
            record, force, check_edits, parent_motion, memo, has_grants, base_scale=base_scale,
        )
        if item.omit_bones:
            motion.warnings.append(
                "PMM playback skips %d moving track(s) hidden in the source PMX."
                % len(item.omit_bones)
            )
        if (repair_grants or item.gaze_feedback) and motion.operation == SKIP:
            repair = PartPlan("rotation_grants")
            repair.operation = UPDATE
            repair.destination = layout.armature.name
            repair.reason = ("Update feedback into the NEO gaze solver" if item.gaze_feedback
                             else "Repair partial rotation grants on the rig")
            item.parts["rotation_grants"] = repair
        if motion.operation == SKIP and any(map(twist_aim_needs_repair, aims)):
            repair = PartPlan("twist_aims")
            repair.operation = UPDATE
            repair.destination = layout.armature.name
            repair.reason = "Repair the one-link arm twist constraints"
            item.parts["twist_aims"] = repair
        armature = layout.armature
        mmd_root = getattr(root, "mmd_root", None)
        if isinstance(armature, bpy.types.Object) and not getattr(mmd_root, "is_built", True):
            branches = early_ik_branches(armature, model)
            if early_ik_needs_repair(armature, branches) and can_edit_armature(armature):
                repair = PartPlan("early_ik")
                repair.operation = UPDATE
                repair.destination = armature.name
                repair.reason = "Preserve sleeve poses evaluated before the auxiliary arm IK"
                repair.binding = branches
                item.parts["early_ik"] = repair
    if layout.meshes and (model.morphs or (has_motion and "shape" in saved_parts)):
        item.parts["shape"] = plan_part(
            "shape", item, model, row, root, layout, scene, settings, morph_signature, record, force, check_edits,
            base_scale=base_scale,
        )
    if settings.sync_visibility and (model.visibility or not getattr(model, "source_id", "")):
        plan_visibility(item, model, row, root, layout, scene, settings, record, force, check_edits)
    elif not settings.sync_visibility:
        hidden = next((key for key in model.visibility if not key.visible), None)
        if hidden is not None:
            item.warnings.append(
                "The source hides this model at frame %d. Enable Sync Model Visibility to import its show and hide keys."
                % hidden.frame
            )
    if "motion" in item.parts and row is not None and settings.use_physics_vmd and row.physics_vmd:
        if not os.path.isfile(bpy.path.abspath(row.physics_vmd)):
            item.parts["motion"].warnings.append("Baked physics VMD not found")
    return item


def placement_parents(model):
    return tuple(key.parent for key in model.placement_keys) if model.placement_keys else (model.placement_parent,)


def placement_binding(model, root, binding, studio_targets):
    if binding is None:
        return None
    slot, source_bone = binding
    # Blender evaluates all constraint targets as dependencies, even at zero influence.
    visited, active, pending = set(), {model.index}, [(slot, False)]
    while pending:
        ancestor, exiting = pending.pop()
        if exiting:
            active.remove(ancestor)
            visited.add(ancestor)
            continue
        if ancestor in active:
            raise ValueError("Studio prop parent forms a cycle")
        if ancestor in visited:
            continue
        active.add(ancestor)
        pending.append((ancestor, True))
        model_at_slot, _target = studio_targets.get(ancestor, (None, None))
        if model_at_slot is not None:
            pending.extend((p[0], False) for p in placement_parents(model_at_slot) if p is not None)
    _parent_model, parent = studio_targets.get(slot, (None, None))
    if parent is None or not target_usable(parent):
        raise ValueError("Studio prop parent slot %d has no usable target" % slot)
    bone_name = ""
    if source_bone:
        parent = find_armature(parent)
        names = bone_name_table(parent)
        bone = names.get(source_bone)
        if bone is None:
            raise ValueError("Studio prop parent bone '%s' is missing" % source_bone)
        if any(shared_name(name, names) == source_bone for name in names):
            raise ValueError("Studio prop parent bone '%s' is ambiguous" % source_bone)
        bone_name = bone.name
    if parent == root or parent in root.children_recursive:
        raise ValueError("Studio prop parent uses the prop's own rig")
    return parent.name, bone_name


def active_placement_binding(constraint):
    if constraint is None or constraint.type != "CHILD_OF" or constraint.mute or constraint.target is None:
        return None
    return constraint.target.name, constraint.subtarget


def plan_studio_placement(model, root, settings, source, force, studio_targets, factor=1.0, meshes=()):
    part = PartPlan("placement")
    part.destination = root.name
    previous = root.get(PLACEMENT_KEY)
    part.exists = previous is not None
    parents = placement_parents(model)
    try:
        resolved = {p: placement_binding(model, root, p, studio_targets or {})
                    for p in dict.fromkeys(parents) if settings.sync_model_constraints}
    except ValueError as error:
        part.reason = str(error)
        return part
    bindings = tuple(resolved.get(p) for p in parents)
    static = root.constraints.get(PLACEMENT_PARENT_CONSTRAINT)
    animated = keyed_parents(root)
    clip = placement_clip(root)
    scale = round(current_scale(settings), 6)
    if model.placement_keys:
        if artist_rotation(root):
            part.reason = "Studio keyed placement would replace artist rotation channels"
            return part
        part.binding = bindings
        part.frame_range = (model.placement_keys[0].frame, model.placement_keys[-1].frame)
        part.keys = len(model.placement_keys)
        part.fingerprint = digest_values(source, model.source_id, model.placement_keys, bindings, scale, factor)
        expected = tuple(dict.fromkeys(p for p in bindings if p is not None))
        intact = (clip is not None and root.rotation_mode == "QUATERNION" and static is None
                  and tuple(active_placement_binding(c) for c in animated) == expected)
    else:
        part.binding = bindings[0]
        part.fingerprint = digest_values(source, model.source_id, model.placement,
                                         model.placement_parent, part.binding, scale)
        intact = clip is None and not animated and (
            static is None if part.binding is None
            else active_placement_binding(static) == part.binding and static.influence == 1.0)
    if force or part.fingerprint != previous or not intact or not opacity_current(
        root, meshes, animates_opacity(model.placement_keys)
    ):
        part.operation = UPDATE if part.exists else CREATE
        part.reason = "Force Resync" if force else "Source placement or attachment changed"
    else:
        part.operation = SKIP
        part.reason = "Placement unchanged"
    return part


# The visibility part: planned while the PMM hides the model, or while NineSync keys from
# an earlier sync are still on the meshes and have to go. A model the PMM never hides
# and that has no such keys needs nothing.
def plan_visibility(item, model, row, root, layout, scene, settings, record, force, check_edits=True):
    label = model_label(model)
    owned = row is not None and bool(part_outputs(row, layout, "visible", label, True))
    if not visibility_hides(model.visibility) and not owned:
        return
    if not layout.meshes:
        item.warnings.append("PMM hides '%s', but the target has no meshes to hide" % item.pmm_name)
        return
    signature = digest_values(sorted(m.name for m in layout.meshes))
    item.parts["visible"] = plan_part(
        "visible", item, model, row, root, layout, scene, settings, signature, record, force, check_edits
    )


# Everything besides the keys that shapes the camera or light output, plus warnings
# that belong in the preview. Camera follow targets count, so reassigning a followed
# model updates the camera and nothing else. Returns (hash, legacy hashes as in
# part_settings, warnings).
def scene_settings(kind, scene, settings, project):
    retime = round(retime_factor(scene, settings), 6)
    scale = round(current_scale(settings), 6)
    if kind == "focus":
        keys = project.focus_keys or ()
        legacy_windows = {legacy for _, _, legacy in focus_transition_windows(keys)}
        if False in legacy_windows:
            detail = "dynamic_pull_subframes"
        elif legacy_windows:
            detail = "manual_target_subframes"
        else:
            detail = "manual_distance"
        depth = ("raster_texture_alpha",) if any(key.mode != "manual" for key in keys) else ()
        return digest_values("format", IMPORT_FORMAT, kind, detail, retime, scale, *depth), (), []
    if kind == "aperture":
        rig = find_scene_rig(scene, "camera")
        conflict = rig is not None and artist_aperture(rig[1].data)
        warnings = ["Artist camera aperture animation takes precedence over Studio aperture scale"] if conflict else []
        return digest_values("format", IMPORT_FORMAT, kind, retime, conflict), (), warnings
    if kind == STUDIO_CAMERA_PART:
        return digest_values("format", IMPORT_FORMAT, kind, retime, scale), (), []
    if kind == "light":
        current = digest_values("format", IMPORT_FORMAT, kind, retime, scale)
        legacy = [digest_values((v, retime, scale)) for v in LEGACY_VERSIONS]
        return current, tuple(legacy), []
    table, problems = follow_table(project, settings)
    follows = sorted(
        (pair, None if found is None else (found[0].name, found[1]))
        for pair, found in table.items()
    )
    options = (bool(settings.follow_camera), bool(settings.follow_rotation), follows)
    current = digest_values("format", IMPORT_FORMAT, kind, retime, scale, options)
    mmd = mmd_tools_version()
    legacy = [digest_values((v, retime, scale), (mmd,) + options) for v in LEGACY_VERSIONS]
    return current, tuple(legacy), problems


SCENE_SOURCES = {
    "camera": ("camera_keys", pack_camera_key, "sync_camera", ACTION_PREFIX + "Scene"),
    "light": ("light_keys", pack_light_key, "sync_light", ACTION_PREFIX + "Light"),
    "focus": ("focus_keys", pack_focus_key, "sync_camera", PART_LABELS["focus"]),
    "aperture": ("focus_keys", pack_aperture_key, "sync_camera", PART_LABELS["aperture"]),
}


# Plans the camera or the light on its own, with the decision table of a model part:
# a camera edit leaves the light alone and the other way round.
def plan_scene_part(kind, scene, project, settings, record, record_note, force, check_edits=True, focus_inputs=None):
    attribute, pack, toggle, default_name = SCENE_SOURCES[kind]
    plan = PartPlan(kind)
    current = scene_outputs(scene, kind, not check_edits)
    names = list(dict.fromkeys(e["action"] for e in current))
    plan.exists = bool(names)
    plan.destination = default_name
    if names:
        plan.destination = names[0] + (" (+%d)" % (len(names) - 1) if len(names) > 1 else "")
    if project.scene_error:
        plan.reason = "Camera and light could not be read: %s" % project.scene_error
        return plan
    keys = aperture_keys(project) if kind == "aperture" else getattr(project, attribute)
    if not getattr(settings, toggle):
        plan.operation = SKIP
        plan.reason = "%s sync is off" % PART_LABELS[kind]
        return plan
    if not keys and (kind not in {"focus", "aperture"} or keys is None or not plan.exists):
        plan.operation = SKIP
        plan.reason = "No %s keys in the PMM" % kind
        return plan
    plan.fingerprint = keys_fingerprint(keys, pack)
    plan.keys = len(keys)
    plan.frame_range = track_range([keys])
    plan.settings, plan.legacy_settings, problems = scene_settings(kind, scene, settings, project)
    plan.warnings.extend(problems)
    if focus_inputs is not None:
        plan.frame_range, dependencies = focus_inputs
        plan.fingerprint = digest_values(plan.fingerprint, dependencies)
    saved = record.get("parts", {}).get(kind) if record is not None else None
    if saved is not None:
        plan.before = (saved.get("keys"), saved.get("range"))
    if force:
        plan.operation = UPDATE if plan.exists else CREATE
        plan.reason = "Force Resync"
        return plan
    changed = saved is not None and saved.get("fingerprint") != plan.fingerprint
    decide(plan, saved, record_note, current, changed, False, "PMM %s keys changed" % kind, check_edits)
    if kind == "aperture" and keys and plan.operation == SKIP:
        rig = find_scene_rig(scene, "camera")
        if rig is not None:
            owner = rig[1].data
            if not artist_aperture(owner) and not managed_driver(owner, fstop_driver(owner)):
                plan.operation = UPDATE
                plan.reason = "Studio aperture driver is missing"
    return plan


def plan_extra_cameras(scene, project, settings, record, note, force, check_edits):
    cameras = getattr(project, "extra_cameras", None)
    if cameras is None or not settings.sync_camera or project.scene_error:
        return {}
    rigs = studio_camera_rigs(scene)
    incoming = {camera.uid: camera for camera in cameras}
    result = {}
    for uid in sorted(incoming.keys() | rigs.keys()):
        camera = incoming.get(uid)
        keys = camera.keys if camera else []
        name = "%s:%d" % (STUDIO_CAMERA_PART, uid)
        saved = record.get("parts", {}).get(name) if record else None
        if not keys and not (saved and saved.get("keys")):
            continue
        part = PartPlan(STUDIO_CAMERA_PART)
        part.binding = (uid, camera)
        part.exists = uid in rigs
        if camera is not None:
            part.destination = camera.name
        elif part.exists:
            part.destination = rigs[uid][1].name
        else:
            part.destination = str(uid)
        part.keys = len(keys)
        part.frame_range = track_range([keys])
        part.fingerprint = digest_values(
            camera.name if camera else "", camera.visible if camera else False, keys_fingerprint(keys, pack_camera_key)
        )
        part.settings, part.legacy_settings, _ = scene_settings(STUDIO_CAMERA_PART, scene, settings, project)
        if saved:
            part.before = (saved.get("keys"), saved.get("range"))
        if force:
            part.operation = UPDATE if part.exists else CREATE
            part.reason = "Force Resync"
        else:
            current = scene_outputs(scene, name, not check_edits)
            changed = saved is not None and saved.get("fingerprint") != part.fingerprint
            decide(part, saved, note, current, changed, False, "Studio camera changed", check_edits)
        result[name] = part
    return result


def dynamic_focus_inputs(scene, project, models, camera):
    keys = project.focus_keys
    relevant = []
    tracked_with_display_keys = []
    end = max(max(key.frame + key.transition for key in keys),
              project.camera_keys[-1].frame if project.camera_keys else 0)
    for model, item in zip(project.models, models, strict=True):
        # A stage or prop can supply depth when no character or target does.
        end = max(end, model.last_frame)
        relevant.append((model.index, model.studio_kind, item.target_name, model.placement, model.visibility,
                         [(name, part.fingerprint, part.settings) for name, part in item.parts.items()]))
        if (model.studio_kind == "character" and model.studio_visible
                and any(not key.visible for key in model.visibility)):
            tracked_with_display_keys.append(model.index)
    render = scene.render
    projection = screen_dimensions(scene), render.pixel_aspect_x, render.pixel_aspect_y
    dependencies = ("studio_screen_depth", camera.fingerprint, camera.settings, projection, relevant)
    if tracked_with_display_keys:
        # Refresh older focus clips whose subject lists were gated by VMD display keys.
        dependencies += (("studio_display_key_tracking", tracked_with_display_keys),)
    return (0, math.ceil(end)), dependencies


def plan_projection(scene, project, camera_plan, settings):
    if not settings.sync_camera or project.scene_error or not project.camera_keys:
        return None
    rig = find_scene_rig(scene, "camera")
    camera = rig[1] if rig else None
    enabled = project.producer.startswith("nanoem ") and any(key.perspective for key in project.camera_keys)
    managed = camera is not None and bridge_projection(camera) == "nanoem"
    if not enabled and not managed:
        return None
    part = PartPlan("projection")
    part.binding = enabled
    part.exists = managed
    part.destination = camera.name if camera is not None else PART_LABELS["projection"]
    part.fingerprint = digest_values("nanoem orthographic projection", enabled)
    if camera is not None and artist_projection(camera):
        part.operation = SKIP
        part.reason = "Artist orthographic scale takes precedence"
        part.warnings.append(part.reason)
    elif camera is None and not camera_plan.runs:
        part.reason = "Camera projection has no usable camera"
    elif managed and enabled and not camera_plan.runs and projection_matches(camera, scene):
        part.operation = SKIP
        part.reason = "Camera projection unchanged"
    else:
        part.operation = UPDATE if managed else CREATE
        part.reason = "Apply nanoem orthographic framing" if enabled else "Restore MMD orthographic framing"
    return part


def plan_scene(scene, project, settings, source, force, check_edits=True, models=()):
    record = read_scene_record(settings, source)
    note = "PMM file changed" if record is None and settings.scene_record else "Not synced yet"
    replaced = {kind: owner for kind, owner in output_sources(scene).items()
                if isinstance(owner, dict) and owner.get("source") != source}
    if record and replaced:
        for kind in replaced:
            record.get("parts", {}).pop(kind, None)
    parts = {
        kind: plan_scene_part(kind, scene, project, settings, record, note, force, check_edits)
        for kind in SCENE_KINDS
    }
    projection = plan_projection(scene, project, parts["camera"], settings)
    if projection is not None:
        parts["projection"] = projection
    focus = project.focus_keys
    if focus is not None and (focus or scene_outputs(scene, "focus", True)):
        inputs = dynamic_focus_inputs(scene, project, models, parts["camera"]) if any(k.mode != "manual" for k in focus) else None
        parts["focus"] = plan_scene_part("focus", scene, project, settings, record, note, force, check_edits, inputs)
    if focus is not None and (aperture_keys(project) or scene_outputs(scene, "aperture", True)):
        parts["aperture"] = plan_scene_part("aperture", scene, project, settings, record, note, force, check_edits)
    parts.update(plan_extra_cameras(scene, project, settings, record, note, force, check_edits))
    for kind, owner in replaced.items():
        part = parts.get(kind)
        if part is not None and part.runs:
            part.previous_source_range = owner.get("range")
            if not force and record is not None:
                part.reason = "Another project last synced this channel"
    return parts


# Identity of the PMM a record belongs to. Hashed: this goes into the .blend, and the
# path can hold the user's account name.
def source_identity(settings):
    path = os.path.normcase(os.path.normpath(bpy.path.abspath(settings.filepath)))
    return digest_values(path)


# The shared, side-effect free plan: preview shows it and a sync executes a fresh copy,
# so the two cannot disagree. force_keys limits a forced run to those rows. check_edits
# off (a sync) hashes actions only where that changes what runs, so an unchanged sync
# may not name an edited clip in the log; the preview keeps it on and names every one.
def build_plan(scene, project, force=False, force_keys=(), check_edits=True, bone_maps=None, *, settings=None):
    if settings is None:
        settings = scene.mmd_bridge
    plan = SyncPlan()
    plan.factor = retime_factor(scene, settings)
    source = source_identity(settings)
    plan.source = source
    rows = {row.key: row for row in settings.targets}
    studio_targets = {}
    if any(any(p is not None for p in placement_parents(model)) for model in project.models):
        for model in project.models:
            row = rows.get(model_key(model))
            root = row.target if row is not None else None
            studio_targets[model.index] = (model, root if target_usable(root, scene) else None)
    claimed = {}
    memo = {}
    parent_poses = {}
    base_scale = current_scale(settings)

    def saved_parent_poses(parent):
        if parent.index not in parent_poses:
            root, _mapping = resolve_target(parent, rows.get(model_key(parent)), scene)
            armature = find_armature(root) if root is not None else None
            poses = {}
            if armature is not None:
                table, aliases, _ = bone_mapping(armature, parent.name_addressed, bone_maps)
                _, poses = hidden_playback(parent, root, armature, table, aliases, settings)
            parent_poses[parent.index] = poses
        return parent_poses[parent.index]

    for model in project.models:
        key = model_key(model)
        forced = force or key in force_keys
        parent_motion = None
        if settings.sync_model_constraints:
            parent_motion = lambda model=model: outside_parent_motion(model, project.models, memo, saved_parent_poses)
        item = plan_model(model, rows.get(key), scene, settings, source, forced, check_edits,
                          parent_motion, memo, studio_targets, bone_maps, base_scale=base_scale)
        if item.selected:
            parent_poses[model.index] = item.saved_poses
        if item.selected and item.target_name:
            claimed.setdefault(item.target_name, []).append(item)
        plan.items.append(item)
    for sharing in claimed.values():
        if len(sharing) > 1:
            for item in sharing:
                item.mapping = "ambiguous"
                item.warnings.append(
                    "%d PMM models share the target '%s'" % (len(sharing), item.target_name)
                )
    plan.scene = plan_scene(scene, project, settings, source, force, check_edits, plan.items)
    return plan
