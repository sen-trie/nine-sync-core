import math
from bisect import bisect_right
from typing import NamedTuple

from ...common.animation import is_bridge_action, iter_fcurves
from ...common.rigify_map import LIMB_OWNERS


class LimbSwitches(NamedTuple):
    groups: frozenset[str]
    keys: tuple[float, ...]
    steps: tuple[tuple[float, bool], ...]
    signature: tuple


def switch_curves(action, slot, paths, output):
    if action is None or action == output or is_bridge_action(action):
        return ()
    return tuple(curve for curve in iter_fcurves(action, slot)
                 if curve.data_path in paths and not curve.mute and len(curve.keyframe_points))


def key_signature(curve):
    return (
        curve.data_path, curve.extrapolation,
        tuple((tuple(k.co), tuple(k.handle_left), tuple(k.handle_right),
               k.interpolation, k.easing, k.amplitude, k.back, k.period)
              for k in curve.keyframe_points),
    )


# The affine part of the NLA time map, including repeats, trims and reverse playback.
def strip_key_times(strip, times):
    length = strip.action_frame_end - strip.action_frame_start
    if length <= 0:
        return ()
    mapped = []
    for time in times:
        offset = (strip.action_frame_end - time if strip.use_reverse
                  else time - strip.action_frame_start)
        if 0 <= offset <= length:
            for cycle in range(math.ceil(strip.repeat)):
                frame = strip.frame_start + (cycle * length + offset) * strip.scale
                if strip.frame_start <= frame <= strip.frame_end:
                    mapped.append(frame)
    return mapped


def time_curve(strip):
    return next((curve for curve in strip.fcurves
                 if curve.data_path == "strip_time" and not curve.mute
                 and (curve.keyframe_points or curve.sampled_points or curve.modifiers)), None)


def bezier_turns(left, right):
    # Split the interval at the extrema in action time so each piece can be inverted.
    # Blender shortens handles that extend past their neighboring key at evaluation.
    start, end = left.co, right.co
    span = end.x - start.x
    if span <= 0:
        return ()
    h1, h2 = left.handle_right - start, right.handle_left - end
    p1 = start + h1 * min(1.0, span / abs(h1.x)) if h1.x else left.handle_right
    p2 = end + h2 * min(1.0, span / abs(h2.x)) if h2.x else right.handle_left
    a, b, c = p1.y - start.y, p2.y - p1.y, end.y - p2.y
    quadratic, linear = a - 2 * b + c, 2 * (b - a)
    if abs(quadratic) < 1e-10:
        roots = (-a / linear,) if abs(linear) >= 1e-10 else ()
    else:
        discriminant = linear * linear - 4 * quadratic * a
        roots = tuple((-linear + sign * math.sqrt(discriminant)) / (2 * quadratic)
                      for sign in (-1, 1)) if discriminant > 0 else ()
    return tuple((1 - t)**3 * start.x + 3 * (1 - t)**2 * t * p1.x
                 + 3 * (1 - t) * t**2 * p2.x + t**3 * end.x
                 for t in roots if 0 < t < 1)


def time_segments(curve, start, end):
    points = list(curve.keyframe_points)
    frames = {start, end} | {key.co.x for key in points if start < key.co.x < end}
    frames.update(point.co.x for point in curve.sampled_points if start < point.co.x < end)
    jumps, nonmonotone = set(), set()
    for left, right in zip(points, points[1:]):
        if right.co.x <= start or left.co.x >= end:
            continue
        if left.interpolation == "CONSTANT" and left.co.y != right.co.y:
            jumps.add(right.co.x)
        elif left.interpolation == "BEZIER":
            frames.update(t for t in bezier_turns(left, right) if start < t < end)
        elif left.interpolation in {"BACK", "BOUNCE", "ELASTIC"}:
            # These easings can cross the same action time several times.
            nonmonotone.add((max(start, left.co.x), min(end, right.co.x)))
    return sorted(frames), jumps, nonmonotone


def strip_thresholds(strip, keys, changes, low, high):
    if not strip.use_animated_time_cyclic:
        for key in keys[bisect_right(keys, low):bisect_right(keys, high)]:
            yield key, key in changes, True
        return
    start = strip.action_frame_start
    period = strip.action_frame_end - start
    if period <= 0:
        return
    # Blender evaluates cyclic strip time as fmod(time - action start, period).
    first, last = math.floor((low - start) / period), math.floor((high - start) / period)
    if last - first > 4096:
        return  # Dense cycle wraps fall back to ordinary bake samples.
    for cycle in range(first, last + 1):
        boundary = start + cycle * period
        if cycle and low <= boundary <= high:
            # At a negative multiple, the exact remainder is on the lower-time side.
            yield boundary, True, cycle > 0
        center = boundary + period if cycle < 0 else boundary
        for key in keys:
            if ((-period < key <= 0 if cycle < 0 else 0 <= key < period)
                    and low <= center + key <= high
                    and (key != 0 or center == start)):
                yield center + key, key in changes, True


def animated_strip_events(strip, curves, keys, changes):
    curve = time_curve(strip)
    if curve is None:
        return (), ()
    frames, jumps, nonmonotone = time_segments(curve, strip.frame_start, strip.frame_end)
    samples, steps = set(frames), set()
    # Arbitrary F-curve modifiers can create extrema between the authored keys.
    # Use normal evaluated bake samples for modified time curves.
    if any(not modifier.mute for modifier in curve.modifiers):
        return samples, steps
    for left, right in zip(frames, frames[1:]):
        if (left, right) in nonmonotone:
            continue
        start, end = curve.evaluate(left), curve.evaluate(right)
        if start == end:
            continue
        if right in jumps:
            period = strip.action_frame_end - strip.action_frame_start
            if strip.use_animated_time_cyclic and period > 0:
                start = math.fmod(start - strip.action_frame_start, period)
                end = math.fmod(end - strip.action_frame_start, period)
            if any(switch.evaluate(start) != switch.evaluate(end) for switch in curves):
                steps.add((right, False))
            continue
        low, high = sorted((start, end))
        for value, hard, high_inclusive in strip_thresholds(strip, keys, changes, low, high):
            def on_high(time):
                observed = curve.evaluate(time)
                return observed >= value if high_inclusive else observed > value

            initial = on_high(left)
            if initial == on_high(right):
                continue
            a, b = left, right
            while b - a > 0.00001:
                mid = (a + b) * 0.5
                if on_high(mid) == initial:
                    a = mid
                else:
                    b = mid
            reverse = (end < start) == high_inclusive
            frame = a if hard and reverse else b
            samples.add(frame)
            if hard:
                steps.add((frame, reverse))
    return samples, steps


def nla_switch_strips(strips, paths, output):
    for strip in strips:
        if strip.mute:
            continue
        if strip.type == "META":
            yield from nla_switch_strips(strip.strips, paths, output)
        elif strip.type == "CLIP":
            curves = switch_curves(strip.action, strip.action_slot, paths, output)
            if curves:
                yield strip, curves


def limb_switches(rig, output=None, *, sample_times=True, solved_legs=False):
    anim = rig.animation_data
    paths = {}
    static_values = {}
    for group, owner in LIMB_OWNERS.items():
        bone = rig.pose.bones.get(owner)
        if bone is None:
            continue
        for prop in ("IK_FK", "pole_vector"):
            if prop in bone:
                path = bone.path_from_id() + '["' + prop + '"]'
                paths[path] = group
                if not (solved_legs and group in ("LEG_L", "LEG_R") and prop == "IK_FK"):
                    static_values[path] = float(bone[prop])
    groups, keys, steps = set(), set(), set()
    signature = []

    def add(curves, strip=None):
        groups.update(paths[curve.data_path] for curve in curves if curve.data_path.endswith('["IK_FK"]'))
        for curve in curves:
            static_values.pop(curve.data_path, None)
        if not sample_times:
            return
        times, changes = set(), set()
        for curve in curves:
            points = list(curve.keyframe_points)
            times.update(k.co.x for k in points)
            changes.update(b.co.x for a, b in zip(points, points[1:])
                           if a.interpolation == "CONSTANT" and a.co.y != b.co.y)
        if strip is not None and strip.use_animated_time:
            samples, cuts = animated_strip_events(strip, curves, sorted(times), changes)
            keys.update(samples)
            steps.update(cuts)
        else:
            if strip is not None:
                times = strip_key_times(strip, times)
                changes = strip_key_times(strip, changes)
            keys.update(times)
            reverse = strip is not None and strip.use_reverse
            steps.update((frame, reverse) for frame in changes)

    active = switch_curves(anim.action, anim.action_slot, paths, output) if anim else ()
    if active:
        add(active)
        signature.append(("active", anim.action_blend_type, anim.action_influence,
                          tuple(key_signature(curve) for curve in active)))
    if anim and anim.use_nla:
        solo = any(track.is_solo for track in anim.nla_tracks)
        for track in anim.nla_tracks:
            if track.mute or (solo and not track.is_solo):
                continue
            for strip, curves in nla_switch_strips(track.strips, paths, output):
                add(curves, strip)
                signature.append((
                    "strip", strip.frame_start, strip.frame_end, strip.action_frame_start, strip.action_frame_end,
                    strip.scale, strip.repeat, strip.use_reverse, strip.use_animated_time,
                    None if strip.use_animated_time else strip.strip_time,
                    None if strip.use_animated_influence else strip.influence,
                    strip.use_animated_influence, strip.blend_type, strip.extrapolation,
                    strip.blend_in, strip.blend_out, strip.use_auto_blend,
                    tuple(key_signature(curve) for curve in (*curves, *strip.fcurves)),
                ))
                if strip.use_animated_time:
                    timing = time_curve(strip)
                    signature.append(("animated strip timing", strip.use_animated_time_cyclic,
                                      None if timing is not None else strip.strip_time,
                                      tuple(tuple(p.co) for p in timing.sampled_points) if timing else (),
                                      tuple((m.type, m.mute) for m in timing.modifiers) if timing else ()))
    if anim:
        # Driven properties can change just by moving the playhead.
        for driver in anim.drivers:
            if not driver.mute:
                static_values.pop(driver.data_path, None)
    if static_values:
        signature.append(("static limb settings", tuple(static_values.items())))
    return LimbSwitches(frozenset(groups), tuple(sorted(keys)), tuple(sorted(steps)), tuple(signature))
