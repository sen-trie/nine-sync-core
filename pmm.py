import functools
import math
import struct
from dataclasses import dataclass
from typing import NamedTuple, Tuple

from .common import (
    AUDIO_EXTENSIONS,
    AUDIO_PATH_LENGTH,
    AUDIO_STATE_SIZE,
    log,
)


SIGNATURE = b"Polygon Movie maker "


PATH_LENGTH = 256


BONE_INITIAL = struct.Struct("<iii16s3f4fBB")


BONE_ADDITIONAL = struct.Struct("<iiii16s3f4fBB")


MORPH_INITIAL = struct.Struct("<iiifB")


MORPH_ADDITIONAL = struct.Struct("<iiiifB")


CAMERA_INITIAL = struct.Struct("<iiif3f3fii24sBiB")


CAMERA_ADDITIONAL = struct.Struct("<iiiif3f3fii24sBiB")


LIGHT_INITIAL = struct.Struct("<iii3f3fB")


LIGHT_ADDITIONAL = struct.Struct("<iiii3f3fB")


CAMERA_STATE_SIZE = 37


BONE_STATE_SIZE = 31
BONE_STATE_TRANSFORM = struct.Struct("<7f3x")
# MMD's default curve for each of X, Y, Z and rotation.
DEFAULT_BONE_INTERPOLATION = bytes((20, 20, 107, 107) * 4)


MORPH_STATE_SIZE = 4


OUTSIDE_PARENT_STATE_SIZE = 16


LIGHT_STATE_SIZE = 24


ACCESSORY_NAME_LENGTH = 100


ACCESSORY_PATH_LENGTH = 256


ACCESSORY_KEY = struct.Struct("<iiiBii3f3ffBB")


ACCESSORY_ADDITIONAL = struct.Struct("<iiiiBii3f3ffBB")


ACCESSORY_STATE_SIZE = 39


# The additive switch in that state block: its last byte, the only one MMD 9.32 changed
# when additive was turned on and the project saved.
ACCESSORY_ADDITIVE_OFFSET = 38


MODEL_KEY_HEAD = struct.Struct("<iii")


class PmmError(Exception):
    pass


class BoneKey(NamedTuple):
    frame: int
    location: Tuple[float, float, float]
    rotation: Tuple[float, float, float, float]
    interpolation: bytes


class MorphKey(NamedTuple):
    frame: int
    weight: float


class MorphCurveKey(NamedTuple):
    frame: int
    weight: float
    interpolation: str
    # Incoming Bézier handles. X is an interval fraction and Y is an offset
    # from the respective endpoint, so scaling the time axis preserves shape.
    handles: tuple = ()


class CameraKey(NamedTuple):
    frame: int
    distance: float
    look_at: Tuple[float, float, float]
    angle: Tuple[float, float, float]
    parent_model: int
    parent_bone: int
    interpolation: bytes
    perspective: int
    fov: float


class FocusKey(NamedTuple):
    frame: int
    distance: float
    mode: str = "manual"
    target: int = 0
    bone: str = "head"
    transition: float = 0
    aperture: float = 1.0


class StudioCamera(NamedTuple):
    uid: int
    name: str
    visible: bool
    keys: list


class StudioScreenCamera(NamedTuple):
    stage_uid: int
    stage_id: str
    screen_id: str
    reference: str
    camera_uid: int | None


class StudioPlacementKey(NamedTuple):
    frame: float
    placement: tuple
    parent: tuple | None
    opacity: float = 1.0


class LightKey(NamedTuple):
    frame: int
    color: Tuple[float, float, float]
    direction: Tuple[float, float, float]


# One key of a model's display track: the show/hide flag of that frame. MMD stores the
# IK switches (IkKey) and outside parents in the same key.
class VisibilityKey(NamedTuple):
    frame: int
    visible: int


# The IK switches of one display key: states[k] is 1 when the IK of bone
# model.constraints[k] is on at this frame, 0 when MMD switched it off.
class IkKey(NamedTuple):
    frame: int
    states: Tuple[int, ...]


# The (model, bone) each outside-parent slot of a model is bound to at one display key.
# model is -1 while the slot is unbound.
class OutsideKey(NamedTuple):
    frame: int
    parents: Tuple[Tuple[int, int], ...]


@dataclass(frozen=True, eq=False, slots=True, weakref_slot=True)
class BoneTrackSnapshot:
    names: tuple[str, ...]
    tracks: tuple[tuple[BoneKey, ...], ...]


class PmmModel:
    __slots__ = (
        "index",
        "name",
        "name_en",
        "path",
        "bone_names",
        "morph_names",
        "bones",
        "_bone_snapshot",
        "saved_bone_poses",
        "gaze_source",
        "signed_frames",
        "morphs",
        "visibility",
        "ik_keys",
        "last_frame",
        "constraints",
        "outside_parents",
        "outside_keys",
        "outside_bones",
        "outside_model_ids",
        "opaque",
        "frame_rows",
        "morph_panels",
        "source_id",
        "name_addressed",
        "placement",
        "placement_parent",
        "placement_keys",
        "has_motion_sidecar",
        "studio_kind",
        "studio_visible",
    )

    def __init__(self):
        self.index = 0
        self.name = ""
        self.name_en = ""
        self.path = ""
        self.bone_names = []
        self.morph_names = []
        self.bones = []
        self._bone_snapshot = None
        self.saved_bone_poses = {}
        self.gaze_source = None
        self.signed_frames = False
        self.morphs = []
        self.visibility = []
        self.ik_keys = []
        self.last_frame = 0
        self.constraints = []
        self.outside_parents = []
        self.outside_keys = []
        self.outside_bones = {}
        self.outside_model_ids = {}
        self.opaque = None
        self.frame_rows = 2
        self.morph_panels = (-1, -1, -1, -1)
        self.source_id = ""
        self.name_addressed = False
        self.placement = None
        self.placement_parent = None
        self.placement_keys = ()
        self.has_motion_sidecar = False
        self.studio_kind = ""
        self.studio_visible = True


class AccessoryKey(NamedTuple):
    frame: int
    visible: int
    parent_model: int
    parent_bone: int
    position: Tuple[float, float, float]
    rotation: Tuple[float, float, float]
    scale: float
    shadow: int
    opacity: float = 1.0


# additive is MMD's 加算 (additive blending) switch, one per accessory and not keyed.
class PmmAccessory:
    __slots__ = ("index", "name", "path", "draw_order", "keys", "additive")

    def __init__(self):
        self.index = 0
        self.name = ""
        self.path = ""
        self.draw_order = 0
        self.keys = []
        self.additive = False


# MMD's play range: start and end frames, whether each is switched on, and repeat.
class PlayRange(NamedTuple):
    start: int
    end: int
    use_start: bool
    use_end: bool
    repeat: bool


class PmmProject:
    __slots__ = (
        "version",
        "play_range",
        "models",
        "selected_model",
        "camera_keys",
        "focus_keys",
        "extra_cameras",
        "studio_screen_cameras",
        "light_keys",
        "scene_error",
        "accessories",
        "accessory_error",
        "audio_enabled",
        "audio_path",
        "audio_error",
        "spans",
        "producer",
        "source_digest",
        "dependencies",
        "diagnostics",
        "audio_offset",
        "audio_volume",
        "_path_alternatives",
    )

    def __init__(self):
        self.spans = None
        self.play_range = None
        self.audio_enabled = False
        self.audio_path = ""
        self.audio_error = ""
        self.version = 0
        self.models = []
        self.selected_model = 0
        self.camera_keys = []
        self.focus_keys = None
        self.extra_cameras = None
        self.studio_screen_cameras = ()
        self.light_keys = []
        self.scene_error = ""
        self.accessories = []
        self.accessory_error = ""
        self.producer = ""
        self.source_digest = ""
        self.dependencies = ()
        self.diagnostics = ()
        self.audio_offset = None
        self.audio_volume = None
        self._path_alternatives = ()


class Reader:
    __slots__ = ("data", "pos")

    def __init__(self, data):
        self.data = data
        self.pos = 0

    def need(self, count):
        if count < 0 or self.pos + count > len(self.data):
            raise PmmError("unexpected end of file at offset %d" % self.pos)

    def skip(self, count):
        self.need(count)
        self.pos += count

    def u8(self):
        self.need(1)
        value = self.data[self.pos]
        self.pos += 1
        return value

    def i32(self):
        self.need(4)
        (value,) = struct.unpack_from("<i", self.data, self.pos)
        self.pos += 4
        return value

    def count(self):
        value = self.i32()
        if value < 0:
            raise PmmError("negative count at offset %d" % (self.pos - 4))
        return value

    def unpack(self, layout):
        self.need(layout.size)
        values = layout.unpack_from(self.data, self.pos)
        self.pos += layout.size
        return values

    # count fixed-size records in one bounds check; per-record unpack calls dominate the
    # parse of long key sections.
    def records(self, layout, count):
        size = layout.size * count
        self.need(size)
        view = memoryview(self.data)[self.pos : self.pos + size]
        self.pos += size
        return layout.iter_unpack(view)

    def raw(self, length):
        self.need(length)
        chunk = self.data[self.pos : self.pos + length]
        self.pos += length
        return chunk

    def var_string(self):
        return decode_text(self.raw(self.u8()))

    def model_names(self, count):
        return [self.var_string() for _ in range(count)]

    def fixed_string(self, length):
        return decode_text(self.raw(length))

    def reference_path(self, length, _key):
        return self.fixed_string(length)


def decode_text(raw):
    end = raw.find(b"\x00")
    if end != -1:
        raw = raw[:end]
    return raw.decode("cp932", errors="replace")


def read_version(data):
    if not data.startswith(SIGNATURE):
        raise PmmError("not a PMM file")
    tail = data[len(SIGNATURE) : 32]
    end = tail.find(b"\x00")
    if end != -1:
        tail = tail[:end]
    try:
        return int(tail.decode("ascii").strip())
    except ValueError:
        raise PmmError("unreadable PMM version")


def normalize_keys(keys):
    latest = {}
    for key in keys:
        if key.frame >= 0:
            latest[key.frame] = key
    return [latest[frame] for frame in sorted(latest)]


def collect_bone_chain(initial, additional):
    frame, interp, loc, rot, next_index = initial
    keys = [BoneKey(frame, loc, rot, interp)]
    seen = set()
    cursor = next_index
    while cursor != 0 and cursor not in seen:
        entry = additional.get(cursor)
        if entry is None:
            break
        seen.add(cursor)
        frame, interp, loc, rot, next_index = entry
        keys.append(BoneKey(frame, loc, rot, interp))
        cursor = next_index
    return normalize_keys(keys)


def collect_morph_chain(initial, additional):
    frame, weight, next_index = initial
    keys = [MorphKey(frame, weight)]
    seen = set()
    cursor = next_index
    while cursor != 0 and cursor not in seen:
        entry = additional.get(cursor)
        if entry is None:
            break
        seen.add(cursor)
        frame, weight, next_index = entry
        keys.append(MorphKey(frame, weight))
        cursor = next_index
    return normalize_keys(keys)


def build_camera_payload(rest):
    return (
        rest[0],
        tuple(rest[1:4]),
        tuple(rest[4:7]),
        rest[7],
        rest[8],
        rest[9],
        rest[10],
        rest[11],
    )


def build_light_payload(rest):
    return (tuple(rest[0:3]), tuple(rest[3:6]))


def read_scene_track(reader, initial_layout, additional_layout, build_payload, factory):
    v = reader.unpack(initial_layout)
    initial = (v[0], v[2], build_payload(v[3:]))
    additional = {}
    for _ in range(reader.count()):
        v = reader.unpack(additional_layout)
        additional[v[0]] = (v[1], v[3], build_payload(v[4:]))
    frame, next_index, payload = initial
    keys = [factory(frame, *payload)]
    seen = set()
    cursor = next_index
    while cursor != 0 and cursor not in seen:
        entry = additional.get(cursor)
        if entry is None:
            break
        seen.add(cursor)
        frame, next_index, payload = entry
        keys.append(factory(frame, *payload))
        cursor = next_index
    return normalize_keys(keys)


def read_bone_track(reader, bone_count):
    initials = [(v[0], v[3], tuple(v[4:7]), tuple(v[7:11]), v[2]) for v in reader.records(BONE_INITIAL, bone_count)]
    count = reader.count()
    additional = {v[0]: (v[1], v[4], tuple(v[5:8]), tuple(v[8:12]), v[3]) for v in reader.records(BONE_ADDITIONAL, count)}
    return [collect_bone_chain(initials[i], additional) for i in range(bone_count)]


def read_morph_track(reader, morph_count):
    initials = [(v[0], v[3], v[2]) for v in reader.records(MORPH_INITIAL, morph_count)]
    count = reader.count()
    additional = {v[0]: (v[1], v[4], v[3]) for v in reader.records(MORPH_ADDITIONAL, count)}
    return [collect_morph_chain(initials[i], additional) for i in range(morph_count)]


# A display keyframe: [index], frame, previous, next, visible, one IK switch per
# constraint, (model, bone) per outside parent, selected. Returns (index, frame, next,
# visible, IK states, outside parents).
def read_model_keyframe(reader, constraint_count, outside_count, with_index):
    index = reader.i32() if with_index else 0
    frame, _previous, next_index = reader.unpack(MODEL_KEY_HEAD)
    visible = reader.u8()
    states = tuple(1 if b else 0 for b in reader.raw(constraint_count))
    values = struct.unpack("<%di" % (outside_count * 2), reader.raw(outside_count * 8))
    reader.skip(1)
    parents = tuple((values[i], values[i + 1]) for i in range(0, len(values), 2))
    return index, frame, next_index, 1 if visible else 0, states, parents


# The display track as a frame-ordered chain, walked like the bone tracks: the chain
# order, not the record order, is what MMD plays. Returns (visibility keys, IK keys,
# outside-parent keys).
def read_display_chain(reader, constraint_count, outside_count):
    _index, frame, next_index, visible, states, parents = read_model_keyframe(
        reader, constraint_count, outside_count, False
    )
    additional = {}
    for _ in range(reader.count()):
        entry = read_model_keyframe(reader, constraint_count, outside_count, True)
        additional[entry[0]] = entry[1:]
    keys = [VisibilityKey(frame, visible)]
    ik_keys = [IkKey(frame, states)]
    outside = [OutsideKey(frame, parents)]
    seen = set()
    cursor = next_index
    while cursor != 0 and cursor not in seen:
        entry = additional.get(cursor)
        if entry is None:
            break
        seen.add(cursor)
        frame, next_index, visible, states, parents = entry
        keys.append(VisibilityKey(frame, visible))
        ik_keys.append(IkKey(frame, states))
        outside.append(OutsideKey(frame, parents))
        cursor = next_index
    return normalize_keys(keys), normalize_keys(ik_keys), normalize_keys(outside)


# The model index MMD records for a bone released from its own parent and placed in the
# model's frame (-1 is "no outside parent", the bone keeps its own parent).
OUTSIDE_FREE = -2


# What one bone's outside-parent slot is bound to over time: (frame, (model, bone)) per
# display key, with None while it is unbound and (OUTSIDE_FREE, 0) while it is released.
# Empty when the bone has no slot.
def outside_parent_keys(model, bone):
    if bone < 0 or bone not in model.outside_parents:
        return []
    slot = model.outside_parents.index(bone)
    keys = []
    for key in model.outside_keys:
        pair = key.parents[slot] if slot < len(key.parents) else (-1, 0)
        if pair[0] >= 0:
            keys.append((key.frame, pair))
        elif pair[0] == OUTSIDE_FREE:
            keys.append((key.frame, (OUTSIDE_FREE, 0)))
        else:
            keys.append((key.frame, None))
    return keys


# Names the bone behind every (model, bone) an outside-parent key points at, in the
# model that owns the key, so a sync can find the parent's bone without the project.
def link_outside_bones(models):
    by_index = {m.index: m for m in models}
    for model in models:
        for key in model.outside_keys:
            for parent_model, parent_bone in key.parents:
                parent = by_index.get(parent_model)
                if parent is not None and 0 <= parent_bone < len(parent.bone_names):
                    model.outside_bones[(parent_model, parent_bone)] = parent.bone_names[parent_bone]


# Besides the keys, read_model keeps the bytes the writer cannot derive (editor
# state it has no data for), so pmm_writer can reuse them from a template project.
def read_model(reader):
    model = PmmModel()
    model.index = reader.u8()
    model.name = reader.var_string()
    model.name_en = reader.var_string()
    model.path = reader.reference_path(PATH_LENGTH, ("model", model.index))
    after_path = reader.raw(1)
    bone_count = reader.count()
    model.bone_names = reader.model_names(bone_count)
    morph_count = reader.count()
    model.morph_names = reader.model_names(morph_count)
    constraint_count = reader.count()
    model.constraints = [reader.i32() for _ in range(constraint_count)]
    outside_count = reader.count()
    model.outside_parents = [reader.i32() for _ in range(outside_count)]
    middle_start = reader.pos
    reader.u8()
    reader.u8()
    reader.skip(4 + 16)
    reader.skip(reader.u8())
    reader.skip(4)
    middle = bytes(reader.data[middle_start : reader.pos])
    model.last_frame = reader.i32()
    model.bones = read_bone_track(reader, bone_count)
    model.morphs = read_morph_track(reader, morph_count)
    model.visibility, model.ik_keys, model.outside_keys = read_display_chain(
        reader, constraint_count, outside_count
    )
    bone_state = reader.raw(bone_count * BONE_STATE_SIZE)
    # Hidden FK bones can retain their saved pose throughout native playback.
    # The trailing three editor flags do not affect that pose.
    for index, values in enumerate(BONE_STATE_TRANSFORM.iter_unpack(bone_state)):
        if values[:3] == (0, 0, 0) and values[3:6] == (0, 0, 0) and abs(values[6]) == 1:
            continue
        if not all(map(math.isfinite, values)) or not any(values[3:]):
            continue
        model.saved_bone_poses[index] = BoneKey(0, values[:3], values[3:], DEFAULT_BONE_INTERPOLATION)
    morph_state = reader.raw(morph_count * MORPH_STATE_SIZE)
    constraint_state = reader.raw(constraint_count)
    reader.skip(outside_count * OUTSIDE_PARENT_STATE_SIZE)
    tail = reader.raw(1 + 4 + 1 + 1)
    model.opaque = {
        "after_path": bytes(after_path),
        "middle": middle,
        "tail": bytes(tail),
        "bone_state": bytes(bone_state[:BONE_STATE_SIZE]),
        "morph_state": bytes(morph_state[:MORPH_STATE_SIZE]),
        "constraint_state": bytes(constraint_state[:1]),
    }
    return model


def accessory_key_from(values):
    raw = values[3]
    return AccessoryKey(
        values[0],
        raw & 1,
        values[4],
        values[5],
        tuple(values[6:9]),
        tuple(values[9:12]),
        values[12],
        values[13],
        min(1.0, max(0.0, (100 - (raw >> 1)) / 100.0)),
    )


def read_accessory_keys(reader):
    first = reader.unpack(ACCESSORY_KEY)
    additional = {}
    for _ in range(reader.count()):
        v = reader.unpack(ACCESSORY_ADDITIONAL)
        additional[v[0]] = (v[2], v[4], v[1:])
    keys = [accessory_key_from(first)]
    seen = set()
    cursor = first[2]
    while cursor != 0 and cursor not in seen:
        entry = additional.get(cursor)
        if entry is None:
            break
        seen.add(cursor)
        values = entry[2]
        keys.append(accessory_key_from(values))
        cursor = values[2]
    return normalize_keys(keys)


def read_accessories(reader):
    reader.u8()
    reader.i32()
    count = reader.u8()
    names = {reader.fixed_string(ACCESSORY_NAME_LENGTH) for _ in range(count)}
    found = []
    seen = set()
    for position in range(count):
        acc = PmmAccessory()
        acc.index = reader.u8()
        acc.name = reader.fixed_string(ACCESSORY_NAME_LENGTH)
        # Some PMMs mangle the name table while keeping the records intact.
        # A valid slot can identify its record independently of the table name.
        if acc.index in seen or (acc.index >= count and acc.name not in names):
            raise PmmError(
                "accessory record %d out of sync (index %d, name %r)"
                % (position, acc.index, acc.name)
            )
        seen.add(acc.index)
        acc.path = reader.reference_path(ACCESSORY_PATH_LENGTH, ("accessory", acc.index))
        acc.draw_order = reader.u8()
        acc.keys = read_accessory_keys(reader)
        state = reader.raw(ACCESSORY_STATE_SIZE)
        acc.additive = bool(state[ACCESSORY_ADDITIVE_OFFSET])
        found.append(acc)
    return found


# The playback block before the audio: current frame at +0, then flags at +17 (repeat),
# +18 (play start on) and +19 (play end on), and the start and end frames at +20 and
# +24. Decoded from MMD 9.32 saves with known ranges; the other bytes are not known.
def read_play_range(block):
    start, end = struct.unpack_from("<ii", block, 20)
    return PlayRange(start, end, bool(block[18]), bool(block[19]), bool(block[17]))


# Returns (play range, audio enabled, audio path).
def read_audio(reader):
    play_range = read_play_range(reader.raw(AUDIO_STATE_SIZE))
    enabled = reader.u8() != 0
    path = reader.reference_path(AUDIO_PATH_LENGTH, ("audio", 0))
    if path and not path.lower().endswith(AUDIO_EXTENSIONS):
        return play_range, False, ""
    return play_range, enabled, path


def parse_pmm(data):
    version = read_version(data)
    if version != 2:
        raise PmmError(
            "unsupported PMM version %d (only PMM v2 is supported)" % version
        )
    return parse_v2_body(Reader(data), version)


def parse_v2_body(reader, version):
    project = PmmProject()
    project.version = version
    reader.skip(30 + 12 + 4 + 7)
    project.selected_model = reader.u8()
    model_count = reader.u8()
    models_start = reader.pos
    for _ in range(model_count):
        project.models.append(read_model(reader))
    models_end = reader.pos
    link_outside_bones(project.models)
    try:
        project.camera_keys = read_scene_track(
            reader, CAMERA_INITIAL, CAMERA_ADDITIONAL, build_camera_payload, CameraKey
        )
        project.spans = (models_start, models_end, reader.pos)
        reader.skip(CAMERA_STATE_SIZE)
        project.light_keys = read_scene_track(
            reader, LIGHT_INITIAL, LIGHT_ADDITIONAL, build_light_payload, LightKey
        )
    except PmmError as error:
        project.scene_error = str(error)
    else:
        try:
            reader.skip(LIGHT_STATE_SIZE)
            project.accessories = read_accessories(reader)
        except PmmError as error:
            project.accessory_error = str(error)
            project.accessories = []
        else:
            try:
                project.play_range, project.audio_enabled, project.audio_path = read_audio(reader)
            except PmmError as error:
                project.audio_error = str(error)
    return project


# A copy that retime_project, a sync or a hook can change freely: every model,
# accessory and key list is new, the keys themselves (immutable) are shared.
def copy_project(project):
    out = PmmProject()
    for name in PmmProject.__slots__:
        setattr(out, name, getattr(project, name))
    out.camera_keys = list(project.camera_keys)
    out.focus_keys = None if project.focus_keys is None else list(project.focus_keys)
    if project.extra_cameras is not None:
        out.extra_cameras = [camera._replace(keys=list(camera.keys)) for camera in project.extra_cameras]
    out.light_keys = list(project.light_keys)
    out.models = []
    for model in project.models:
        twin = PmmModel()
        for name in PmmModel.__slots__:
            value = getattr(model, name)
            if name in ("bones", "morphs"):
                value = [list(keys) for keys in value]
            elif isinstance(value, (list, dict)):
                value = value.copy()
            setattr(twin, name, value)
        out.models.append(twin)
    out.accessories = []
    for acc in project.accessories:
        twin = PmmAccessory()
        for name in PmmAccessory.__slots__:
            setattr(twin, name, getattr(acc, name))
        twin.keys = list(acc.keys)
        out.accessories.append(twin)
    return out


def parse_pmm_file(path):
    with open(path, "rb") as handle:
        data = handle.read()
    log.debug("read %d bytes from %s", len(data), path)
    return parse_pmm(data)


VMD_SIGNATURE = b"Vocaloid Motion Data 0002"


NAME_LIMIT = 15


BONE_FRAME = struct.Struct("<15sI3f4f64s")


MORPH_FRAME = struct.Struct("<15sIf")


def encode_name(name, limit=NAME_LIMIT):
    out = b""
    for char in name:
        piece = char.encode("cp932", errors="replace")
        if len(out) + len(piece) > limit:
            break
        out += piece
    return out.ljust(limit, b"\x00")


# One curve's control values as MMD reads them. The bytes are signed chars, so a stored
# 211 is -45 and a stored 134 is -122 (measured: MMD put a bone at 2.5 % of the way
# where reading 211 as 127 would put it at 62 %). The y values may undershoot or
# overshoot, the x values must stay inside the key span, so they are clamped to 0-127.
def curve_values(x1, y1, x2, y2):
    def signed(v):
        v = int(v) & 0xFF
        return v - 256 if v > 127 else v

    return (
        max(0, min(127, signed(x1))),
        signed(y1),
        max(0, min(127, signed(x2))),
        signed(y2),
    )


# A PMM stores x1 y1 x2 y2 per curve (X, Y, Z, rotation); a VMD row wants all x1,
# then all y1, x2 and y2, repeated in four shifted copies. Cached: a file holds only a
# few distinct curves, and this ran once per bone key.
def interpolation_to_vmd(source):
    return vmd_interpolation_row(bytes(source))


# The cached conversion, keyed by the curve bytes. A VMD stores the same signed chars.
@functools.lru_cache(maxsize=4096)
def vmd_interpolation_row(source):
    row = bytearray(16)
    for curve in range(4):
        x1, y1, x2, y2 = curve_values(*source[curve * 4 : curve * 4 + 4])
        row[curve] = x1
        row[4 + curve] = y1 & 0xFF
        row[8 + curve] = x2
        row[12 + curve] = y2 & 0xFF
    out = bytearray(64)
    for shift in range(4):
        for k in range(16 - shift):
            out[shift * 16 + k] = row[k + shift]
    return bytes(out)


REST_EPSILON = 1e-6


# True when a key poses the bone away from rest. PMM stores one initial key per bone
# whether or not it was touched, so a lone rest key is not animation.
def bone_key_moves(key):
    if any(abs(v) > REST_EPSILON for v in key.location):
        return True
    return abs(abs(key.rotation[3]) - 1.0) > REST_EPSILON


def bone_track_moves(keys):
    return len(keys) > 1 or any(bone_key_moves(k) for k in keys)


# aliases maps a bone index to the name its track carries in the VMD, for bones whose own
# name the VMD cannot hold; the importer is given the same names to find them by.
def build_vmd(model, morph_map=None, bones=True, morphs=True, aliases=None, omit_bones=(), frame_offset=0):
    chunks = [struct.pack("<30s20s", VMD_SIGNATURE, encode_name(model.name, 20))]
    bone_frames = []
    tracks = list(zip(model.bone_names, model.bones)) if bones else []
    aliases = aliases or {}
    for index, (name, keys) in enumerate(tracks):
        if index in omit_bones:
            continue
        packed_name = encode_name(aliases.get(index, name))
        for key in keys:
            bone_frames.append(
                BONE_FRAME.pack(
                    packed_name,
                    key.frame + frame_offset,
                    *key.location,
                    *key.rotation,
                    interpolation_to_vmd(key.interpolation),
                )
            )
    chunks.append(struct.pack("<I", len(bone_frames)))
    chunks.extend(bone_frames)
    morph_frames = []
    for name, keys in zip(model.morph_names, model.morphs) if morphs else ():
        packed_name = encode_name(morph_map.get(name, name) if morph_map else name)
        for key in keys:
            morph_frames.append(MORPH_FRAME.pack(packed_name, key.frame + frame_offset, key.weight))
    chunks.append(struct.pack("<I", len(morph_frames)))
    chunks.extend(morph_frames)
    chunks.append(struct.pack("<IIII", 0, 0, 0, 0))
    log.debug(
        "built VMD for '%s': %d bone frames, %d morph frames",
        model.name,
        len(bone_frames),
        len(morph_frames),
    )
    return b"".join(chunks)


CAMERA_FRAME = struct.Struct("<If3f3f24sIB")


def camera_interpolation_to_vmd(source):
    out = bytearray(24)
    for param in range(6):
        x1, y1, x2, y2 = source[param * 4 : param * 4 + 4]
        out[param * 4 : param * 4 + 4] = bytes((x1, x2, y1, y2))
    return bytes(out)


# Inverse of interpolation_to_vmd for the per-curve layout. Bytes 2 and 3 of the
# first VMD row carry physics flags (mmd_tools zeroes them), so each value is read
# from a shifted copy of the row instead, which never overlaps those two bytes.
def interpolation_from_vmd(source):
    row = [source[min(k, 3) * 16 + k - min(k, 3)] for k in range(16)]
    out = bytearray(16)
    for curve in range(4):
        for part in range(4):
            out[curve * 4 + part] = row[part * 4 + curve]
    return bytes(out)


# Inverse of camera_interpolation_to_vmd.
def camera_interpolation_from_vmd(source):
    out = bytearray(24)
    for param in range(6):
        x1, x2, y1, y2 = source[param * 4 : param * 4 + 4]
        out[param * 4 : param * 4 + 4] = bytes((x1, y1, x2, y2))
    return bytes(out)


# For a key bound to a model's bone the look-at z duplicates the distance (a bound PMM
# stores both equal), and MMD counts it once: the eye orbits the bone at that distance and
# looks at it. Left in, the look-at z would add the same offset a second time.
def bound_look_at(key):
    if key.parent_model < 0:
        return key.look_at
    return (key.look_at[0], key.look_at[1], 0.0)


def build_scene_vmd(camera_keys, frame_offset=0):
    chunks = [
        struct.pack("<30s20s", VMD_SIGNATURE, encode_name("scene", 20)),
        struct.pack("<II", 0, 0),
        struct.pack("<I", len(camera_keys)),
    ]
    for key in camera_keys:
        chunks.append(
            CAMERA_FRAME.pack(
                key.frame + frame_offset,
                key.distance,
                *bound_look_at(key),
                *key.angle,
                camera_interpolation_to_vmd(key.interpolation),
                max(0, round(key.fov)),
                1 if key.perspective else 0,
            )
        )
    chunks.append(struct.pack("<IIII", 0, 0, 0, 0))
    log.debug("built scene VMD: %d camera frames", len(camera_keys))
    return b"".join(chunks)


# Reads the bone, morph and camera frames of a VMD, which is how animation made by
# mmd_tools' exporter reaches the PMM writer. Bone and morph frames are keyed by
# their 15-byte VMD name.
def read_vmd(data):
    if not data.startswith(b"Vocaloid Motion Data"):
        raise PmmError("not a VMD file")
    reader = Reader(data)
    reader.skip(30 + 20)
    return read_vmd_tracks(reader)


def read_vmd_tracks(reader, *, optional_camera=False):
    bones = {}
    for _ in range(reader.count()):
        v = reader.unpack(BONE_FRAME)
        bones.setdefault(v[0], []).append(
            BoneKey(v[1], tuple(v[2:5]), tuple(v[5:9]), bytes(v[9]))
        )
    morphs = {}
    for _ in range(reader.count()):
        v = reader.unpack(MORPH_FRAME)
        morphs.setdefault(v[0], []).append(MorphKey(v[1], v[2]))
    cameras = []
    if optional_camera and reader.pos == len(reader.data):
        return bones, morphs, cameras
    for _ in range(reader.count()):
        v = reader.unpack(CAMERA_FRAME)
        cameras.append(
            CameraKey(
                v[0],
                v[1],
                tuple(v[2:5]),
                tuple(v[5:8]),
                -1,
                0,
                camera_interpolation_from_vmd(v[8]),
                v[10],
                v[9],
            )
        )
    return bones, morphs, cameras
