"""Fit native interpolation on large quaternion turns of PMX arm, twist and mother controls."""

from functools import lru_cache
from math import acos, cos, radians, sin, tan

import bpy
import numpy as np

from ...common.animation import BREAKDOWN_KEY
from ..leg_ik import bezier_ease
from ..motion import track_bone


TWIST_NAMES = {side + part for side in "左右" for part in ("腕捩", "手捩")}
ARM_NAMES = {side + part for side in "左右" for part in ("肩", "腕", "ひじ", "手首")}
MOTHER_NAME = "全ての親"
PMM_NAMES = ARM_NAMES | TWIST_NAMES | {MOTHER_NAME}
MIN_DOT = cos(radians(30))  # A 60-degree physical turn.
BEZIER = bpy.types.Keyframe.bl_rna.properties["interpolation"].enum_items["BEZIER"].value
FREE = bpy.types.Keyframe.bl_rna.properties["handle_left_type"].enum_items["FREE"].value


def twist_tracks(model, table, aliases, omitted):
    if not model.path.lower().endswith(".pmx"):
        return
    eligible = ARM_NAMES if model.name_addressed else PMM_NAMES
    for index, (name, keys) in enumerate(zip(model.bone_names, model.bones)):
        if name not in eligible or index in omitted or len(keys) < 2:
            continue
        bone = track_bone(table, index, name, aliases)
        if (bone is not None and bone.rotation_mode == "QUATERNION"
                and (name in ARM_NAMES or name == MOTHER_NAME or bone.mmd_bone.enabled_fixed_axis)):
            yield bone, keys


def twist_segments(keys):
    for left, right in zip(keys, keys[1:]):
        if left.rotation == right.rotation or right.frame <= left.frame:
            continue
        dot = abs(sum(a * b for a, b in zip(left.rotation, right.rotation)))
        length = sum(a * a for a in left.rotation) * sum(b * b for b in right.rotation)
        if length and dot * dot < MIN_DOT * MIN_DOT * length:
            yield left, right


@lru_cache(maxsize=512)
def twist_cubics(dot, easing, span):
    """Fit the chord fraction whose normalized quaternion follows the source arc."""
    angle = acos(dot)
    tolerance = radians(0.035) / (4 * tan(angle / 2))

    def sample(time):
        fraction = bezier_ease(*easing, time)
        weight = sin(angle * fraction)
        return weight / (weight + sin(angle * (1 - fraction)))

    def refine(start, end, first, last):
        width = end - start
        third = width / 3
        a = 27 * sample(start + third) - 8 * first - last
        b = 27 * sample(end - third) - first - 8 * last
        control_a, control_b = (2 * a - b) / 18, (2 * b - a) / 18

        def accurate(t):
            u = 1 - t
            fitted = u ** 3 * first + 3 * u * u * t * control_a + 3 * u * t * t * control_b + t ** 3 * last
            return abs(sample(start + t * width) - fitted) <= tolerance

        if width * span <= 0.04 or all(accurate(t) for t in (0.125, 0.25, 0.5, 0.75, 0.875)):
            yield (start, first), (start + third, control_a), (end - third, control_b), (end, last)
            return
        middle = (start + end) / 2
        value = sample(middle)
        yield from refine(start, middle, first, value)
        yield from refine(middle, end, value, last)

    return tuple(refine(0.0, 1.0, 0.0, 1.0))


def correct_twist_easing(armature, model, table, aliases, omitted):
    tracks = [(bone.path_from_id("rotation_quaternion"), tuple(twist_segments(keys)))
              for bone, keys in twist_tracks(model, table, aliases, omitted)]
    if not any(segments for _, segments in tracks):
        return
    animation = armature.animation_data
    if animation is None or animation.action is None:
        return
    slot = animation.action_slot
    bags = [bag for layer in animation.action.layers for strip in layer.strips
            for bag in getattr(strip, "channelbags", ()) if slot is None or bag.slot_handle == slot.handle]
    for path, segments in tracks:
        if not segments:
            continue
        channels = [None] * 4
        for bag in bags:
            for axis in range(4):
                curve = bag.fcurves.find(path, index=axis)
                if curve is not None:
                    channels[axis] = curve
        if any(curve is None for curve in channels):
            continue
        coords = [key_coordinates(curve) for curve in channels]
        keyed = [{frame: i for i, frame in enumerate(values[:, 0])} for values in coords]
        fits = [[] for _ in channels]
        for left, right in reversed(segments):
            start, end = left.frame, right.frame
            if any(start not in points or end not in points for points in keyed):
                continue
            bounds = [(points[start], points[end]) for points in keyed]
            dot = sum(float(values[i, 1]) * float(values[j, 1])
                      for values, (i, j) in zip(coords, bounds, strict=True))
            if not 0 <= dot < MIN_DOT:
                continue
            spans = np.asarray(twist_cubics(dot, tuple(right.interpolation[12:16]), end - start))
            for channel_fits, (i, j) in zip(fits, bounds, strict=True):
                channel_fits.append((i, j, spans))
        for curve, values, channel_fits in zip(channels, coords, fits, strict=True):
            if channel_fits:
                write_twist_segments(curve, values, channel_fits)


def key_coordinates(curve):
    points = curve.keyframe_points
    values = np.empty(2 * len(points), dtype=np.float32)
    points.foreach_get("co", values)
    return values.reshape(-1, 2)


def write_twist_segments(curve, coords, fits):
    """Append fitted knots once and preserve both handles on unaffected segments."""
    points = curve.keyframe_points
    authored = len(coords)
    added = sum(len(spans) - 1 for _, _, spans in fits)
    if added:
        points.add(added)

    size = authored + added
    co = np.empty((size, 2), dtype=np.float32)
    co[:authored] = coords
    left = np.empty_like(co)
    right = np.empty_like(co)
    interpolation, left_type, right_type, key_type = (np.empty(size, dtype=np.int32) for _ in range(4))
    fields = (
        ("handle_left", left), ("handle_right", right), ("interpolation", interpolation),
        ("handle_left_type", left_type), ("handle_right_type", right_type), ("type", key_type),
    )
    for name, buffer in fields:
        points.foreach_get(name, buffer.ravel())

    slot = authored
    for first, last, spans in fits:
        stop = slot + len(spans) - 1
        fitted = coords[first] + spans * (coords[last].astype(np.float64) - coords[first])
        co[slot:stop] = fitted[1:, 0]
        right[slot:stop], right[first] = fitted[1:, 1], fitted[0, 1]
        left[slot:stop], left[last] = fitted[:-1, 2], fitted[-1, 2]
        interpolation[first] = BEZIER
        right_type[first] = left_type[last] = FREE
        slot = stop

    interpolation[authored:] = BEZIER
    left_type[authored:] = right_type[authored:] = FREE
    key_type[authored:] = BREAKDOWN_KEY
    points.foreach_set("co", co.ravel())
    for name, buffer in fields:
        points.foreach_set(name, buffer.ravel())
    curve.update()
