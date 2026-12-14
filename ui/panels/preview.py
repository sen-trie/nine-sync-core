from bpy.types import Panel
from bpy.app.translations import pgettext_iface as iface_, pgettext_n as n_

from ...common.constants import NINESYNC_CATEGORY
from ...sync.analysis import current_analysis
from ...sync.engine import sync_running
from ...sync.plan import BLOCKED, CREATE, PART_LABELS, SKIP, UNCHANGED_REASON, UPDATE
from ..helpers import ProjectPanel, draw_wrapped


LIST_LIMIT = 6
PREVIEW_WRAP = 100
UNCHANGED_COLUMN_AT = 10
MAPPING_TEXT = {
    "assigned": n_("assigned"),
    "auto": n_("will auto-assign"),
    "ambiguous": n_("ambiguous"),
    "unassigned": n_("unassigned"),
}
TRACK_WORD = {"motion": n_("bone(s)"), "shape": n_("morph(s)")}
OPERATION_ICON = {CREATE: "ADD", UPDATE: "FILE_REFRESH", SKIP: "CHECKMARK", BLOCKED: "ERROR"}


def range_text(span):
    return iface_("frames %d-%d") % tuple(span) if span else iface_("no keys")


# Long name lists stay readable in a sidebar; the sync log has the full list.
def names_text(names):
    shown = ", ".join(names[:LIST_LIMIT])
    return shown + (iface_(" +%d more") % (len(names) - LIST_LIMIT) if len(names) > LIST_LIMIT else "")


def state_text(keys, span):
    return iface_("%d key(s), %s") % (keys, range_text(span))


# The left side of a change. A record older than this field has no numbers to show.
def before_text(part):
    if part.before is None:
        return iface_("Not synced yet") if not part.exists else iface_("No previous record")
    keys, span = part.before
    return iface_("Previous sync") if keys is None else state_text(keys, span)


def change_text(part):
    if part.changed and part.part in TRACK_WORD:
        return iface_("%d %s changed: %s") % (len(part.changed), iface_(TRACK_WORD[part.part]), names_text(part.changed))
    return part.reason


# One changed destination: label, before, arrow, after, left to right.
def draw_part_change(box, part):
    if part.part in {"rotation_grants", "twist_aims", "physics_clip"}:
        box.label(text="%s  >  %s" % (iface_(PART_LABELS[part.part]), part.destination))
        draw_wrapped(box, iface_(part.reason), PREVIEW_WRAP)
        return
    row = box.split(factor=0.13, align=True)
    row.label(text=PART_LABELS[part.part])
    sides = row.split(factor=0.47, align=True)
    sides.label(text=before_text(part))
    after = sides.row(align=True)
    after.label(text="", icon="FORWARD")
    after.label(text=state_text(part.keys, part.frame_range))
    note = box.column(align=True)
    note.scale_y = 0.85
    verb = iface_("New") if part.operation == CREATE else iface_("Into")
    note.label(text="%s: %s" % (verb, part.destination))
    draw_wrapped(note, change_text(part), PREVIEW_WRAP)
    for warning in part.warnings:
        alert = box.column()
        alert.alert = True
        draw_wrapped(alert, warning, PREVIEW_WRAP)


def draw_changed_item(layout, item):
    box = layout.box()
    box.label(text="%s  >  %s" % (item.pmm_name, item.target_name), icon="ARMATURE_DATA")
    for part in item.parts.values():
        if part.runs:
            draw_part_change(box, part)
    for warning in item.warnings:
        alert = box.column()
        alert.alert = True
        draw_wrapped(alert, warning, PREVIEW_WRAP)


# Rows a sync cannot touch, with what stands in the way.
def draw_blocked(layout, blocked):
    box = layout.box()
    box.label(text="Not synced", icon="ERROR")
    for item in blocked:
        reason = item.reason or next(
            p.reason for p in item.parts.values() if p.operation == BLOCKED
        )
        draw_wrapped(box, "%s: %s" % (item.pmm_name, reason), PREVIEW_WRAP)


def draw_unchanged(layout, items, summarized=False):
    flow = layout.column_flow(columns=2 if len(items) > UNCHANGED_COLUMN_AT else 1)
    for item in items:
        edited = any("edits" in part.reason for part in item.parts.values())
        if summarized and not edited:
            continue
        note = iface_("Your edits are kept") if edited else iface_("Unchanged")
        flow.label(text="%s (%s)" % (item.pmm_name, note))
    for item in items:
        for warning in item.warnings:
            alert = layout.column()
            alert.alert = True
            draw_wrapped(alert, "%s: %s" % (item.pmm_name, warning), PREVIEW_WRAP)


# The Preview window: what changed first, what is unchanged last.
def draw_preview(layout, scene):
    result = current_analysis(scene)
    if result is None or result.error or result.plan is None:
        draw_wrapped(layout, result.error if result else iface_("Nothing to preview"), PREVIEW_WRAP)
        return
    selected = [item for item in result.plan.items if item.selected]
    changed = [item for item in selected if item.run_parts]
    unchanged = [item for item in selected if not item.run_parts and item.operation == SKIP]
    blocked = [item for item in selected if item.operation == BLOCKED or (
        item.run_parts and any(p.operation == BLOCKED for p in item.parts.values())
    )]
    tracks = list(result.plan.scene.values())
    summarized = (
        not changed and not blocked and all(part.operation == SKIP for part in tracks)
        and (bool(unchanged) or any(part.fingerprint for part in tracks))
    )
    if summarized:
        layout.label(text=UNCHANGED_REASON, icon="CHECKMARK")
    if result.producer:
        layout.label(text=result.producer)
        for message in result.diagnostics:
            draw_wrapped(layout, message, PREVIEW_WRAP)
    if changed:
        layout.label(text=iface_("Changed PMX Models (%d)") % len(changed))
    for item in changed:
        draw_changed_item(layout, item)
    if blocked:
        draw_blocked(layout, blocked)
    if unchanged:
        if not summarized:
            layout.separator()
        draw_unchanged(layout, unchanged, summarized)
    left_out = len(result.plan.items) - len(selected)
    if left_out:
        layout.label(text=iface_("%d PMX model(s) not selected") % left_out)
    if summarized:
        tracks = [part for part in tracks if part.warnings or part.reason != UNCHANGED_REASON]
    if tracks:
        layout.separator()
        draw_scene(layout, tracks)


# Camera and light, each with its own decision; a running one shows before and after
# like a model part.
def draw_scene(layout, tracks):
    layout.label(text="Camera and Light")
    for part in tracks:
        if part.runs:
            box = layout.box()
            draw_part_change(box, part)
            continue
        row = layout.row()
        row.alert = part.operation == BLOCKED
        row.label(text="%s: %s" % (iface_(PART_LABELS[part.part]), iface_(part.operation)), icon=OPERATION_ICON[part.operation])
        if part.reason != UNCHANGED_REASON:
            note = layout.column()
            note.scale_y = 0.85
            draw_wrapped(note, part.reason, PREVIEW_WRAP)
        for warning in part.warnings:
            alert = layout.column()
            alert.alert = True
            draw_wrapped(alert, warning, PREVIEW_WRAP)


class NINESYNC_PT_inspector(ProjectPanel, Panel):
    bl_label = "PMM Motion Inspector"
    bl_idname = "NINESYNC_PT_inspector"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = NINESYNC_CATEGORY
    bl_parent_id = "NINESYNC_PT_main"
    bl_order = 4
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        layout = self.layout
        running = sync_running()
        force = layout.row()
        force.enabled = not running
        force.operator("ninesync.sync_now", text="Force Resync", icon="FILE_REFRESH").force = True
        read = layout.row()
        read.enabled = not running
        read.operator_context = "EXEC_DEFAULT"
        read.operator("ninesync.preview", text="Read PMM Motion", icon="VIEWZOOM")
        result = current_analysis(context.scene)
        if result is None:
            return
        if result.error:
            box = layout.box()
            box.alert = True
            draw_wrapped(box, result.error)
            return
        if result.stale:
            row = layout.row()
            row.alert = True
            row.label(text="Out of date: read again", icon="ERROR")
        if result.plan is None:
            return
        if result.summaries:
            settings = context.scene.mmd_bridge
            by_key = {summary.key: summary for summary in result.summaries}
            summary = by_key.get(settings.inspect_model) or result.summaries[0]
            items = {item.key: item for item in result.plan.items}
            self.draw_model(layout, settings, summary, items.get(summary.key), running)
        for line in result.scene_tracks:
            layout.label(text=line)

    def draw_model(self, layout, settings, summary, item, running):
        box = layout.box()
        header = box.row(align=True)
        header.prop(settings, "inspect_model", text="")
        if item is not None and item.parts and item.selected:
            button = header.row(align=True)
            button.enabled = not running
            button.operator("ninesync.sync_now", text="", icon="FILE_REFRESH").force_key = summary.key
        if summary.name_en and summary.name_en != summary.name:
            box.label(text=summary.name_en)
        column = box.column(align=True)
        column.scale_y = 0.85
        column.label(text=iface_("Source bones: %d animated of %d") % (summary.animated_bones, summary.bone_tracks))
        column.label(text=iface_("%d key(s), %s") % (summary.bone_keys, range_text(summary.bone_range)))
        column.label(text=iface_("Source morphs: %d animated of %d") % (summary.animated_morphs, summary.morph_tracks))
        column.label(text=iface_("%d key(s), %s") % (summary.morph_keys, range_text(summary.morph_range)))
        if summary.hidden_keys:
            column.label(text=iface_("Visibility: hidden on %d of %d key(s)") % (summary.hidden_keys, summary.visibility_keys))
        if item is None:
            return
        text = MAPPING_TEXT[item.mapping]
        box.label(text=iface_("Target: %s (%s)") % (item.target_name or iface_("none"), iface_(text)))
        bones = item.bones
        if bones is None:
            return
        morphs = item.morphs
        column = box.column(align=True)
        column.scale_y = 0.85
        column.label(text=iface_("Reaches target: %d of %d animated bones") % (bones.animated_matched, bones.animated))
        column.label(text=iface_("%d key(s) on matched bones") % bones.mappable_keys)
        column.label(text=iface_("Reaches target: %d of %d animated morphs") % (morphs.animated_matched, morphs.animated))
        column.label(text=iface_("%d key(s) on matched morphs") % morphs.mappable_keys)
        if bones.renamed:
            draw_wrapped(box, iface_("%d bone(s) match by their 15 byte VMD name") % bones.renamed)
        if morphs.remapped:
            draw_wrapped(box, iface_("%d morph(s) match by English or truncated name") % len(morphs.remapped))
        idle = len(bones.missing) + len(bones.cut) - len(bones.losing)
        if idle > 0:
            draw_wrapped(box, iface_("%d unmatched bone(s) hold no motion; nothing is lost") % idle)
        for label, names in (
            (n_("Motion omitted, bones not reachable"), bones.losing),
            (n_("Animated morphs not on the target"), morphs.missing),
        ):
            if names:
                alert = box.column()
                alert.alert = True
                draw_wrapped(alert, "%s (%d): %s" % (iface_(label), len(names), names_text(names)))
