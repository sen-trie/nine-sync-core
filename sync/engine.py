import bpy
import math
import os
import time
import traceback
import types
from bpy.app.translations import pgettext_iface as iface_, pgettext_rpt as rpt_

from .. import hooks
from ..common.addon import addon_version
from ..common.constants import PMM_FPS
from ..common.logger import log
from ..common.scene_utils import find_armature, model_key, redraw_all, scene_fps
from ..common.timing import begin_timings, finish_timings, phase
from ..pmm import PmmError, SIGNATURE
from ..project_readers import format_label, read_external_project, read_pmm, read_source, resolve_reference_paths
from .analysis import clear_analysis, content_digest
from .audio import describe_audio, import_audio
from .model_import import sync_target
from .frames import restore_scene_frame
from .motion import outside_parent_order
from .rigging.grants import batch_partial_grants
from .outside_parent import live_bindings
from .plan import BLOCKED, PART_LABELS, build_plan, vmd_bone_table
from .hook_phase import hook_steps
from .progress import SyncProgress, note_progress
from .projects import capture_fx, restore_fx
from .retime import retime_factor, retime_project
from .scale import current_scale
from .scene_elements import import_scene_elements
from .setup import bind_pmx_sdef
from .sync_state import upgrade_scene_settings, upgrade_settings
from .targets import refresh_targets
from .tempfiles import sweep_stale_temp


_last_sync = {"digest": None}
_active = {"driver": None}


# Raised at a work-unit boundary after the user cancels. Never raised inside a model's
# import, so a cancelled run leaves each model either fully synced or untouched.
class SyncCancelled(Exception):
    pass


# Options and tallies of one sync. Generator steps report through here.
class SyncRun:
    def __init__(self, force=False, force_keys=(), *, one_time=False):
        self.one_time = one_time
        self.force = force
        self.force_keys = tuple(force_keys)
        self.cancelled = False
        self.imported = 0
        self.total = 0
        self.failed = 0
        self.synced = 0
        self.skipped = 0
        self.blocked = 0
        self.keys = 0
        self.hook_failed = 0
        self.hook_warnings = []
        self.stage = 0  # Standalone sync has no project import stages.
        self.setup_changed = False

    def settings_for(self, scene):
        # Keep the real scene as the owner so rig lookup stays scene-local.
        return scene.ninesync_import if self.one_time else scene.mmd_bridge

    # Hands control back to the caller, then honours a cancel made meanwhile.
    def tick(self, fraction, text):
        yield fraction, text
        if self.cancelled:
            raise SyncCancelled()


# Logs size, mtime and a content hash of the PMM, and warns when the content equals
# the previous sync's. That is the usual 'forgot to save in MMD' cause.
def log_file_state(path, data):
    digest = content_digest(data)
    stat = os.stat(path)
    log.info(
        "PMM file: size=%d bytes, modified=%s, content hash=%s",
        stat.st_size,
        time.strftime("%H:%M:%S", time.localtime(stat.st_mtime)),
        digest,
    )
    if digest == _last_sync["digest"]:
        log.warning(
            "PMM content is unchanged since the previous sync attempt (save in MMD if you expected new data)"
        )
    _last_sync["digest"] = digest


# Logs the first camera and light keys, to check them against MMD without a
# debugger.
def log_scene_keys(project):
    for key in project.camera_keys[:40]:
        log.info(
            "PMM camera key f=%d position=(%.2f, %.2f, %.2f) angle_deg=(%.2f, %.2f, %.2f) distance=%.2f fov=%.6g follow=(model %d, bone %d)",
            key.frame,
            *key.look_at,
            *(math.degrees(v) for v in key.angle),
            key.distance,
            key.fov,
            key.parent_model,
            key.parent_bone,
        )
    for key in project.light_keys[:40]:
        log.info(
            "PMM light key f=%d rgb=(%d, %d, %d) direction=(%.2f, %.2f, %.2f)",
            key.frame,
            *(round(v * 255) for v in key.color),
            *key.direction,
        )


# Builds the ctx handed to post_sync hooks. Built after retiming; its fields are
# part of hooks.API_VERSION.
def hook_context(scene, project, path, settings, run=None):
    targets = {}
    for item in settings.targets:
        if item.target is not None:
            targets[item.key] = item.target
    # FX releases before external project support look up model links using
    # the original PMM slot-and-name key.
    for model in project.models:
        if getattr(model, "source_id", "") and model.source_id in targets:
            targets["%d:%s" % (model.index, model.name)] = targets[model.source_id]
    return types.SimpleNamespace(
        scene=scene,
        project=project,
        pmm_path=path,
        targets=targets,
        unit=current_scale(settings),
        retimed=True,
        integrated=True,
        core_version=addon_version(),
        progress=note_progress,
        cancelled=(lambda: run.cancelled) if run is not None else (lambda: False),
    )


# Puts a row that ran nothing into its state. A previous warning stays on show.
def mark_unchanged(row, entry):
    if row.state != "WARN":
        row.state = "OK"
        row.status_text = next(iter(entry.parts.values())).reason if entry.parts else ""


def log_parts(entry):
    for name, part in entry.parts.items():
        level = log.warning if part.operation == BLOCKED else log.info
        level(
            "plan '%s' %s: %s -> %s (%s)",
            entry.pmm_name,
            PART_LABELS[name],
            part.operation,
            part.destination,
            part.reason,
        )
        for warning in part.warnings:
            log.warning("plan '%s' %s: %s", entry.pmm_name, PART_LABELS[name], warning)
    for warning in entry.warnings:
        log.warning("plan '%s': %s", entry.pmm_name, warning)


# Executes one plan entry; the plan already decided what runs.
def apply_entry(run, entry, row, model, settings, bone_maps=None):
    if not entry.selected:
        log.info("skip '%s': disabled", entry.pmm_name)
        return
    log_parts(entry)
    upgrade_settings(row, entry)
    if entry.reason:
        log.warning("skip '%s': %s", entry.pmm_name, entry.reason)
        run.blocked += 1
        row.state = "ERROR"
        row.status_text = entry.reason
        return
    if not entry.run_parts:
        blocked = [p for p in entry.parts.values() if p.operation == BLOCKED]
        if blocked:
            run.blocked += 1
            row.state = "WARN"
            row.status_text = blocked[0].reason[:120]
        else:
            run.skipped += 1
            mark_unchanged(row, entry)
        return
    if sync_target(row, model, settings, entry, bone_maps):
        run.imported += 1
        run.synced += 1
        run.keys += sum(entry.parts[name].keys for name in entry.run_parts)
        blocked = [p for p in entry.parts.values() if p.operation == BLOCKED]
        if blocked and row.state == "OK":
            row.state = "WARN"
            row.status_text = blocked[0].reason[:120]
    else:
        run.failed += 1


# Full sync as a series of steps. Each yield is a (fraction, stage) pair and a point
# where the caller may redraw or cancel. Order matters: models, camera and light, FX
# hooks (accessories), then audio.
def sync_steps(scene, run, *, path=None, prepare=None):
    settings = run.settings_for(scene)
    path = path or bpy.path.abspath(settings.filepath)
    if prepare:
        run.stage = 1
    log.info("sync start: %s", path)
    sweep_stale_temp()
    yield from run.tick(0.02, iface_("Reading PMM"))
    with phase("read"):
        data = read_source(path)
    yield from run.tick(0.05, iface_("Parsing PMM"))
    with phase("parse"):
        if data.startswith(SIGNATURE):
            log_file_state(path, data)
            project = read_pmm(data)
            resolve_reference_paths(project, path)
        else:
            project = read_external_project(path, data)
            log.info("Read %s, manifest hash %s, %d external dependencies",
                     format_label(project), project.source_digest or content_digest(data),
                     len(project.dependencies))
        for warning in project.diagnostics:
            log.warning("%s", warning)
    run.total = len(project.models)
    if prepare:
        # Keep the reviewed snapshot through setup and sync, before retiming.
        yield from prepare(scene, project, path, run)
        run.stage = 4
        yield from run.tick(0.0, iface_("Preparing animation"))
    settings.pmm_accessory_count = len(project.accessories)
    factor = retime_factor(scene, settings)
    if factor != 1.0:
        with phase("retime"):
            retime_project(project, factor)
        log.info(
            "retimed PMM keys by x%.4f for a %.3f fps scene (PMM is %d fps)",
            factor,
            scene_fps(scene),
            PMM_FPS,
        )
    log_scene_keys(project)
    refresh_targets(settings, project)
    settings.audio_note = describe_audio(project, settings)
    log.info(
        "using scale %.4f (%s)",
        current_scale(settings),
        "auto from model" if settings.auto_scale else "manual",
    )
    yield from run.tick(0.08, iface_("Checking for changes"))
    bone_maps = {}
    with phase("plan"):
        plan = build_plan(scene, project, run.force, run.force_keys, check_edits=False, bone_maps=bone_maps,
                          settings=settings)
    grant_arms = set()
    for entry in plan.items:
        if entry.repair_grants and {"motion", "rotation_grants"}.intersection(entry.run_parts):
            root = bpy.data.objects.get(entry.target_name)
            armature = find_armature(root) if root is not None else None
            if armature is not None:
                grant_arms.add(armature)
    if len(grant_arms) > 1 and bpy.context.scene == scene:
        batch_partial_grants(grant_arms)
    rows = {row.key: row for row in settings.targets}
    by_key = {model_key(m): m for m in project.models}
    # Parents before the models whose solved bones are bound to them; otherwise the plan's
    # (PMM) order.
    order = outside_parent_order(project.models, live_bindings(settings, vmd_bone_table))
    rank = {index: position for position, index in enumerate(order)}
    entries = sorted(plan.items, key=lambda e: rank.get(getattr(by_key.get(e.key), "index", None), len(rank)))
    for position, entry in enumerate(entries):
        text = iface_("Importing model %d of %d: %s") if entry.run_parts else iface_("Checking model %d of %d: %s")
        yield from run.tick(0.1 + 0.7 * position / len(entries), text % (position + 1, len(entries), entry.pmm_name))
        row = rows.get(entry.key)
        model = by_key.get(entry.key)
        if row is not None and model is not None:
            if entry.selected and not entry.reason and bpy.context.scene == scene:
                root = row.target
                if root is not None and root.get("ninesync_pmx_path", "").lower().endswith(".pmx"):
                    bind_pmx_sdef(root)
            apply_entry(run, entry, row, model, settings, bone_maps)
    yield from run.tick(0.82, iface_("Updating camera and light"))
    with phase("camera_light"):
        upgrade_scene_settings(settings, plan.source, plan.scene)
        run.imported += import_scene_elements(scene, project, settings, plan)
    if project.accessories and not hooks.fx_installed():
        log.info(
            "Accessories detected: %d. Install NineSync FX to import accessories and effects.",
            len(project.accessories),
        )
    if prepare:
        run.stage = 5
    yield from run.tick(0.88, iface_("Running add-on hooks"))
    context = hook_context(scene, project, path, settings, run)
    with phase("hooks"):
        yield from hook_steps(run, context, SyncCancelled, 0.88, 0.94)
    if run.hook_failed:
        log.warning("%d hook item(s) failed; see the lines above", run.hook_failed)
    yield from run.tick(0.94, iface_("Updating audio"))
    try:
        with phase("audio"):
            if import_audio(scene, project, settings):
                run.imported += 1
    except Exception as error:
        log.error("audio failed: %s\n%s", error, traceback.format_exc())
    yield from run.tick(0.98, iface_("Finalizing"))
    restore_scene_frame(scene, scene.frame_current, scene.frame_subframe)
    log.info(
        "sync done: %d item(s) imported, %d model(s) synced, %d unchanged, %d blocked, %d model(s) in PMM",
        run.imported,
        run.synced,
        run.skipped,
        run.blocked,
        run.total,
    )


# Runs every step in one go. Returns (items imported, models in the PMM).
def sync(scene, force=False, force_keys=()):
    run = SyncRun(force, force_keys)
    for _step in sync_steps(scene, run):
        pass
    return run.imported, run.total


def status_line(run):
    parts = [rpt_("Synced 1 item") if run.imported == 1 else rpt_("Synced %d items") % run.imported]
    if run.skipped:
        parts.append(rpt_("%d unchanged") % run.skipped)
    if run.blocked:
        parts.append(rpt_("%d blocked") % run.blocked)
    if run.failed:
        parts.append(rpt_("%d model(s) failed") % run.failed)
    if run.hook_failed:
        parts.append(rpt_("%d accessory/effect item(s) failed") % run.hook_failed)
    return rpt_("%s at %s") % (", ".join(parts), time.strftime("%H:%M:%S"))


# One sync, advanced a step at a time, so a modal operator and a plain call share every
# outcome path. Any failure becomes a status message instead of an exception.
class SyncDriver:
    def __init__(self, scene, force=False, force_keys=(), *, path=None, prepare=None, one_time=False):
        self.scene = scene
        self.run = SyncRun(force, force_keys, one_time=one_time)
        if one_time:
            scene.property_unset("ninesync_import")
            self.previous_fx = capture_fx(scene)
        self.steps = sync_steps(scene, self.run, path=path, prepare=prepare)
        self.progress = SyncProgress()
        self.ok = False
        self.closed = False
        self.outcome = "error"
        _active["driver"] = self
        begin_timings()
        self.progress.begin()

    # Advances one step. False once the sync is over, however it ended.
    def step(self):
        settings = self.run.settings_for(self.scene)
        try:
            fraction, text = next(self.steps)
        except StopIteration:
            self.ok = True
            self.outcome = "ok"
            settings.status = status_line(self.run)
        except SyncCancelled:
            self.outcome = "cancelled"
            done = self.run.synced + self.run.skipped
            if self.run.stage:
                settings.status = rpt_("Project import cancelled at stage %d of 5") % self.run.stage
            else:
                settings.status = rpt_("Cancelled after %d of %d model(s)") % (done, self.run.total)
            log.info("sync cancelled after %d model(s)", done)
            restore_scene_frame(self.scene, self.scene.frame_current, self.scene.frame_subframe)
        except (PmmError, OSError) as error:
            log.error("PMM read failed: %s", error)
            settings.status = rpt_("PMM read failed: %s") % error
        except Exception as error:
            log.error("sync failed: %s\n%s", error, traceback.format_exc())
            settings.status = rpt_("Sync failed: %s") % error
        else:
            # Reserve the first 78% for reading, model import and skinning.
            # Remap the existing sync ticks without changing standalone sync.
            if self.run.stage == 4:
                fraction = 0.78 + 0.12 * fraction / 0.88
            elif self.run.stage == 5:
                fraction = 0.90 + 0.10 * (fraction - 0.88) / 0.12
            self.progress.update(fraction, text, self.run.stage)
            # Reading a new file still belongs to the import progress bar.
            # Don't save those messages as the previous project's status.
            if not self.run.stage or self.run.setup_changed:
                settings.status = text
            redraw_all()
            return True
        self.status = settings.status
        self.close()
        return False

    def cancel(self):
        self.run.cancelled = True

    # Releases everything the sync holds. Safe to repeat, and it runs on every exit
    # path, including Blender dropping the modal handler.
    def close(self):
        if self.closed:
            return
        self.closed = True
        self.steps.close()
        if self.run.one_time and self.outcome != "abandoned":
            self.scene.property_unset("ninesync_import")
            restore_fx(self.scene, self.previous_fx)
        if self.outcome == "ok":
            self.progress.update(1.0, "Done")
        self.progress.end()
        _active["driver"] = None
        run = self.run
        finish_timings(
            self.outcome,
            models=run.total,
            synced=run.synced,
            unchanged=run.skipped,
            blocked=run.blocked,
            failed=run.failed,
            source_keys=run.keys,
        )
        clear_analysis()
        redraw_all()


def sync_running():
    return _active["driver"] is not None


# Sync to completion in one call, for scripts and background mode.
def run_sync(scene, force=False, force_keys=()):
    driver = SyncDriver(scene, force, force_keys)
    try:
        while driver.step():
            pass
    finally:
        driver.close()
    return driver.ok


# After a file load the old driver's data is gone; only its bookkeeping is released.
def abandon_sync():
    driver = _active["driver"]
    if driver is not None:
        driver.outcome = "abandoned"
        driver.close()
