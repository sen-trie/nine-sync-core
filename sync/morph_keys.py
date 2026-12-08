import bisect
import math

import numpy

from ..common.animation import create_fcurve, find_fcurve, iter_fcurves, rewrite_fcurve
from ..common.logger import log
from ..pmm import MorphCurveKey
from .motion import morph_track_moves
from .morphs import expand_group_morph, group_morph_table, uv_morph_table
from .uv_morphs import uv_key_name


def has_morph_curve(keys):
    return any(isinstance(key, MorphCurveKey) for key in keys)


def cubic(a, b, c, d, t):
    u = 1 - t
    return u**3 * a + 3 * u**2 * t * b + 3 * u * t**2 * c + t**3 * d


def sample_morph_segment(left, right, t):
    if not isinstance(right, MorphCurveKey):
        return left.weight + (right.weight - left.weight) * t
    if not right.handles or t == 0:
        return left.weight
    out_x, out_y, in_x, in_y = right.handles
    low, high = 0.0, 1.0
    for _ in range(40):
        mid = (low + high) / 2
        if cubic(0, out_x, 1 - in_x, 1, mid) < t:
            low = mid
        else:
            high = mid
    return cubic(left.weight, left.weight + out_y, right.weight + in_y, right.weight, (low + high) / 2)


class WeightTrack:
    def __init__(self, keys):
        self.keys = sorted(keys, key=lambda key: key.frame)
        self.frames = [key.frame for key in self.keys]

    def at(self, frame):
        index = bisect.bisect_right(self.frames, frame) - 1
        if index < 0:
            return self.keys[0].weight
        left = self.keys[index]
        if index + 1 == len(self.keys):
            return left.weight
        right = self.keys[index + 1]
        return sample_morph_segment(left, right, (frame - left.frame) / (right.frame - left.frame))


# Linear weight at many frames at once, clamped to the first and last key. Bit-identical
# to the scalar loop (see sample_morph in tests/support.py), without its cost of keys
# times frames.
def sample_morph_many(keys, frames):
    at = numpy.asarray(frames, dtype=numpy.float64)
    key_frames = numpy.array([k.frame for k in keys], dtype=numpy.float64)
    weights = numpy.array([k.weight for k in keys], dtype=numpy.float64)
    out = numpy.empty(len(at), dtype=numpy.float64)
    low = at <= key_frames[0]
    high = ~low & (at >= key_frames[-1])
    out[low] = weights[0]
    out[high] = weights[-1]
    inside = ~(low | high)
    if inside.any():
        x = at[inside]
        right = numpy.searchsorted(key_frames, x, side="left")
        left = right - 1
        span = key_frames[right] - key_frames[left]
        value = weights[left] + (weights[right] - weights[left]) * (x - key_frames[left]) / span
        out[inside] = value
    return out


# True when mmd_tools' morph binding drives this rig (Morph Tools > Bind): it unmutes the
# placeholder's first shape key, and its drivers then apply every morph, bone and
# material offsets of group morphs included, from the slider keys the VMD import sets.
# Reads only, unlike mmd_tools' placeholder(), which can add a shape key.
def morphs_bound(root):
    placeholder = next(
        (c for c in root.children if getattr(c, "mmd_type", "") == "PLACEHOLDER" and c.type == "MESH"),
        None,
    )
    keys = getattr(getattr(placeholder, "data", None), "shape_keys", None)
    return keys is not None and len(keys.key_blocks) > 0 and not keys.key_blocks[0].mute


# Groups morph tracks by the shape key they finally drive, expanding group morphs.
# Also returns the keys driven through groups and group offsets that are not shape
# keys (material, bone), which are skipped.
def collect_contributions(model, resolved, groups, uv_morphs):
    contributions = {}
    group_driven = set()
    skipped = []
    for name, mkeys in zip(model.morph_names, model.morphs):
        if not morph_track_moves(mkeys):
            continue
        target = resolved.get(name)
        if target is None:
            continue
        if target in groups:
            for kind, leaf, factor in expand_group_morph(groups, target, 1.0):
                if kind in ("vertex_morphs", "uv_morphs"):
                    contributions.setdefault((kind, leaf), []).append((mkeys, factor))
                    group_driven.add((kind, leaf))
                else:
                    skipped.append((name, kind, leaf, round(factor, 3)))
        elif target in uv_morphs:
            contributions.setdefault(("uv_morphs", target), []).append((mkeys, 1.0))
        else:
            contributions.setdefault(("vertex_morphs", target), []).append((mkeys, 1.0))
    return contributions, group_driven, skipped


def write_morph_curve(owner, block, path, keys, factor=1.0):
    curve = find_fcurve(owner, path, 0) or create_fcurve(owner, path, 0, "Morphs", keys[0].frame)
    if curve is None:
        return False
    weights = [key.weight * factor for key in keys]
    rewrite_fcurve(curve, [key.frame for key in keys], weights)
    low, high = min(weights), max(weights)
    for left, right, key in zip(curve.keyframe_points, curve.keyframe_points[1:], keys[1:]):
        if not isinstance(key, MorphCurveKey):
            continue
        left.interpolation = key.interpolation
        if key.handles:
            out_x, out_y, in_x, in_y = key.handles
            span = right.co.x - left.co.x
            left.handle_right_type = right.handle_left_type = "FREE"
            left.handle_right = (left.co.x + span * out_x, left.co.y + out_y * factor)
            right.handle_left = (right.co.x - span * in_x, right.co.y + in_y * factor)
            low = min(low, left.handle_right.y, right.handle_left.y)
            high = max(high, left.handle_right.y, right.handle_left.y)
    block.slider_min = min(block.slider_min, math.floor(low))
    block.slider_max = max(block.slider_max, math.ceil(high))
    curve.update()
    return True


def combine_morph_curves(items, frames):
    # Different Bézier time handles cannot be added as Blender cubic controls.
    # Approximate their sum with linear segments and keep authored steps.
    tracks = [(WeightTrack(keys), factor) for keys, factor in items]
    steps = {key.frame for track, _ in tracks for key in track.keys
             if isinstance(key, MorphCurveKey) and key.interpolation == "CONSTANT"}

    def weight(frame):
        return sum(track.at(frame) * factor for track, factor in tracks)

    points = [(frames[0], weight(frames[0]))]
    holds = set()

    def extend(start, left, end, right, depth=0):
        span = end - start
        if depth < 14 and span > .05:
            samples = [weight(start + span * fraction) for fraction in (.25, .5, .75)]
            if any(abs(actual - (left + (right - left) * fraction)) > .0001
                   for fraction, actual in zip((.25, .5, .75), samples)):
                middle = start + span * .5
                extend(start, left, middle, samples[1], depth + 1)
                extend(middle, samples[1], end, right, depth + 1)
                return
        points.append((end, right))

    for frame in frames[1:]:
        start, left = points[-1]
        right = weight(frame)
        if frame in steps:
            # Blender cannot keep two values at one time. Hold from just before
            # the step, with room for Blender's keyframe insertion tolerance.
            before = max(start, frame - max(.02, abs(frame) * 1.2e-7))
            if before > start:
                extend(start, left, before, weight(before))
            holds.add(len(points) - 1)
            points.append((frame, right))
        else:
            extend(start, left, frame, right)
    return points, holds


# Keys shape keys directly where mmd_tools' VMD import does not: group morph
# expansion and UV channels. Curves the importer already made are kept unless a
# group drives them, and keys driven by mmd_tools' own bindings are left to their
# drivers.
def ensure_morph_keys(hosts, model, resolved, root):
    groups = group_morph_table(root)
    contributions, group_driven, skipped = collect_contributions(
        model, resolved, groups, uv_morph_table(root)
    )
    written = []
    driven_skipped = []
    authored = {resolved[name]: keys for name, keys in zip(model.morph_names, model.morphs)
                if name in resolved and has_morph_curve(keys)}
    for host in hosts:
        keys = getattr(getattr(host, "data", None), "shape_keys", None)
        if keys is None:
            continue
        anim = keys.animation_data
        action = anim.action if anim else None
        existing = (
            {fc.data_path for fc in iter_fcurves(action, anim.action_slot)}
            if action is not None
            else set()
        )
        driven = {fc.data_path for fc in anim.drivers} if anim is not None else set()
        blocks = {block.name: block for block in keys.key_blocks}
        for name, track in authored.items():
            block = blocks.get(name)
            if block is None:
                continue
            path = block.path_from_id("value")
            if path not in driven and write_morph_curve(keys, block, path, track):
                existing.add(path)
                written.append(block.name)
        for (kind, leaf), items in contributions.items():
            block = blocks.get(leaf if kind == "vertex_morphs" else uv_key_name(leaf))
            if block is None:
                continue
            path = block.path_from_id("value")
            if path in driven:
                driven_skipped.append(leaf)
                continue
            if (kind, leaf) not in group_driven and path in existing:
                continue
            if len(items) == 1 and has_morph_curve(items[0][0]):
                if write_morph_curve(keys, block, path, *items[0]):
                    written.append(block.name)
                continue
            frames = sorted({k.frame for mkeys, _ in items for k in mkeys})
            holds = ()
            if any(has_morph_curve(track) for track, _ in items):
                points, holds = combine_morph_curves(items, frames)
                frames, values = zip(*points)
                block.slider_min = min(block.slider_min, math.floor(min(values)))
                block.slider_max = max(block.slider_max, math.ceil(max(values)))
            else:
                total = numpy.zeros(len(frames), dtype=numpy.float64)
                for mkeys, factor in items:
                    total = total + factor * sample_morph_many(mkeys, frames)
                low, high = block.slider_min, block.slider_max
                values = [min(max(float(v), low), high) for v in total]
            block.value = values[0]
            try:
                keys.keyframe_insert(data_path=path, frame=frames[0])
            except (RuntimeError, TypeError, ValueError) as error:
                log.warning("could not key shape key '%s': %s", block.name, error)
                continue
            anim = keys.animation_data
            action = anim.action if anim else None
            fcurve = (
                next(
                    (
                        fc
                        for fc in iter_fcurves(action, anim.action_slot)
                        if fc.data_path == path
                    ),
                    None,
                )
                if action
                else None
            )
            if fcurve is None:
                log.warning("could not create an fcurve for shape key '%s'", block.name)
                continue
            rewrite_fcurve(fcurve, frames, values)
            if holds:
                hold_frames = {float(numpy.float32(frames[index])) for index in holds}
                for point in fcurve.keyframe_points:
                    if point.co.x in hold_frames:
                        point.interpolation = "CONSTANT"
            written.append(block.name)
    if written:
        log.info(
            "keyed %d shape key(s) directly (group morph expansion, UV channels, or morphs mmd_tools skipped): %s",
            len(written),
            written[:20],
        )
    if driven_skipped:
        log.info(
            "shape keys driven by mmd_tools morph binding were left to their drivers: %s",
            sorted(set(driven_skipped))[:20],
        )
    if skipped and morphs_bound(root):
        log.info(
            "group morph bone/material offsets are applied by mmd_tools' morph binding from the keyed sliders: %s",
            skipped[:20],
        )
    elif skipped:
        log.warning(
            "group morph offsets that are not shape keys or UV morphs were not applied (material/bone); Bind morphs in mmd_tools' Morph Tools to apply them: %s",
            skipped[:20],
        )
    return written
