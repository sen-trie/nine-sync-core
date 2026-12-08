import math
from bisect import bisect_right
from copy import copy
from itertools import chain

import bpy
import numpy as np
from mathutils import Vector
from mathutils.interpolate import poly_3d_calc

from ...common.scene_utils import find_armature, model_key, pose_bone_name
from ..frames import internal_frames, restore_scene_frame


DEPTH_PROBES = ((.50, .50), (.47, .50), (.53, .50), (.50, .46), (.50, .54))
RASTER_ALPHA_CUTOFF = 0.004


def screen_dimensions(scene):
    render = scene.render
    return tuple(max(1, value * render.resolution_percentage // 100)
                 for value in (render.resolution_x, render.resolution_y))


def depth_visible(obj, graph, hidden_roots):
    if obj.evaluated_get(graph).hide_render:
        return False
    obj = obj.original
    while obj is not None:
        if obj in hidden_roots:
            return False
        obj = obj.parent
    return True


# The base PMX texture uses wrapped linear sampling. Cache the alpha plane for
# the current bake so successive ray hits do not reread Blender's image buffer.
def texture_alpha(image, uv, images):
    if image not in images:
        width, height = image.size
        pixels = np.empty(width * height * 4, dtype=np.float32)
        image.pixels.foreach_get(pixels)
        images[image] = pixels[3::4].copy().reshape(height, width)
    alpha = images[image]
    height, width = alpha.shape
    x, y = uv.x * width - 0.5, uv.y * height - 0.5
    left, bottom = math.floor(x), math.floor(y)
    u, v = x - left, y - bottom
    a = alpha[bottom % height, left % width] * (1 - u) + alpha[bottom % height, (left + 1) % width] * u
    b = alpha[(bottom + 1) % height, left % width] * (1 - u) + alpha[(bottom + 1) % height, (left + 1) % width] * u
    return a * (1 - v) + b * v


# Work from the evaluated PMX face and its UV loops. For unsupported material
# graphs or geometry without a corresponding face, keep the geometric hit.
def raster_hit(obj, graph, face_index, position, matrix, images):
    if obj.type != "MESH":
        return True
    mesh = obj.evaluated_get(graph).data
    if not 0 <= face_index < len(mesh.polygons):
        return True
    if len(mesh.polygons) != len(obj.original.data.polygons):
        return True
    face = mesh.polygons[face_index]
    materials = mesh.materials
    material = materials[face.material_index] if face.material_index < len(materials) else None
    nodes = getattr(getattr(material, "node_tree", None), "nodes", {})
    shader = nodes.get("mmd_shader")
    alpha_socket = shader.inputs.get("Alpha") if shader else None
    if alpha_socket is None or alpha_socket.is_linked:
        return True
    alpha = alpha_socket.default_value
    if alpha < RASTER_ALPHA_CUTOFF:
        return False
    texture = nodes.get("mmd_base_tex")
    image = getattr(texture, "image", None)
    base_alpha = shader.inputs.get("Base Alpha")
    uv_layer = mesh.uv_layers.active
    if (image is None or base_alpha is None or not base_alpha.is_linked or base_alpha.links[0].from_node != texture
            or image.alpha_mode == "NONE" or image.depth != 32 or image.channels != 4
            or image.source not in {"FILE", "GENERATED"} or not all(image.size) or uv_layer is None):
        return True
    local_hit = matrix.inverted_safe() @ position
    weights = poly_3d_calc([mesh.vertices[index].co for index in face.vertices], local_hit)
    uv = Vector((0.0, 0.0))
    for loop, weight in zip(face.loop_indices, weights, strict=True):
        uv += uv_layer.uv[loop].vector * weight
    return alpha * texture_alpha(image, uv, images) >= RASTER_ALPHA_CUTOFF


def ray_depth(scene, graph, origin, direction, forward, near, far, hidden_roots, images):
    forward_rate = forward.dot(direction)
    limit = (far - near) / forward_rate
    remaining = limit
    start = origin.copy()
    while remaining > 0:
        hit, position, _, face_index, obj, matrix = scene.ray_cast(graph, origin, direction, distance=remaining)
        if not hit:
            break
        if depth_visible(obj, graph, hidden_roots) and raster_hit(obj, graph, face_index, position, matrix, images):
            return min(far, near + forward.dot(position - start))
        # World positions are float32. Step beyond the hit even far from the origin.
        advance = max(1e-6, max(map(abs, position)) * 2e-7)
        origin = position + direction * advance
        remaining = limit - direction.dot(origin - start)
    # The cleared depth buffer linearizes to the far plane.
    return far


def screen_focus_depth(scene, graph, camera, view, hidden_roots, images=None):
    if images is None:
        images = {}
    data = camera.data
    near = max(view.near, data.clip_start)
    far = max(near, data.clip_end)
    corners = data.view_frame(scene=scene)
    left, right = min(v.x for v in corners), max(v.x for v in corners)
    bottom, top = min(v.y for v in corners), max(v.y for v in corners)
    width, height = screen_dimensions(scene)
    rotation = view.inverse_rotation.inverted()
    depths = []
    for u, v in DEPTH_PROBES:
        # Studio uses point-filtered depth. Aim each ray at the sampled pixel center.
        x = left + (right - left) * ((math.floor(u * width) + .5) / width)
        y = top - (top - bottom) * ((math.floor(v * height) + .5) / height)
        if data.type == "ORTHO":
            direction = view.forward
            origin = view.eye + rotation @ Vector((x, y, -near))
        else:
            direction = (rotation @ Vector((x, y, corners[0].z))).normalized()
            origin = view.eye + direction * (near / view.forward.dot(direction))
        depths.append(ray_depth(scene, graph, origin, direction, view.forward, near, far, hidden_roots, images))
    return math.fsum(depths) / len(depths)


class FocusView:
    def __init__(self, camera, scale):
        self.eye = camera.matrix_world.translation
        rotation = camera.matrix_world.to_quaternion()
        self.forward = rotation @ Vector((0, 0, -1))
        self.inverse_rotation = rotation.inverted()
        self.tan_half_fov = camera.data.sensor_height / (2.0 * camera.data.lens)
        self.near = 0.5 * scale
        self.scale = scale

    def depth(self, point):
        return self.forward.dot(point - self.eye)

    def project(self, point):
        x, y, neg_z = self.inverse_rotation @ (point - self.eye)
        if -neg_z <= self.near:
            return None
        height = -neg_z * self.tan_half_fov
        return x / (height * 16 / 9), y / height

    def score(self, head, center):
        up = head - center
        feet, top = center - up, head + 0.15 * up
        height = (top - feet).length
        if height <= 0.001 * self.scale:
            return 0.0
        inside = 0
        for sample in range(7):
            point = self.project(feet.lerp(top, sample / 6))
            if point is not None and max(map(abs, point)) <= 1:
                inside += 1
        if not inside:
            return 0.0
        z = max(self.near, self.depth(feet.lerp(top, 0.5)))
        size = min(height / (2 * z * self.tan_half_fov), 1.5)
        projected = self.project(head) or self.project(center)
        centrality = 0.0
        if projected is not None:
            x, y = (min(2, abs(axis)) for axis in projected)
            centrality = math.exp(-(x * x + 0.5 * y * y) / 0.6)
        return size ** 1.5 * (inside / 7) * (0.3 + 0.7 * centrality)


def smoothstep(value):
    u = min(1.0, max(0.0, value))
    return u * u * (3 - 2 * u)


class AutomaticFocus:
    def __init__(self):
        self.last_view = None
        self.selected = None
        self.inverse_depth = 0.0
        self.rack_start = 0.0
        self.rack_from = 0.0

    def update(self, time, view, subjects):
        # The bake advances at a fixed cadence, so only camera moves can cut here.
        previous = self.last_view
        shown = 1.0 / self.inverse_depth if self.inverse_depth > 0 else 0.0
        cut = previous is None or (
            (view.eye - previous.eye).length > max(3.0 * view.scale, 0.3 * shown)
            or view.forward.dot(previous.forward) < 0.94
        )
        self.last_view = view
        scores = {index: view.score(head, center) for index, (head, center) in subjects.items()}
        selected = max(scores, key=scores.get, default=None)
        if selected is None or scores[selected] <= 0:
            self.selected, self.inverse_depth = None, 0.0
            return view.depth(next(iter(subjects.values()))[0]) if subjects else 0.0
        if not cut and scores.get(self.selected, 0) >= 0.7 * scores[selected]:
            selected = self.selected
        goal = 1.0 / max(view.near, view.depth(subjects[selected][0]))
        if cut or self.selected is None:
            self.rack_start, self.rack_from = time - 0.35, goal
        elif selected != self.selected:
            self.rack_start, self.rack_from = time, self.inverse_depth
        self.selected = selected
        step = smoothstep((time - self.rack_start) / 0.35)
        self.inverse_depth = (1 - step) * self.rack_from + step * goal
        return 1.0 / self.inverse_depth


def focus_distance(keys, index, frame, auto_depth, target_depth, scale):
    def segment(i):
        key = keys[i]
        if key.mode == "target":
            return target_depth(key.target - 1, key.bone) or auto_depth
        if key.mode == "auto":
            return auto_depth
        distance = key.distance
        if i + 1 < len(keys) and keys[i + 1].mode == "manual":
            following = keys[i + 1]
            u = min(1.0, max(0.0, (frame - key.frame) / (following.frame - key.frame)))
            distance += u * (following.distance - distance)
        return distance * scale

    key = keys[index]
    result = segment(index)
    elapsed = frame - key.frame
    if (index and 0 <= elapsed < key.transition
            and (key.mode != "manual" or keys[index - 1].mode != "manual")):
        previous = segment(index - 1)
        if result <= 0 or previous <= 0:
            return max(result, previous)
        u = smoothstep(elapsed / key.transition)
        return 1.0 / ((1 - u) / previous + u / result)
    return result


class FocusSubject:
    def __init__(self, model, armature):
        self.armature = armature
        # Studio's subject list uses the project toggle. VMD display keys affect drawing.
        self.track_for_focus = model.studio_kind == "character" and model.studio_visible
        self.center = pose_bone_name(armature, "センター")
        self.head = pose_bone_name(armature, "頭")
        self.upper = pose_bone_name(armature, "上半身2") or pose_bone_name(armature, "上半身")

    def points(self, graph, scale):
        armature = self.armature.evaluated_get(graph)
        bones = armature.pose.bones
        matrix = armature.matrix_world
        if self.center:
            center = matrix @ bones[self.center].head
        else:
            center = matrix @ bones[0].head if bones else Vector((0, 0, 0))
            center.z += 10 * scale
        head = matrix @ bones[self.head].head if self.head else center + Vector((0, 0, 8 * scale))
        upper = matrix @ bones[self.upper].head if self.upper else center + Vector((0, 0, 4 * scale))
        return {"center": center, "head": head, "upperBody": upper}

# Studio eases every focus pull involving a dynamic mode in reciprocal depth.
def focus_transition_windows(keys):
    for index, (previous, key) in enumerate(zip(keys, keys[1:]), start=1):
        modes = {previous.mode, key.mode}
        if key.transition <= 0 or modes == {"manual"}:
            continue
        stop = key.frame + key.transition
        if index + 1 < len(keys):
            stop = min(stop, keys[index + 1].frame)
        yield key.frame, stop, modes == {"manual", "target"}


def focus_transition_samples(keys, start, end, cadence):
    subdivisions = min(4, math.ceil(120 / cadence))
    if subdivisions == 1:
        return set()
    return {
        tick / subdivisions
        for left, right, _ in focus_transition_windows(keys)
        for tick in range(max(start, left) * subdivisions + 1,
                          math.ceil(min(end, right) * subdivisions))
        if tick % subdivisions
    }


def sample_focus(scene, camera, project, settings, start, end, scale, cadence):
    rows = {row.key: row for row in settings.targets}
    targets = {key.target - 1 for key in project.focus_keys if key.mode == "target"}
    subjects = {}
    visibility_tracks = {}
    for model in project.models:
        row = rows.get(model_key(model))
        root = row.target if row is not None else None
        if root is not None and any(not key.visible for key in model.visibility):
            visibility_tracks[root] = ([key.frame for key in model.visibility], model.visibility)
        if model.studio_kind != "character" and model.index not in targets:
            continue
        armature = find_armature(root) if root is not None else None
        if armature is not None:
            subjects[model.index] = FocusSubject(model, armature)
    automatic = AutomaticFocus()
    keys = project.focus_keys
    key_frames = [key.frame for key in keys]
    # Keep a left-hand sample at abrupt focus switches so interpolation between
    # the regular samples doesn't start pulling focus before its source key.
    cuts = (key.frame - 0.05 for previous, key in zip(keys, keys[1:])
            if not key.transition and (previous.mode != "manual" or key.mode != "manual"))
    extra_frames = focus_transition_samples(keys, start, end, cadence)
    frames = sorted(set(chain(range(start, end + 1), cuts)) | extra_frames)
    values = []
    images = {}
    before = scene.frame_current, scene.frame_subframe
    with internal_frames():
        try:
            for frame in frames:
                whole = math.floor(frame)
                scene.frame_set(whole, subframe=frame - whole)
                graph = bpy.context.evaluated_depsgraph_get()
                camera_eval = camera.evaluated_get(graph)
                view = FocusView(camera_eval, scale)
                points = {index: subject.points(graph, scale) for index, subject in subjects.items()}
                visible = {index: (points[index]["head"], points[index]["center"])
                           for index, subject in subjects.items() if subject.track_for_focus}
                # Extra samples can use automatic fallback without advancing its
                # history between the established frame and cut evaluations.
                tracker = copy(automatic) if frame in extra_frames else automatic
                auto_depth = tracker.update(frame / cadence, view, visible)
                auto_depth = auto_depth if auto_depth > view.near else 0.0

                def target_depth(target, bone):
                    subject = points.get(target)
                    z = view.depth(subject[bone]) if subject else 0.0
                    return z if z > view.near else 0.0

                index = max(0, bisect_right(key_frames, frame) - 1)
                depth = focus_distance(keys, index, frame, auto_depth, target_depth, scale)
                if depth <= view.near:
                    hidden = {root for root, (times, track) in visibility_tracks.items()
                              if not track[max(0, bisect_right(times, frame) - 1)].visible}
                    depth = screen_focus_depth(scene, graph, camera_eval, view, hidden, images)
                values.append(depth)
        finally:
            restore_scene_frame(scene, *before)
    return frames, values
