"""MikuMikuStudio's version 1 signed timeline records."""

import math
import struct
from collections import defaultdict

from ..pmm import (
    AccessoryKey, BoneKey, CameraKey, DEFAULT_BONE_INTERPOLATION, IkKey, LightKey, MorphKey,
    OutsideKey, PmmError, VisibilityKey, link_outside_bones,
)


HEADER = struct.Struct("<II")
ROW = struct.Struct("<IIii20s16d")
LINEAR_CAMERA = DEFAULT_BONE_INTERPOLATION[:4] * 6
IDENTITY = (1, 0, 0, 0, 1, 0, 0, 0, 1)
MAX_FLOAT = 3.4028234663852886e38


def integer(value, low, high):
    if low <= value <= high and value == int(value):
        return int(value)
    raise PmmError("Invalid MikuMikuStudio negative key value")


def parent_pair(values):
    return integer(values[0], -1, 254), integer(values[1], -1, 2**31 - 1)


def signed_rows(payload):
    if len(payload) < HEADER.size:
        raise PmmError("Truncated MikuMikuStudio negative key record")
    version, count = HEADER.unpack_from(payload)
    if version != 1 or len(payload) != HEADER.size + ROW.size * count:
        raise PmmError("Invalid MikuMikuStudio negative key record")
    seen = set()
    for slot, kind, target, frame, name, *values in ROW.iter_unpack(payload[HEADER.size:]):
        index = slot, kind, target, frame
        valid_target = (
            (slot == 255 and (2 <= target <= 5 or 1000 <= target < 1255)) if kind == 2
            else (slot < 255 and (target < 0 if kind == 3 else kind in (0, 1) and target >= 0))
        )
        if index in seen or frame >= 0 or not valid_target or not all(abs(v) <= MAX_FLOAT for v in values):
            raise PmmError("Invalid or duplicate MikuMikuStudio negative key")
        seen.add(index)
        yield slot, kind, target, frame, name, tuple(values)


def add_global(project, accessories, target, key_frame, values, warnings):
    if target == 2:
        parent, bone = parent_pair(values[9:11])
        if not 0 <= values[7] <= 180:
            raise PmmError("Invalid MikuMikuStudio negative camera FOV")
        project.camera_keys.append(CameraKey(key_frame, values[6], values[:3], values[3:6],
                                             parent, bone, LINEAR_CAMERA, integer(values[8], 0, 1), values[7]))
    elif target == 3:
        project.light_keys.append(LightKey(key_frame, values[3:6], values[:3]))
    elif target in (4, 5):
        warnings.add("MikuMikuStudio negative self-shadow and gravity keys require the original editor")
    else:
        accessory = accessories.get(target - 1000)
        parent, bone = parent_pair(values[10:12])
        visible, shadow = integer(values[8], 0, 1), integer(values[9], 0, 1)
        if accessory is None:
            warnings.add("Skipped MikuMikuStudio negative keys for unavailable accessory slots")
        else:
            accessory.keys.append(AccessoryKey(key_frame, visible, parent, bone, values[:3], values[3:6],
                                               values[6], shadow, values[7]))


def add_model_track(model, names, kind, target, frame, raw_name, values, warnings):
    tracks = model.bones if kind == 0 else model.morphs
    expected = names[kind]
    if (not 0 <= target < len(tracks)
            or expected[target].split(b"\x00", 1)[0] != raw_name.split(b"\x00", 1)[0]):
        warnings.add("Skipped MikuMikuStudio negative keys with unmatched binding names")
        return
    track = tracks[target]
    if kind == 0:
        rotation = values[3:7]
        if math.hypot(*rotation) <= 1e-10:
            raise PmmError("Invalid MikuMikuStudio negative bone orientation")
        if values[7:] != IDENTITY:
            warnings.add("MikuMikuStudio negative bone scale matrices require the original editor")
        # VMD stores each segment's interpolation on its destination key.
        # The editor blends the final negative key to frame zero linearly.
        if track and track[0].frame == 0 and track[0].interpolation != DEFAULT_BONE_INTERPOLATION:
            track[0] = track[0]._replace(interpolation=DEFAULT_BONE_INTERPOLATION)
        key = BoneKey(frame, values[:3], rotation, DEFAULT_BONE_INTERPOLATION)
    else:
        key = MorphKey(frame, values[0])
    track.append(key)
    model.signed_frames = True


def add_switch(switches, model, target, frame, values, warnings):
    if target <= -1000000:
        group, index = "outside", -1000000 - target
        valid = index < len(model.outside_parents)
        value = parent_pair(values[:2])
    elif target == -1:
        model.visibility.append(VisibilityKey(frame, integer(values[0], 0, 1)))
        return
    else:
        group, index = "ik", -2 - target
        valid = index < len(model.constraints)
        value = integer(values[0], 0, 1)
    if valid:
        switches[model.index, group][index][frame] = value
    else:
        warnings.add("Skipped MikuMikuStudio negative keys for unavailable model switches")


def stepped_rows(tracks, default, make_key):
    # The editor uses each channel's first negative key until it reaches that key.
    # A channel with no negative keys holds its ordinary frame-zero state.
    state = list(default)
    events = defaultdict(list)
    for index, keys in tracks.items():
        state[index] = keys[min(keys)]
        for frame, value in keys.items():
            events[frame].append((index, value))
    for frame in sorted(events):
        for index, value in events[frame]:
            state[index] = value
        yield make_key(frame, tuple(state))


def apply_negative_keys(project, payload, raw_names):
    warnings = set()
    by_slot = {model.index: (model, names) for model, names in zip(project.models, raw_names, strict=True)}
    accessories = {acc.index: acc for acc in project.accessories}
    switches = defaultdict(lambda: defaultdict(dict))
    for slot, kind, target, frame, name, values in signed_rows(payload):
        if kind == 2:
            add_global(project, accessories, target, frame, values, warnings)
        elif slot not in by_slot:
            warnings.add("Skipped MikuMikuStudio negative keys for unavailable model slots")
        elif kind == 3:
            add_switch(switches, by_slot[slot][0], target, frame, values, warnings)
        else:
            add_model_track(*by_slot[slot], kind, target, frame, name, values, warnings)
    for model in project.models:
        if changes := switches.get((model.index, "ik")):
            default = model.ik_keys[0].states if model.ik_keys else (1,) * len(model.constraints)
            model.ik_keys[:0] = stepped_rows(changes, default, IkKey)
        if changes := switches.get((model.index, "outside")):
            default = model.outside_keys[0].parents if model.outside_keys else ((-1, -1),) * len(model.outside_parents)
            model.outside_keys[:0] = stepped_rows(changes, default, OutsideKey)
        for track in (*model.bones, *model.morphs, model.visibility):
            if track and track[-1].frame < 0:
                track.sort(key=lambda key: key.frame)
    for track in (project.camera_keys, project.light_keys, *(acc.keys for acc in project.accessories)):
        track.sort(key=lambda key: key.frame)
    link_outside_bones(project.models)
    return sorted(warnings)
