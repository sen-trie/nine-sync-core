from functools import lru_cache
from struct import pack, unpack

from mathutils import Matrix, Vector

from ...common.animation import iter_fcurves
from ...pmm import curve_values
from ..leg_ik import SWAP, bezier_ease
from ..motion import track_bone


def translation_tracks(model, table, aliases, omitted):
    """Find IK controls whose rest basis mixes source translation axes."""
    for index in dict.fromkeys(model.constraints):
        if index in omitted or not 0 <= index < min(len(model.bone_names), len(model.bones)):
            continue
        keys = model.bones[index]
        if len(keys) < 2:
            continue
        bone = track_bone(table, index, model.bone_names[index], aliases)
        if bone is None:
            continue
        basis = bone.bone.matrix_local.to_3x3().transposed() @ SWAP
        if any(sum(abs(value) > 1e-4 for value in row) > 1 for row in basis):
            yield bone, basis, keys


def translation_segments(keys):
    """Find segments whose source easing cannot be assigned axis by axis."""
    for left, right in zip(keys, keys[1:]):
        if left.location == right.location or right.frame <= left.frame:
            continue
        curves = tuple(curve_values(*right.interpolation[i:i + 4]) for i in (0, 4, 8))
        if len(set(curves)) == 1 or all(x1 == y1 and x2 == y2 for x1, y1, x2, y2 in curves):
            continue
        yield left, right, curves


# Source key values and the numeric basis keep the fit reusable across resyncs,
# including for unchanged segments around an edited key or a rebuilt action.
@lru_cache(maxsize=2048)
def segment_curves(first_frame, last_frame, first_location, last_location, curves, basis_rows, scale):
    """Approximate the converted trajectory with cubics whose time coordinate is linear."""
    basis = Matrix(basis_rows)
    start = Vector(first_location)
    end = Vector(last_location)
    delta = end - start
    span = last_frame - first_frame
    tolerance = max(1e-6, delta.length * scale * 0.0002)

    def sample(t):
        source = start + Vector(delta[i] * bezier_ease(*curves[i], t) for i in range(3))
        return (basis @ source) * scale

    def refine(a, b, pa, pb, depth):
        third = (b - a) / 3
        rhs_a = 27 * sample(a + third) - 8 * pa - pb
        rhs_b = 27 * sample(b - third) - pa - 8 * pb
        handle_a = (2 * rhs_a - rhs_b) / 18
        handle_b = (2 * rhs_b - rhs_a) / 18
        def within_tolerance(factor):
            inverse = 1 - factor
            fit = (inverse ** 3 * pa + 3 * inverse ** 2 * factor * handle_a
                   + 3 * inverse * factor ** 2 * handle_b + factor ** 3 * pb)
            return (sample(a + (b - a) * factor) - fit).length <= tolerance

        mid = (a + b) / 2
        # Blender stores key coordinates as floats. Subdivide only at a distinct
        # time the F-curve can represent, including on long and signed timelines.
        split_frame, = unpack("f", pack("f", first_frame + mid * span))
        mid = (split_frame - first_frame) / span
        if depth == 8 or (b - a) * span <= 0.04 or not a < mid < b or all(
            within_tolerance(factor) for factor in (0.125, 0.5, 0.875)
        ):
            yield (first_frame + a * span, pa), (first_frame + (a + third) * span, handle_a), (
                first_frame + (b - third) * span, handle_b), (first_frame + b * span, pb)
            return
        pm = sample(mid)
        yield from refine(a, mid, pa, pm, depth + 1)
        yield from refine(mid, b, pm, pb, depth + 1)

    return tuple(refine(0.0, 1.0, (basis @ start) * scale, (basis @ end) * scale, 0))


def correct_ik_translation(armature, model, table, aliases, omitted, scale):
    animation = armature.animation_data
    if animation is None or animation.action is None:
        return
    segments = {}
    for bone, basis, keys in translation_tracks(model, table, aliases, omitted):
        path = bone.path_from_id("location")
        basis_rows = tuple(tuple(row) for row in basis)
        for left, right, curves in translation_segments(keys):
            spans = segments.setdefault(path, [])
            spans.extend(segment_curves(left.frame, right.frame, left.location, right.location,
                                        curves, basis_rows, scale))
    if not segments:
        return

    location_curves = {}
    for curve in iter_fcurves(animation.action, animation.action_slot):
        path = curve.data_path
        if path in segments:
            location_curves.setdefault((path, curve.array_index), curve)

    for path, spans in segments.items():
        sample_values = {frame: value for a, _, _, b in spans for frame, value in (a, b)}
        outgoing = {a[0]: handle for a, handle, _, _ in spans}
        incoming = {b[0]: handle for _, _, handle, b in spans}
        for axis in range(3):
            curve = location_curves.get((path, axis))
            if curve is None:
                continue
            points = curve.keyframe_points
            samples = sample_values.keys() - {point.co.x for point in points}
            if samples:
                points.add(len(samples))
                for point, frame in zip(points[-len(samples):], sorted(samples)):
                    point.co = (frame, sample_values[frame][axis])
                    point.type = "BREAKDOWN"
            for point in points:
                if (handle := outgoing.get(point.co.x)) is not None:
                    point.interpolation = "BEZIER"
                    point.handle_right_type = "FREE"
                    point.handle_right = (handle[0], handle[1][axis])
                if (handle := incoming.get(point.co.x)) is not None:
                    point.handle_left_type = "FREE"
                    point.handle_left = (handle[0], handle[1][axis])
            curve.update()
