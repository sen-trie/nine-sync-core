"""Read the effective morph curves stored in a MikuMikuStudio PMM footer."""

import math
import re
import struct

from ..pmm import MorphCurveKey, MorphKey, PmmError, Reader


HEADER = struct.Struct("<4sHHI")
TRACK = struct.Struct("<BI")
ROW = struct.Struct("<i5dII")
U32 = struct.Struct("<I")
MORPH_ID = re.compile(rb"m([0-9]{1,7}):([0-9a-fA-F]{40})")
MAX_FLOAT = 3.4028234663852886e38


def read_track(reader, count):
    previous_frame, previous_weight = -1, 0.0
    previous_slope, previous_handle = 0.0, 0.0
    keys = []
    for frame, value, in_slope, out_slope, in_weight, out_weight, mode, tangent in reader.records(ROW, count):
        if (frame <= previous_frame or not abs(value) <= MAX_FLOAT
                or not math.isfinite(in_slope) or not math.isfinite(out_slope)
                or not .0001 <= in_weight <= .9999 or not .0001 <= out_weight <= .9999
                or previous_handle + in_weight > .9999 or mode > 2 or tangent > 4):
            raise PmmError("Invalid MikuMikuStudio morph curve key")
        if previous_frame < 0:
            if frame != 0:
                raise PmmError("MikuMikuStudio morph curve is missing its frame-zero key")
            key = MorphKey(frame, value)
        elif mode == 2:
            span = frame - previous_frame
            out_delta = previous_slope * previous_handle * span
            in_delta = -in_slope * in_weight * span
            if not (abs(previous_weight + out_delta) <= MAX_FLOAT and abs(value + in_delta) <= MAX_FLOAT):
                raise PmmError("MikuMikuStudio morph curve handles exceed the supported range")
            key = MorphCurveKey(frame, value, "BEZIER", (previous_handle, out_delta, in_weight, in_delta))
        elif mode == 0:
            key = MorphCurveKey(frame, value, "CONSTANT")
        else:
            key = MorphKey(frame, value)
        keys.append(key)
        previous_frame, previous_weight = frame, value
        previous_slope, previous_handle = out_slope, out_weight
    return keys


def apply_morph_curves(model, payload, names):
    reader = Reader(payload)
    magic, version, reserved, size = reader.unpack(HEADER)
    if (magic, version, reserved, size) != (b"MMSC", 1, 0, len(payload) - HEADER.size):
        raise PmmError("Invalid MikuMikuStudio morph curve record header")
    magic, version, reserved, count = reader.unpack(HEADER)
    if magic not in (b"MMSC", b"MDSC") or version != 1 or reserved or not 1 <= count <= len(names):
        raise PmmError("Invalid MikuMikuStudio morph curve payload header")
    tracks = {}
    for _ in range(count):
        size, = reader.unpack(U32)
        if not 43 <= size <= 49:
            raise PmmError("Invalid MikuMikuStudio morph curve binding")
        match = MORPH_ID.fullmatch(bytes(reader.raw(size)))
        if match is None:
            raise PmmError("Invalid MikuMikuStudio morph curve binding")
        index = int(match[1])
        if index >= len(names) or index in tracks or bytes.fromhex(match[2].decode()) != names[index].ljust(20, b"\0"):
            raise PmmError("MikuMikuStudio morph curve binding does not match the model")
        discrete, key_count = reader.unpack(TRACK)
        if discrete or not key_count:
            raise PmmError("Invalid MikuMikuStudio morph curve track")
        tracks[index] = read_track(reader, key_count)
    if reader.pos != len(payload):
        raise PmmError("Unexpected bytes in MikuMikuStudio morph curves")
    for index, keys in tracks.items():
        model.morphs[index] = keys
