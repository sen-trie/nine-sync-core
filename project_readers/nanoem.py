"""Read nanoem's native Project message and its optional ZIP asset container."""

import hashlib
import math
import struct
import zipfile
import zlib
from pathlib import Path

from ..pmm import CameraKey, LightKey, PmmAccessory, PmmError, PmmModel, PmmProject, VisibilityKey
from .mmdx import file_token
from .nanoem_archive import Archive, MAX_ENTRY, member_name
from .nanoem_motion import LINEAR_CAMERA, apply_accessory_motion, apply_model_bindings, apply_tracks, load_motion, vector
from .protobuf import Message


MAX_PROJECT = 128 * 1024 * 1024
ARCHIVE_SIGNATURE = b"PK\x03\x04"


def checked_read(path, limit):
    with path.open("rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise PmmError("nanoem file exceeds the supported size: %s" % path.name)
    return data


def path_ref(entry, uri_field, fallback, source, archive):
    uri = entry.message(uri_field)
    fragment = uri.text(2, "")
    if archive is not None:
        member = fragment or fallback
        return archive.asset(member) if member else ""
    relative = uri.text(3, "").replace("\\", "/")
    # Native.cc resolves file_uri.relative_path against the full project URI.
    # Its writer therefore emits one extra ".." to step past the project file.
    ref = relative.removeprefix("../") if relative else uri.text(1, "") or fallback
    if "\x00" in ref:
        raise PmmError("Invalid nanoem file reference")
    return str(source.parent / ref.replace("\\", "/")) if ref else ""


def annotations(entry):
    return {pair.text(1): pair.text(2) for pair in entry.messages(1)}


def read_project_message(data):
    root = Message(data)
    # NMM has no magic prefix. Require the core project's required fields with
    # the wire types in project.proto before interpreting assets or motions.
    for number in (5, *range(14, 23)):
        root.field(number, 0)
    for number in range(6, 14):
        root.message(number, required=True)
    timeline = root.message(7)
    timeline.field(2, 1)
    timeline.field(3, 1)
    timeline.float(4)
    timeline.field(5, 0)
    return root


def motion_payload(entry, kind, source, archive, dependencies):
    channel = entry.message(kind, required=True)
    inline_field = 2 if kind in (9, 10) else 1
    inline = channel.field(inline_field, 2, None)
    if inline is not None:
        return inline
    if archive is not None:
        name = "Shadow" if kind == 8 else entry.text(2)
        stem = member_name("Motion/" + name)
        for extension in (".nmd", ".vmd"):
            if stem + extension in archive.entries:
                return archive.read(stem + extension)
        raise PmmError("Missing nanoem archive motion '%s'" % name)
    ref = path_ref(entry, 5, entry.text(3, ""), source, None)
    if not ref:
        return None
    path = Path(ref)
    before = file_token(path)
    data = checked_read(path, MAX_ENTRY)
    if len(data) != before[0] or file_token(path) != before:
        raise PmmError("nanoem motion changed while it was being read: %s" % path.name)
    dependency = before, hashlib.sha256(data).hexdigest()
    if dependencies.setdefault(str(path), dependency) != dependency:
        raise PmmError("nanoem motion changed between model reads: %s" % path.name)
    return data


def static_scene_tracks(project, root, diagnostics):
    camera = root.message(9)
    light = root.message(11)
    if not project.camera_keys and {2, 3, 4, 5, 6, 7}.issubset(camera.fields):
        # The project's active camera stores radians and view distance. Camera
        # motion and the PMM bridge store degrees and the opposite distance sign.
        if camera.field(7, 0):
            fov = max(1.0, min(179.0, math.degrees(camera.float(5))))
            if abs(fov - round(fov)) < 1e-5:
                fov = round(fov)
            project.camera_keys = [CameraKey(
                0, -camera.float(4), vector(camera, 3), vector(camera, 2), -1, -1,
                LINEAR_CAMERA, int(not camera.field(6, 0)),
                fov,
            )]
        else:
            diagnostics.append("nanoem model-local camera settings require the original editor")
    if not project.light_keys and {2, 3}.issubset(light.fields):
        project.light_keys = [LightKey(0, vector(light, 2), vector(light, 3))]
    if light.message(6).field(2, 0, 0):
        diagnostics.append("nanoem self-shadow settings require the original editor")


def load_project(source, data, archive=None):
    if len(data) > MAX_PROJECT:
        raise PmmError("nanoem project manifest exceeds the supported size")
    root = read_project_message(data)
    project = PmmProject()
    project.producer = "nanoem NMA" if archive is not None else "nanoem NMM"
    metadata = annotations(root)
    diagnostics = ["nanoem native project schema is unversioned"]
    if archive is not None and metadata.get("generator.name", "nanoem") != "nanoem":
        raise PmmError("Unrecognized nanoem archive generator")
    if metadata.get("generator.version"):
        diagnostics.append("nanoem generator build %s" % metadata["generator.version"])
    accessory_entries = list(root.messages(2))
    models = {}
    transform_order = []
    instance_ids = set()
    for index, entry in enumerate(root.messages(3)):
        handle = entry.field(8, 0, index)
        instance_id = annotations(entry).get("uuid") or str(handle)
        if handle in models or instance_id in instance_ids:
            raise PmmError("Duplicate nanoem model instance")
        model = PmmModel()
        model.name = entry.text(2)
        model.index = index
        model.source_id = "nanoem:" + instance_id
        model.name_addressed = True
        model.path = path_ref(entry, 10, entry.text(3) if archive is not None else "", source, archive)
        if not model.path:
            raise PmmError("Missing nanoem model path for '%s'" % model.name)
        models[handle] = model
        order = entry.field(6, 0) & 0xffffffff
        transform_order.append((order if order < 2**31 else index, index, model))
        instance_ids.add(instance_id)
        project.models.append(model)
        if entry.fields.keys() & {7, 9}:
            diagnostics.append("nanoem model '%s' material effects require the original editor" % model.name)
    if len(models) > 1 or (models and accessory_entries):
        diagnostics.append("nanoem model draw and transform order require the original editor")

    accessories = {}
    for index, entry in enumerate(accessory_entries):
        handle = entry.field(7, 0, index)
        if handle in accessories:
            raise PmmError("Duplicate nanoem accessory handle")
        accessory = PmmAccessory()
        accessory.index = index
        accessory.name = entry.text(2)
        accessory.path = path_ref(entry, 9, entry.text(3) if archive is not None else "", source, archive)
        order = entry.field(5, 0) & 0xffffffff
        accessory.draw_order = order - 2**32 if order >= 2**31 else order
        if Path(accessory.path).suffix.lower() == ".x":
            project.accessories.append(accessory)
            accessories[handle] = accessory
        else:
            accessories[handle] = None
            diagnostics.append("Skipped unsupported nanoem accessory '%s'" % accessory.name)
        if entry.fields.keys() & {6, 8}:
            diagnostics.append("nanoem accessory '%s' material effects require the original editor" % accessory.name)

    dependencies = {}
    attached = set()
    accessory_motions = []
    model_bindings = []
    for entry in root.messages(4):
        kinds = set(range(6, 11)).intersection(entry.fields)
        if len(kinds) != 1:
            raise PmmError("Unsupported or ambiguous nanoem motion binding")
        kind = kinds.pop()
        handle = entry.message(kind).field(1, 0) if kind in (9, 10) else None
        binding = kind, handle
        if binding in attached:
            raise PmmError("Multiple nanoem motions for the same target")
        attached.add(binding)
        if kind == 9 and handle not in models:
            raise PmmError("Unknown nanoem model handle %d" % handle)
        if kind == 10 and handle not in accessories:
            raise PmmError("Unknown nanoem accessory handle %d" % handle)
        payload = motion_payload(entry, kind, source, archive, dependencies)
        if kind == 8:
            diagnostics.append("nanoem self-shadow motion requires the original editor")
            if payload is not None:
                load_motion(payload)
            continue
        if payload is None:
            continue
        if kind == 10:
            if accessories[handle] is not None:
                accessory_motions.append((accessories[handle], payload))
            continue
        motion_diagnostics = []
        bones, morphs, cameras, lights, _shadows, display, outside = load_motion(payload, motion_diagnostics)
        if kind == 9:
            model = models[handle]
            diagnostics.extend("nanoem model '%s' %s require the original editor" % (model.name, channel)
                               for channel in motion_diagnostics)
            model.has_motion_sidecar = True
            if display:
                model.visibility = [VisibilityKey(0, 1)]
            apply_tracks(model, bones, morphs, display)
            if outside:
                model_bindings.append((model, display, outside))
        elif kind == 6:
            camera = entry.message(kind)
            if 1 in camera.fields and not camera.field(2, 0, 0):
                cameras = [key._replace(angle=(-key.angle[0], *key.angle[1:])) for key in cameras]
            project.camera_keys = sorted(cameras, key=lambda key: key.frame)
        else:
            project.light_keys = sorted(lights, key=lambda key: key.frame)

    static_scene_tracks(project, root, diagnostics)
    apply_model_bindings(model_bindings, [model for _, _, model in sorted(transform_order)], diagnostics)
    for accessory, payload in accessory_motions:
        apply_accessory_motion(accessory, payload, project.models, diagnostics)
    audio = root.message(8)
    if archive is not None and "Wav/BGM.wav" in archive.entries:
        project.audio_path = archive.asset("Wav/BGM.wav")
    elif 3 in audio.fields:
        project.audio_path = path_ref(audio, 3, "", source, archive)
    project.audio_enabled = bool(project.audio_path)
    if project.audio_enabled and 2 in audio.fields:
        project.audio_volume = max(0.0, audio.float(2))
    if 23 in root.fields:
        diagnostics.append("nanoem offscreen effects require the original editor")
    if any(file_token(path) != item[0] for path, item in dependencies.items()):
        raise PmmError("A nanoem motion changed while reading the project")
    project.dependencies = tuple((path, token, digest) for path, (token, digest) in dependencies.items())
    project.source_digest = hashlib.sha256(data).hexdigest()[:12]
    project.diagnostics = tuple(diagnostics)
    return project


def read_nanoem(path, data, archived=False):
    source = Path(path).absolute()
    try:
        before = file_token(source)
        if archived:
            if not data.startswith(ARCHIVE_SIGNATURE):
                raise PmmError("Missing ZIP signature for nanoem NMA")
            # nanoem writes UTF-8 names without setting ZIP's UTF-8 flag.
            with zipfile.ZipFile(source, metadata_encoding="utf-8") as zipped:
                archive = Archive(source, zipped)
                manifest = "manifest.nmm" if "manifest.nmm" in archive.entries else "project.pb"
                project = load_project(source, archive.read(manifest), archive)
                archive.extract_assets()
        else:
            project = load_project(source, data)
            if checked_read(source, MAX_PROJECT) != data:
                raise PmmError("nanoem project changed while it was being read")
        if file_token(source) != before:
            raise PmmError("nanoem project changed while it was being read")
        return project
    except (OSError, ValueError, zipfile.BadZipFile, NotImplementedError, RuntimeError, struct.error, zlib.error) as error:
        raise PmmError("Cannot read nanoem project %s (%s)" % (source.name, error)) from error
