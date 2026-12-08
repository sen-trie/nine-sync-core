"""Map nanoem v34.10.0 motion.proto bundles to Core's keyframe types."""

from collections import defaultdict

from mathutils import Quaternion

from ..pmm import AccessoryKey, BoneKey, CameraKey, LightKey, MorphKey, OutsideKey, PmmError
from .mmdx import decoded_name, read_display, read_motion
from .protobuf import Message


LINEAR = bytes((20, 20, 107, 107))
LINEAR_CAMERA = LINEAR * 6


def curves(message, indexes):
    result = bytearray()
    for number in indexes:
        unit = message.message(number)
        if 1 in unit.fields:
            values = unit.message(1)
            result.extend(min(127, values.field(i, 0)) for i in range(1, 5))
        elif 2 in unit.fields:
            values = unit.message(2)
            result.extend(int(max(0, min(1, values.float(i))) * 127) for i in range(1, 5))
        else:
            result.extend(LINEAR)
    return bytes(result)


def vector(message, number, size=3):
    value = message.message(number, required=True)
    return tuple(value.float(i) for i in range(1, size + 1))


def frame(key):
    value = key.message(1, required=True).field(2, 0)
    if value > 2**31 - 1:
        raise PmmError("nanoem motion frame is outside NineSync's supported range")
    return value


def track_names(tracks, allow_empty=False):
    names = {}
    for entry in tracks:
        index, name = entry.field(1, 0), entry.text(2)
        if index in names or (not name and not allow_empty) or "\x00" in name:
            raise PmmError("Invalid or duplicate nanoem motion track")
        names[index] = name
    return names


def track_name(names, index):
    try:
        name = names[index]
    except KeyError as error:
        raise PmmError("Unknown nanoem motion track index %d" % index) from error
    if not name:
        raise PmmError("Empty nanoem motion track name at index %d" % index)
    return name


def nmd_tracks(bundle, names, build):
    result = defaultdict(list)
    for key in bundle.messages(3):
        result[key.field(2, 0)].append(build(key))
    tracks = {}
    for index, keys in result.items():
        name = track_name(names, index)
        if name in tracks or len({key.frame for key in keys}) != len(keys):
            raise PmmError("Ambiguous nanoem motion track '%s'" % name)
        tracks[name] = sorted(keys, key=lambda key: key.frame)
    return tracks


def nmd_bundles(payload):
    motion = Message(payload)
    global_names = track_names(motion.messages(4), allow_empty=True)
    bundles = {}
    for unit in motion.messages(5):
        if len(unit.fields) != 1:
            raise PmmError("Invalid nanoem motion bundle")
        number = next(iter(unit.fields))
        if number in bundles:
            raise PmmError("Duplicate nanoem motion bundle %d" % number)
        bundles[number] = unit.message(number, required=True)
    if payload and not bundles and not set(motion.fields).issubset({1, 2, 3, 4}):
        raise PmmError("Unrecognized nanoem motion data")
    return bundles, global_names


def load_nmd(payload, diagnostics=None):
    bundles, global_names = nmd_bundles(payload)
    empty = Message(b"")
    bone_bundle = bundles.get(2, empty)
    bone_names = track_names(bone_bundle.messages(2))
    bones = nmd_tracks(bone_bundle, bone_names, lambda key: BoneKey(
        frame(key), vector(key, 3), vector(key, 4, 4), curves(key.message(5), range(1, 5))
    ))
    morph_bundle = bundles.get(7, empty)
    morph_names = track_names(morph_bundle.messages(2))
    morphs = nmd_tracks(morph_bundle, morph_names, lambda key: MorphKey(frame(key), key.float(3)))
    cameras = [CameraKey(
        frame(key), key.float(5), vector(key, 2), vector(key, 3), -1, -1,
        curves(key.message(6), (1, 2, 3, 4, 6, 5)), int(not key.field(8, 0, 1)), int(key.float(4)),
    ) for key in bundles.get(3, empty).messages(2)]
    lights = [LightKey(frame(key), vector(key, 2), vector(key, 3))
              for key in bundles.get(5, empty).messages(2)]
    display = []
    outside = {}
    seen_frames = set()
    unsupported = set()
    for key in bundles.get(6, empty).messages(2):
        # ConstraintState indexes the motion's local bone tracks.
        switches = {track_name(bone_names, state.field(1, 0)): state.field(2, 0)
                    for state in key.messages(3)}
        index = frame(key)
        if index in seen_frames:
            raise PmmError("Duplicate nanoem model key at frame %d" % index)
        seen_frames.add(index)
        display.append((index, key.field(2, 0), switches))
        # Despite the protobuf field name, native NMD resolves the subject in the global bundle.
        for binding in key.messages(5):
            subject = binding.field(1, 0, None)
            if subject is None:
                continue
            subject = track_name(global_names, subject)
            target_index, bone_index = binding.field(2, 0), binding.field(3, 0)
            # The editor writes an empty global target and bone when releasing the subject.
            if global_names.get(target_index) == global_names.get(bone_index) == "":
                continue
            target = track_name(global_names, target_index)
            bone = track_name(global_names, bone_index)
            outside.setdefault(index, {})[subject] = target, bone
        unsupported.update(key.fields.keys() & {4, 6, 7, 8})
    if diagnostics is not None:
        for number, label in (
            (4, "effect parameters"), (6, "edge settings"),
            (7, "additive blend settings"), (8, "physics switches"),
        ):
            if number in unsupported:
                diagnostics.append(label)
    return bones, morphs, cameras, lights, 9 in bundles, display, outside


def vmd_bone_curves(data):
    # nanoem reads the first four rows by control point and skips the remaining 48 bytes.
    return b"".join(data[channel:16:4] for channel in range(4))


def load_motion(payload, diagnostics=None):
    if bytes(payload[:30]).startswith(b"Vocaloid Motion Data "):
        bones, morphs, cameras, lights, shadows, display = read_motion(bytes(payload), nanoem=True)
        return (
            {decoded_name(raw): [key._replace(interpolation=vmd_bone_curves(key.interpolation))
                                 for key in keys] for raw, keys in bones.items()},
            {decoded_name(raw): keys for raw, keys in morphs.items()},
            cameras, lights, shadows, display, {},
        )
    return load_nmd(payload, diagnostics)


def apply_tracks(model, bones, morphs, display):
    model.bone_names = list(bones)
    model.bones = list(bones.values())
    model.morph_names = list(morphs)
    model.morphs = list(morphs.values())
    read_display(model, display)
    model.last_frame = max((key.frame for keys in model.bones + model.morphs
                            + [model.visibility, model.ik_keys] for key in keys), default=0)


def track_index(model, name):
    if name not in model.bone_names:
        model.bone_names.append(name)
        model.bones.append([])
    return model.bone_names.index(name)


def apply_model_bindings(motions, models, diagnostics):
    by_name = {}
    for model in models:
        by_name.setdefault(model.name, model)
    for model, display, outside in motions:
        states = {}
        slots = {}
        targets = {}
        unresolved = set()
        for frame_number, bindings in sorted(outside.items()):
            state = states[frame_number] = {}
            for subject, (target, bone) in bindings.items():
                parent = by_name.get(target)
                if parent is None:
                    unresolved.add(target)
                    continue
                if parent is model and bone == subject:
                    diagnostics.append("Skipped nanoem outside parent '%s' bound to itself" % subject)
                    continue
                if subject not in slots:
                    slots[subject] = track_index(model, subject)
                # NMD addresses parent bones by name. Use local indices for these
                # references so they do not alter the target model's motion tracks.
                pair = targets.setdefault((parent.index, bone), (parent.index, -1 - len(targets)))
                state[subject] = pair
                model.outside_bones[pair] = bone
                model.outside_model_ids[parent.index] = parent.source_id
        if unresolved:
            diagnostics.append("Skipped missing nanoem outside-parent models: %s" % ", ".join(sorted(unresolved)))
        model.outside_parents = list(slots.values())
        if slots:
            previous = ((-1, -1),) * len(slots)
            model.outside_keys = [OutsideKey(0, previous)]
            for frame_number, _, _ in sorted(display, key=lambda key: key[0]):
                state = states.get(frame_number, {})
                parents = tuple(state.get(subject, (-1, -1)) for subject in slots)
                if frame_number == 0:
                    model.outside_keys[0] = OutsideKey(0, parents)
                elif parents != previous:
                    model.outside_keys.append(OutsideKey(frame_number, parents))
                previous = parents
            model.last_frame = max(model.last_frame, model.outside_keys[-1].frame)


def accessory_binding(key, names, models, diagnostics):
    if 8 not in key.fields:
        return -1, -1
    binding = key.message(8)
    model_name = track_name(names, binding.field(2, 0))
    bone_name = track_name(names, binding.field(3, 0))
    matches = [model for model in models if model.name == model_name]
    if len(matches) != 1:
        diagnostic = "Skipped ambiguous or missing nanoem accessory parent '%s'" % model_name
        if diagnostic not in diagnostics:
            diagnostics.append(diagnostic)
        return -1, -1
    model = matches[0]
    return model.index, track_index(model, bone_name)


def apply_accessory_motion(accessory, payload, models, diagnostics):
    bundles, names = nmd_bundles(payload)
    if 1 not in bundles:
        return
    by_frame = {}
    for key in bundles[1].messages(2):
        index = frame(key)
        if index in by_frame:
            raise PmmError("Duplicate nanoem accessory key at frame %d" % index)
        parent, bone = accessory_binding(key, names, models, diagnostics)
        x, y, z, w = vector(key, 4, 4)
        rotation = tuple(Quaternion((w, x, y, z)).normalized().to_euler("XYZ"))
        by_frame[index] = (AccessoryKey(
            index, key.field(9, 0, 1), parent, bone, vector(key, 3), rotation,
            key.float(5), key.field(10, 0, 1), key.float(6),
        ), bool(key.field(11, 0, 0)))
    ordered = [by_frame[index] for index in sorted(by_frame)]
    accessory.keys = [key for key, _ in ordered]
    blend = {enabled for _, enabled in ordered}
    if ordered:
        accessory.additive = ordered[0][1]
    if len(blend) > 1:
        diagnostics.append("nanoem accessory '%s' uses the first additive blend setting" % accessory.name)
