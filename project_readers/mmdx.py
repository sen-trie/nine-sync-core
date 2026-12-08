import hashlib
import json
import math
import os
import struct
from pathlib import Path

from ..pmm import (
    AccessoryKey, FocusKey, IkKey, LightKey, PmmAccessory, PmmError, PmmModel, PmmProject, Reader,
    StudioCamera, StudioPlacementKey, StudioScreenCamera, VisibilityKey, VMD_SIGNATURE,
    interpolation_from_vmd, read_vmd_tracks,
)


MMDX_SIGNATURE = "mmdx12-studio-project"
MODEL_KINDS = {"character", "stage", "prop", "effect"}
LIGHT = struct.Struct("<I6f")
DISPLAY = struct.Struct("<IB")
IK = struct.Struct("<20sB")
MAX_MANIFEST = 16 * 1024 * 1024
MAX_MOTION = 128 * 1024 * 1024


def file_token(path):
    stat = os.stat(path)
    return (stat.st_size, stat.st_mtime_ns, stat.st_ino)


def resolve_path(directory, name):
    if not isinstance(name, str) or not name or "\x00" in name:
        raise PmmError("Invalid MMDX12 file reference")
    return Path(os.path.normpath(directory / name.replace("\\", "/")))


def decoded_name(raw):
    return raw.split(b"\x00", 1)[0].decode("cp932", "replace")


def read_motion(data, *, nanoem=False):
    header = data[:30]
    if nanoem and header.startswith(b"Vocaloid Motion Data file"):
        model_name_size = 10
    elif header.rstrip(b"\x00") == VMD_SIGNATURE or (nanoem and header.startswith(VMD_SIGNATURE)):
        model_name_size = 20
    else:
        raise PmmError("Unrecognized nanoem VMD signature" if nanoem else "Expected a VMD 0002 motion")
    reader = Reader(data)
    reader.skip(30 + model_name_size)
    bones, morphs, cameras = read_vmd_tracks(reader, optional_camera=nanoem)
    # nanoem permits EOF after any complete block starting with morphs.
    def tail_count():
        return 0 if nanoem and reader.pos == len(data) else reader.count()

    lights = []
    for _ in range(tail_count()):
        frame, *values = reader.unpack(LIGHT)
        lights.append(LightKey(frame, tuple(values[:3]), tuple(values[3:])))
    shadows = tail_count()
    reader.skip(shadows * 9)
    flags = []
    for _ in range(tail_count()):
        frame, visible = reader.unpack(DISPLAY)
        switches = {decoded_name(name): enabled for name, enabled in reader.records(IK, reader.count())}
        flags.append((frame, visible, switches))
    if reader.pos != len(data):
        raise PmmError("Unexpected trailing VMD bytes")
    return bones, morphs, cameras, lights, shadows, flags


class MotionFiles:
    def __init__(self, directory):
        self.directory = directory
        self.files = {}

    def read(self, name):
        path = resolve_path(self.directory, name)
        if path not in self.files:
            try:
                token = file_token(path)
                if token[0] > MAX_MOTION:
                    raise PmmError("VMD exceeds the project motion size limit")
                with path.open("rb") as handle:
                    data = handle.read(MAX_MOTION + 1)
                if len(data) != token[0]:
                    raise PmmError("VMD changed while the project was being read")
                tracks = read_motion(data)
            except (OSError, PmmError, struct.error) as error:
                raise PmmError("MMDX12 motion '%s' is unavailable or incomplete (%s)" % (name, error)) from error
            self.files[path] = (token, hashlib.sha256(data).hexdigest(), tracks)
        return self.files[path][2]

    def snapshot(self):
        dependencies = []
        for path, (token, digest, _tracks) in self.files.items():
            if file_token(path) != token:
                raise PmmError("MMDX12 motion changed while reading the project: %s" % path.name)
            dependencies.append((str(path), token, digest))
        return tuple(dependencies)


def number(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise PmmError("Expected a finite number in MMDX12 project")
    return value


def placement(data):
    if not isinstance(data, dict):
        raise PmmError("Invalid MMDX12 placement")
    translation = tuple(map(number, data.get("t", (0, 0, 0))))
    rotation = tuple(map(number, data.get("r", (0, 0, 0))))
    if len(translation) != 3 or len(rotation) != 3:
        raise PmmError("Expected three components in MMDX12 placement")
    scale = number(data.get("s", 1))
    if scale <= 0:
        raise PmmError("Expected positive MMDX12 placement scale")
    return translation, rotation, scale


def attachment_parent(data, keyed=False):
    parent = data.get("parent", 0 if keyed else -1)
    bone = data.get("bone", "")
    if type(parent) is not int or parent < (0 if keyed else -1) or not isinstance(bone, str):
        raise PmmError("Invalid MMDX12 attachment parent")
    parent -= int(keyed)
    return (parent, bone) if parent >= 0 else None


def prop_placement_keys(model, entry):
    track = entry.get("accessory", [])
    if not isinstance(track, list):
        raise PmmError("Invalid MMDX12 PMX prop track")
    if not track:
        return
    keys = {}
    for raw in track:
        offset = placement(raw)
        frame = raw.get("frame")
        if type(frame) is not int or not 0 <= frame <= 2**31 - 1:
            raise PmmError("Invalid MMDX12 PMX prop frame")
        if frame in keys:
            raise PmmError("Duplicate MMDX12 PMX prop frame")
        opacity = max(0.0, min(1.0, number(raw.get("opacity", 1))))
        visible = raw.get("visible", True)
        if type(visible) is not bool:
            raise PmmError("Invalid MMDX12 PMX prop visibility")
        keys[frame] = StudioPlacementKey(frame, offset, attachment_parent(raw, keyed=True), opacity), visible
    ordered = [keys[frame] for frame in sorted(keys)]
    model.placement_keys = tuple(key for key, _ in ordered)
    model.last_frame = max(model.last_frame, model.placement_keys[-1].frame)

    # Both the model display track and the prop's visibility gate its draw state.
    model_flags = {key.frame: bool(key.visible) for key in model.visibility}
    prop_flags = {key.frame: visible for key, visible in ordered}
    prop_visible = ordered[0][1]
    model_visible = True
    combined = []
    for frame in sorted(model_flags.keys() | prop_flags.keys()):
        model_visible = model_flags.get(frame, model_visible)
        prop_visible = prop_flags.get(frame, prop_visible)
        visible = int(model_visible and prop_visible)
        if not combined or combined[-1].visible != visible:
            combined.append(VisibilityKey(frame, visible))
    model.visibility = combined


def read_accessory(entry, index, path, models, diagnostics):
    accessory = PmmAccessory()
    accessory.index = accessory.draw_order = index
    accessory.name = entry.get("name") or path.stem
    if not isinstance(accessory.name, str):
        raise PmmError("Invalid MMDX12 accessory name at slot %d" % index)
    accessory.path = str(path)
    animated = entry.get("accessory", [])
    if not isinstance(animated, list):
        raise PmmError("Invalid MMDX12 accessory track")
    keys = {}
    for key in animated or [entry.get("attach") or {}]:
        location, angles, scale = placement(key)
        frame = key.get("frame", 0)
        if type(frame) is not int or not 0 <= frame <= 2**31 - 1:
            raise PmmError("Invalid MMDX12 accessory frame")
        binding = attachment_parent(key, keyed=bool(animated))
        parent, bone = -1, -1
        if binding is not None:
            model = models.get(binding[0])
            if model is not None and binding[1]:
                parent, name = model.index, binding[1]
                if name not in model.bone_names:
                    model.bone_names.append(name)
                    model.bones.append([])
                bone = model.bone_names.index(name)
            else:
                message = "%s: MMDX12 accessory parent requires a supported model and a named bone" % accessory.name
                if message not in diagnostics:
                    diagnostics.append(message)
        shown = entry.get("visible", True) and key.get("visible", True)
        opacity = max(0, min(1, number(key.get("opacity", 1))))
        keys[frame] = AccessoryKey(frame, int(bool(shown)), parent, bone, location,
                                   tuple(map(math.radians, angles)), scale, 1, opacity)
    accessory.keys = [keys[frame] for frame in sorted(keys)]
    if len(keys) > 1:
        diagnostics.append("%s: FX interpolates accessory rotation in Euler angles" % accessory.name)
    if entry.get("fx"):
        diagnostics.append("%s: the Studio effect assignment requires MMDX12" % accessory.name)
    return accessory


def read_display(model, flags):
    indexes = {name: index for index, name in enumerate(model.bone_names)}
    switches = tuple(dict.fromkeys(name for _, _, states in flags for name in states))
    for name in switches:
        if name not in indexes:
            indexes[name] = len(model.bone_names)
            model.bone_names.append(name)
            model.bones.append([])
        model.constraints.append(indexes[name])
    states = dict.fromkeys(switches, 1)
    if flags:
        visible_at_start = model.visibility[0].visible
        for frame, visible, values in sorted(flags, key=lambda flag: flag[0]):
            states.update(values)
            if visible_at_start:
                if frame == 0:
                    model.visibility[0] = VisibilityKey(frame, visible)
                else:
                    model.visibility.append(VisibilityKey(frame, visible))
            if switches:
                model.ik_keys.append(IkKey(frame, tuple(states.values())))


def restore_exact_fov(keys, entries):
    if not isinstance(entries, list):
        raise PmmError("Invalid MMDX12 exact camera FOV table")
    exact = {}
    for entry in entries:
        if not isinstance(entry, list) or len(entry) != 2 or type(entry[0]) is not int:
            raise PmmError("Invalid MMDX12 exact camera FOV entry")
        frame, fov = entry
        fov = number(fov)
        if not 0 <= frame <= 2**31 - 1 or not 0 <= fov <= 180:
            raise PmmError("MMDX12 exact camera FOV entry is out of range")
        exact[frame] = fov
    return [key._replace(fov=exact[key.frame]) if key.frame in exact else key for key in keys]


def read_focus(entries):
    if not isinstance(entries, list):
        raise PmmError("Invalid MMDX12 camera focus track")
    keys = {}
    for entry in entries:
        frame = entry.get("frame", 0)
        if type(frame) is not int or not 0 <= frame <= 2**31 - 1:
            raise PmmError("Invalid MMDX12 camera focus frame")
        mode = entry.get("mode", "auto")
        bone = entry.get("bone", "head")
        target = entry.get("target", 0)
        transition = entry.get("transition", 0)
        if type(target) is not int or not 0 <= target <= 2**31 - 1 or type(transition) is not int:
            raise PmmError("Invalid MMDX12 camera focus target or transition")
        keys[frame] = FocusKey(
            frame,
            min(3000, max(0.5, number(entry.get("distance", 40)))),
            mode if mode in ("manual", "target") else "auto",
            target,
            bone if bone in ("upperBody", "center") else "head",
            min(600, max(0, transition)),
            min(3, max(0, number(entry.get("aperture", 1)))),
        )
    return [keys[frame] for frame in sorted(keys)]


def read_extra_cameras(entries, motions, diagnostics):
    if not isinstance(entries, list):
        raise PmmError("Invalid MMDX12 extra camera list")
    cameras = []
    seen = set()
    for entry in entries:
        uid = entry.get("uid", 0)
        if type(uid) is not int or not 1 <= uid <= 2**32 - 1 or uid in seen:
            raise PmmError("Invalid or repeated MMDX12 camera UID %r" % uid)
        seen.add(uid)
        name = entry.get("name") or "Camera %d" % uid
        if not isinstance(name, str):
            raise PmmError("Invalid MMDX12 camera name")
        keys = motions.read(entry["motion"])[2] if entry.get("motion") else []
        if "fovExact" in entry:
            keys = restore_exact_fov(keys, entry["fovExact"])
        if not keys:
            diagnostics.append("%s: Studio extra camera has no saved pose or motion" % name)
        cameras.append(StudioCamera(uid, name, bool(entry.get("visible", True)), keys))
    return cameras


def read_stage_screen_cameras(stages, directory, cameras, diagnostics):
    bindings = []
    dependencies = {}
    cameras_by_uid = {"uid:%d" % camera.uid: camera for camera in cameras or ()}
    for stage in stages if isinstance(stages, list) else ():
        if not isinstance(stage, dict):
            continue
        stage_id = stage.get("stageId") or "Stage"
        stage_uid = stage.get("uid", 0)
        if not isinstance(stage_id, str) or type(stage_uid) is not int:
            continue
        overrides = stage.get("screens", {})
        if not isinstance(overrides, dict):
            overrides = {}
        defaults = {}
        stage_cameras = set()
        try:
            path = resolve_path(directory, stage.get("path"))
            dependencies.setdefault(str(path), (str(path), None, None))
            token = file_token(path)
            dependencies[str(path)] = (str(path), token, None)
            if token[0] > MAX_MANIFEST:
                raise PmmError("stage manifest exceeds the size limit")
            with path.open("rb") as handle:
                content = handle.read(MAX_MANIFEST + 1)
            if len(content) != token[0] or file_token(path) != token:
                raise PmmError("stage manifest changed while reading")
            data = json.loads(content)
            if not isinstance(data, dict) or data.get("format") != "mmdx-stage":
                raise PmmError("unsupported stage manifest")
            stage_version = data.get("formatVersion")
            if type(stage_version) is not int or stage_version != 1:
                raise PmmError("unsupported stage manifest")
            dependencies[str(path)] = (str(path), token, hashlib.sha256(content).hexdigest())
            defaults = {screen["id"]: screen for screen in stage_entries(data, "screens", "id")}
            stage_cameras = {camera["name"] for camera in stage_entries(data, "cameras", "name")}
        except (OSError, ValueError, PmmError):
            diagnostics.append("MMDX12 stage %s: manifest unavailable for screen bindings" % stage_id)

        for screen_id in dict.fromkeys((*defaults, *overrides)):
            if not screen_id:
                continue
            default = defaults.get(screen_id, {})
            override = overrides.get(screen_id, {})
            if not isinstance(override, dict):
                override = {}
            source = override.get("source")
            if not isinstance(source, str):
                source = default.get("source")
            if source != "camera":
                continue
            reference = override.get("camera")
            if not isinstance(reference, str):
                reference = default.get("camera", "")
            label = "MMDX12 stage %s [%s] screen %s" % (stage_id, stage_uid, screen_id)
            if not isinstance(reference, str) or not reference:
                diagnostics.append("%s: camera feed has no camera reference" % label)
                continue
            camera = cameras_by_uid.get(reference)
            bindings.append(StudioScreenCamera(stage_uid, stage_id, screen_id, reference, camera.uid if camera else None))
            if camera:
                name = "%s (%s)" % (camera.name, reference)
                if not camera.keys:
                    name += " with no saved motion"
            elif reference in stage_cameras:
                name = reference
            else:
                diagnostics.append("%s: unresolved camera feed reference %s" % (label, reference))
                continue
            diagnostics.append("%s: camera feed from %s requires Studio" % (label, name))
    return tuple(bindings), tuple(dependencies.values())


def stage_entries(data, field, key):
    entries = data.get(field, [])
    if isinstance(entries, list):
        yield from (entry for entry in entries if isinstance(entry, dict) and isinstance(entry.get(key), str))


def read_model(entry, index, motions, diagnostics):
    kind = entry.get("kind", "character")
    if kind not in MODEL_KINDS:
        raise PmmError("Unsupported MMDX12 model kind at slot %d" % index)
    path = resolve_path(motions.directory, entry.get("path"))
    motion = motions.read(entry["motion"]) if entry.get("motion") else None
    if kind == "effect" or path.suffix.lower() not in {".pmx", ".pmd"}:
        diagnostics.append("Skipped MMDX12 %s at slot %d (%s)" % (kind, index, path.name))
        return None
    model = PmmModel()
    model.index = index
    asset = os.path.normcase(os.path.normpath(entry["path"].replace("\\", "/")))
    asset_id = hashlib.sha256(asset.encode("utf-8")).hexdigest()[:16]
    model.source_id = "mmdx12:%d:%s" % (index, asset_id)
    model.name = entry.get("name") or path.stem
    if not isinstance(model.name, str):
        raise PmmError("Invalid MMDX12 model name at slot %d" % index)
    model.name_addressed = True
    model.has_motion_sidecar = motion is not None
    model.studio_kind = kind
    model.path = str(path)
    model.studio_visible = bool(entry.get("visible", True))
    model.visibility = [VisibilityKey(0, int(model.studio_visible))]
    if kind == "prop":
        attachment = entry.get("attach") or {}
        model.placement = placement(attachment)
        model.placement_parent = attachment_parent(attachment)
    else:
        model.placement = placement(entry.get("place", {}))
    if any(k in entry for k in ("fx", "mme", "shader", "material", "physics")):
        diagnostics.append("%s: MMDX12 render or physics settings require Studio" % model.name)
    if motion is not None:
        bones, morphs, _cameras, _lights, _shadows, flags = motion
        named_bones = {}
        for raw, keys in bones.items():
            named_bones.setdefault(decoded_name(raw), []).extend(keys)
        for name, keys in named_bones.items():
            if len({key.frame for key in keys}) != len(keys):
                diagnostics.append("%s: skipped ambiguous VMD track '%s' with duplicate frames" % (model.name, name))
                continue
            model.bone_names.append(name)
            model.bones.append([key._replace(interpolation=interpolation_from_vmd(key.interpolation)) for key in keys])
        model.morph_names = list(map(decoded_name, morphs))
        model.morphs = list(morphs.values())
        read_display(model, flags)
        model.last_frame = max((key.frame for track in model.bones + model.morphs
                                + [model.visibility, model.ik_keys] for key in track), default=0)
    if kind == "prop":
        prop_placement_keys(model, entry)
    return model


def read_mmdx(path, data):
    if len(data) > MAX_MANIFEST:
        raise PmmError("MMDX12 manifest exceeds the project size limit")
    try:
        manifest = json.loads(data)
        if not isinstance(manifest, dict) or manifest.get("format") != MMDX_SIGNATURE:
            raise PmmError("Missing MMDX12 Studio manifest signature")
        version = manifest.get("version")
        if type(version) is not int or version not in range(1, 7):
            raise PmmError("Unsupported MMDX12 Studio manifest version %r" % version)
        source = Path(path).absolute()
        token = file_token(source)
        motions = MotionFiles(source.parent)
        project = PmmProject()
        project.version = version
        project.producer = "MMDX12 Studio"
        diagnostics = ["VMD motion is name-addressed. Source bone indices are unavailable."]
        models = manifest.get("models")
        if not isinstance(models, list):
            raise PmmError("Missing MMDX12 Studio model list")
        accessories = []
        for index, entry in enumerate(models):
            if entry.get("kind") in {"prop", "effect"}:
                asset = resolve_path(source.parent, entry.get("path"))
                if asset.suffix.lower() == ".x":
                    if entry.get("motion"):
                        motions.read(entry["motion"])
                    accessories.append((entry, index, asset))
                    continue
            model = read_model(entry, index, motions, diagnostics)
            if model is not None:
                project.models.append(model)
        by_index = {model.index: model for model in project.models}
        for entry, index, asset in accessories:
            project.accessories.append(read_accessory(entry, index, asset, by_index, diagnostics))
        if manifest.get("camera"):
            _, _, project.camera_keys, project.light_keys, shadows, _ = motions.read(manifest["camera"])
            if "fovExact" in manifest:
                project.camera_keys = restore_exact_fov(project.camera_keys, manifest["fovExact"])
            if shadows:
                diagnostics.append("MMDX12 self-shadow keys require Studio")
        if "cameras" in manifest:
            project.extra_cameras = read_extra_cameras(manifest["cameras"], motions, diagnostics)
        stage_dependencies = ()
        if version >= 6 and manifest.get("stages"):
            project.studio_screen_cameras, stage_dependencies = read_stage_screen_cameras(
                manifest["stages"], source.parent, project.extra_cameras, diagnostics
            )
        for field in ("effects", "stages", "worlds"):
            if manifest.get(field):
                diagnostics.append("MMDX12 %s data requires Studio" % field)
        editor = manifest.get("editor", {})
        if "focus" in editor:
            project.focus_keys = read_focus(editor["focus"])
        if editor.get("lights"):
            diagnostics.append("MMDX12 renderer lights require Studio")
        audio = manifest.get("audio")
        if audio:
            project.audio_path = str(resolve_path(source.parent, audio["path"]))
            project.audio_enabled = True
            project.audio_offset = number(audio.get("offset", 0))
        project.dependencies = motions.snapshot() + stage_dependencies
        with source.open("rb") as handle:
            if token != file_token(source) or data != handle.read(MAX_MANIFEST + 1):
                raise PmmError("MMDX12 manifest changed while reading the project")
        project.diagnostics = tuple(diagnostics)
        return project
    except (AttributeError, KeyError, ValueError, OverflowError, TypeError) as error:
        raise PmmError("Malformed MMDX12 manifest (%s)" % error) from error
