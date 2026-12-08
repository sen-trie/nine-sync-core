"""Single-precision matrix arithmetic for the stock MMD knee solve.

The arccosine algorithm and coefficients are adapted from
https://github.com/amd/win-libm/blob/master/acosf.c
Copyright (c) 2002-2019 Advanced Micro Devices, Inc.

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:
The above copyright notice and this permission notice shall be included in
all copies or substantial portions of the Software.
THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
THE SOFTWARE.
"""
from functools import lru_cache
from math import pi
from struct import Struct

import numpy as np


_FLOAT = Struct("<f")
_IDENTITY = (1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0)


def float32(value):
    return _FLOAT.unpack(_FLOAT.pack(value))[0]


def _dot3(a, b):
    f = float32
    return f(f(f(a[0]*b[0]) + f(a[1]*b[1])) + f(a[2]*b[2]))


def transform_point(point, columns):
    # The sampled hierarchy uses three affine columns with translation last.
    return tuple(float32(_dot3(point, column) + column[3])
                 for column in (columns[:4], columns[4:8], columns[8:]))


def _rotation_columns(quaternion):
    w, x, y, z = quaternion
    f = float32
    xx, yy, zz = f(x*x), f(y*y), f(z*z)
    xy, xz, yz = f(x*y), f(x*z), f(y*z)
    xw, yw, zw = f(x*w), f(y*w), f(z*w)
    return (
        (f(f(1 - 2*yy) - 2*zz), 2*f(xy-zw), 2*f(xz+yw)),
        (2*f(xy+zw), f(f(1 - 2*xx) - 2*zz), 2*f(yz-xw)),
        (2*f(xz-yw), 2*f(yz+xw), f(f(1 - 2*xx) - 2*yy)),
    )


@lru_cache(maxsize=32768)
def path_transform(pivots, samples):
    parent = _IDENTITY
    f = float32
    for pivot, (location, quaternion) in zip(pivots, samples):
        if location == (0.0, 0.0, 0.0) and quaternion == (1.0, 0.0, 0.0, 0.0):
            continue
        columns = _rotation_columns(quaternion)
        negative = (-pivot[0], -pivot[1], -pivot[2])
        offset = tuple(f(f(_dot3(negative, column) + loc) + position)
                       for column, loc, position in zip(columns, location, pivot))
        a, b, c = zip(*columns)
        parent = tuple(component for column in (parent[:4], parent[4:8], parent[8:])
                       for component in (_dot3(a, column), _dot3(b, column), _dot3(c, column),
                                         f(_dot3(offset, column) + column[3])))
    return parent


def dot(a, b):
    products = a * b
    return (products[:, 0] + products[:, 1]) + products[:, 2]


def rotate(points, matrices):
    products = points[:, :, None] * matrices[:, :3]
    return (products[:, 0] + products[:, 1]) + products[:, 2]


def transform(points, matrices):
    return rotate(points, matrices) + matrices[:, 3]


def compose(local, parent):
    terms = local[:, :, :, None] * parent[:, None, :3]
    result = (terms[:, :, 0] + terms[:, :, 1]) + terms[:, :, 2]
    result[:, 3] += parent[:, 3]
    return result


def local(matrix, pivot, offset):
    matrix[:, 3] = (rotate(-pivot, matrix) + offset) + pivot
    return matrix


def rotation(quaternions):
    w, x, y, z = quaternions.T
    xx, yy, zz = x*x, y*y, z*z
    xy, xz, yz = x*y, x*z, y*z
    xw, yw, zw = x*w, y*w, z*w
    matrix = np.empty((len(quaternions), 4, 3), np.float32)
    matrix[:, 0] = np.column_stack(((1 - 2*yy) - 2*zz, 2*(xy + zw), 2*(xz - yw)))
    matrix[:, 1] = np.column_stack((2*(xy - zw), (1 - 2*xx) - 2*zz, 2*(yz + xw)))
    matrix[:, 2] = np.column_stack((2*(xz + yw), 2*(yz - xw), (1 - 2*xx) - 2*yy))
    matrix[:, 3] = 0
    return matrix


def quaternion_product(a, b):
    w, x, y, z = a.T
    W, X, Y, Z = b.T
    return np.column_stack((
        ((-x*X - y*Y) - z*Z) + w*W,
        ((x*W + y*Z) - z*Y) + w*X,
        ((y*W - x*Z) + z*X) + w*Y,
        ((x*Y - y*X) + z*W) + w*Z,
    ))


def normalize(vectors):
    xx, yy, zz = (vectors * vectors).T
    # Stock's SIMD normalization sums the squared coordinates in a different
    # order for each output component. The resulting rounding can change the
    # pass at which an almost-aligned leg stops.
    length = np.sqrt(np.column_stack(((xx + yy) + zz, (yy + zz) + xx, (zz + xx) + yy)))
    scale = np.divide(np.float32(1), length, out=np.zeros_like(length), where=length != 0)
    return vectors * scale


def hinge(bend):
    angle = bend.astype(np.float32).astype(np.float64)
    cosine = np.cos(angle).astype(np.float32)
    sine = np.sin(angle).astype(np.float32)
    matrix = np.zeros((len(bend), 4, 3), dtype=np.float32)
    matrix[:, 0, 0] = 1
    matrix[:, 1, 1] = matrix[:, 2, 2] = cosine
    matrix[:, 1, 2], matrix[:, 2, 1] = sine, -sine
    trace = (1 + cosine) + cosine
    positive = trace > 0
    root = np.sqrt(np.where(positive, trace + 1, ((1 - cosine) - cosine) + 1))
    component = (2 * sine) * (np.float32(0.5) / root)
    quaternion = np.zeros((len(bend), 4), dtype=np.float32)
    quaternion[:, 0] = np.where(positive, root * 0.5, component)
    quaternion[:, 1] = np.where(positive, component, root * 0.5)
    return matrix, quaternion


P1, P2, P3, P4, Q1, Q2 = np.float32(
    [0.18416160696510069482, -0.0565298683201845212, -0.01338192889439258042,
     -0.00396137437848476485, 1.1049696152452029449, -0.83641127685420673191])
PI_OVER_TWO_TAIL = 6.123233995736766e-17


def acosf(x):
    magnitude = np.abs(x)
    transformed = magnitude >= 0.5
    r = np.where(transformed, (1 - magnitude) * 0.5, magnitude * magnitude)
    y = np.where(transformed, np.sqrt(r), magnitude)
    numerator = r*(P1 + (P2 + (P3 + P4*r)*r)*r)
    correction = numerator / (Q1 + Q2*r)
    high = (y.view(np.uint32) & 0xffff0000).view(np.float32)
    # The all-zero denominator is reachable at cosine 1; the answer is 0.
    total = y + high
    low = np.divide(r-high*high, total, out=np.zeros_like(y), where=total != 0)
    positive = 2*high + (2*low + (2*y)*correction)
    negative = (pi - 2*(y.astype(np.float64) + ((y*correction).astype(np.float64) - PI_OVER_TWO_TAIL))).astype(np.float32)
    central = ((pi/2) - (x.astype(np.float64) - (PI_OVER_TWO_TAIL - (x*correction).astype(np.float64)))).astype(np.float32)
    result = np.where(transformed, np.where(x < 0, negative, positive), central)
    return np.where(magnitude < 2**-26, np.float32(pi/2), result)


def solve(passes, inputs, limits):
    parent = inputs[:, :12].reshape((-1, 3, 4)).transpose((0, 2, 1))
    target = inputs[:, 12:15]
    thigh_pivot, knee_pivot, foot_pivot = np.split(inputs[:, 15:24], 3, axis=1)
    thigh_offset, knee_offset, foot_offset = np.split(inputs[:, 24:33], 3, axis=1)
    thigh_rot, knee_rot, foot_rot = np.split(inputs[:, 33:45].copy(), 3, axis=1)
    low, high, step_limit = limits

    thigh = compose(local(rotation(thigh_rot), thigh_pivot, thigh_offset), parent)
    knee_matrix = rotation(knee_rot)
    bend = np.arctan2(knee_matrix[:, 1, 2].astype(np.float64), knee_matrix[:, 2, 2].astype(np.float64))
    local_knee = local(knee_matrix, knee_pivot, knee_offset)
    knee = compose(local_knee, thigh)
    local_foot = local(rotation(foot_rot), foot_pivot, foot_offset)
    ankle = transform(foot_pivot, compose(local_foot, knee))
    hip = transform(thigh_pivot, thigh)

    # Each frame can finish at a different link. An aligned direction can
    # finish even when the ankle is still short of its target.
    active = np.arange(len(inputs))
    for iteration in range(passes):
        relaxed = iteration < passes // 2
        for at_thigh in (False, True):
            if not len(active):
                return thigh_rot, bend
            pivot = hip[active] if at_thigh else transform(knee_pivot[active], knee[active])
            start = normalize(ankle[active] - pivot)
            end = normalize(target[active] - pivot)
            difference = start - end
            keep = dot(difference, difference).astype(np.float64) >= 9e-8
            active, start, end = active[keep], start[keep], end[keep]
            if not len(active):
                return thigh_rot, bend

            world_axis = np.cross(start, end)
            joint_parent = (parent if at_thigh else thigh)[active]
            axis = np.column_stack([dot(row, world_axis) for row in joint_parent.transpose((1, 0, 2))[:3]])
            if not at_thigh and relaxed:
                axis[:, 0] = np.where(axis[:, 0] >= 0, 1, -1)
                axis[:, 1:] = 0
            else:
                axis = normalize(axis)

            valid = (axis != 0).any(axis=1)
            indices = active[valid]
            if not len(indices):
                continue
            axis, start, end = axis[valid], start[valid], end[valid]
            angle = acosf(np.clip(dot(start, end), -1, 1))
            cap = step_limit * (2 if at_thigh else 1)
            half = (np.minimum(angle.astype(np.float64), cap) * 0.5).astype(np.float32).astype(np.float64)
            swing = np.column_stack((np.cos(half).astype(np.float32),
                                     (np.sin(half)[:, None] * axis).astype(np.float32)))
            current_rot = (thigh_rot if at_thigh else knee_rot)[indices]
            updated_rot = quaternion_product(swing, current_rot)
            if at_thigh:
                thigh_rot[indices] = updated_rot
                thigh_matrix = local(rotation(updated_rot), thigh_pivot[indices], thigh_offset[indices])
                thigh[indices] = compose(thigh_matrix, parent[indices])
                hip[indices] = transform(thigh_pivot[indices], thigh[indices])
            else:
                matrix = rotation(updated_rot)
                adjusted = np.arctan2(matrix[:, 1, 2].astype(np.float64), matrix[:, 2, 2].astype(np.float64))
                adjusted = adjusted.astype(np.float32).astype(np.float64)
                if relaxed:
                    reflected_low = 2 * low - adjusted
                    adjusted = np.where((adjusted < low) & (reflected_low <= high), reflected_low, adjusted)
                    reflected_high = 2 * high - adjusted
                    adjusted = np.where((adjusted > high) & (reflected_high >= low), reflected_high, adjusted)
                adjusted = np.clip(adjusted, low, high)
                bend[indices] = adjusted
                knee_matrix, knee_rot[indices] = hinge(adjusted)
                local_knee[indices] = local(knee_matrix, knee_pivot[indices], knee_offset[indices])
            knee[indices] = compose(local_knee[indices], thigh[indices])
            ankle[indices] = transform(foot_pivot[indices], compose(local_foot[indices], knee[indices]))
    return thigh_rot, bend


@lru_cache(maxsize=8)
def solve_batch(passes, limits, inputs):
    # Held poses and repeated tracks often have the same solver inputs. Keep
    # the exact float bits in the key, including their coordinate origin.
    unique = tuple(dict.fromkeys(inputs))
    rows = np.frombuffer(b"".join(unique), dtype="<f4").reshape((-1, 45))
    quats, bends = solve(passes, rows, limits)
    results = {key: (tuple(quat), float(bend)) for key, quat, bend in zip(unique, quats.tolist(), bends)}
    return tuple(results[key] for key in inputs)
