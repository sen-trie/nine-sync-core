"""Import-only adapters for MMD Tools 4.5.14. No changes to the installed add-on."""
from collections import Counter
from contextlib import contextmanager
from copy import copy
from types import SimpleNamespace

import bpy

from .mmd_tools_link import mmd_module, mmd_tools_version_tuple
from .rigging.pmx_visibility import file_stamp


def _duplicate_pool(context, template, count, fallback):
    # MMD Tools configures each item after allocating the whole pool. Only
    # duplicate the initial blank body or joint, never an existing rig.
    world = context.scene.rigidbody_world
    if world is None or count < 2 or template.animation_data or template.constraints:
        return fallback(context, template, count)
    if template.mmd_type == "RIGID_BODY" and template.rigid_body and template.type == "MESH":
        group = world.collection
    elif template.mmd_type == "JOINT" and template.rigid_body_constraint and template.type == "EMPTY":
        group = world.constraints
    else:
        return fallback(context, template, count)

    collections = template.users_collection
    if group not in collections or context.collection not in collections:
        return fallback(context, template, count)
    result = [template]
    for _ in range(count - 1):
        clone = template.copy()
        if template.data:
            clone.data = template.data.copy()
        for collection in collections:
            # Linking to the scene can also link to the physics world.
            if clone.name not in collection.objects:
                collection.objects.link(clone)
        result.append(clone)
    return result


def _copy_offset(offset):
    # The cleaner rewrites index. The offset vector itself is read-only.
    item = type(offset)()
    item.index = offset.index
    item.offset = offset.offset
    return item


def _import_copy(pmx, source):
    """Isolate fields changed by the 4.5.14 cleaner and importer."""
    model = copy(source)
    # The cleaner replaces face tuples with fresh lists before remapping.
    model.faces = source.faces.copy()
    model.materials = [copy(m) for m in source.materials]
    model.morphs = [copy(m) for m in source.morphs]
    for morph in model.morphs:
        if isinstance(morph, (pmx.VertexMorph, pmx.UVMorph)):
            morph.offsets = [_copy_offset(offset) for offset in morph.offsets]
    model.vertices = source.vertices.copy()
    for i, vertex in enumerate(source.vertices):
        weight = vertex.weight
        if isinstance(weight.weights, pmx.BoneWeightSDEF) and weight.bones[0] > weight.bones[1]:
            # Import normalizes SDEF ordering by reversing the bones, swapping
            # the two offsets and complementing the scalar weight in place.
            v = model.vertices[i] = copy(vertex)
            v.weight = copy(weight)
            v.weight.bones = weight.bones.copy()
            v.weight.weights = copy(weight.weights)
    return model


class _PmxReader:
    """Retain at most one repeated source, only during a project import."""

    def __init__(self, pmx):
        self.pmx = pmx
        self.key = self.source = None
        self.path = None
        self.last = False
        # Used inside the vertex loop, so avoid a proxy lookup per vertex.
        self.BoneWeightSDEF = pmx.BoneWeightSDEF

    def __getattr__(self, name):
        return getattr(self.pmx, name)

    def load(self, path):
        if path != self.path:
            return self.pmx.load(path)
        try:
            key = (path, file_stamp(path))
        except OSError:
            return self.pmx.load(path)
        if self.key != key:
            self.key = self.source = None
            model = self.pmx.load(path)
            if self.last:
                return model
            try:
                if file_stamp(path) != key[1]:
                    return model
            except OSError:
                return model
            self.key, self.source = key, model
        if not self.last:
            return _import_copy(self.pmx, self.source)
        model = self.source
        self.key = self.source = None
        return model


@contextmanager
def _mesh_preview(importer, preview):
    """Draw once after MMD Tools has built the mesh, before entering edit mode."""
    if not preview or importer is None:
        yield
        return
    try:
        fileio = mmd_module("operators.fileio")
        base = importer.PMXImporter
        supported = fileio.pmx_importer is importer and callable(getattr(base, "_PMXImporter__importBones", None))
    except (ImportError, AttributeError):
        supported = False
    if not supported:
        yield
        return

    class PreviewImporter(base):
        def _PMXImporter__importBones(self):
            preview()
            return super()._PMXImporter__importBones()

    # Scope this to the file operator. Never edit the shared importer class.
    binding = SimpleNamespace(PMXImporter=PreviewImporter)
    fileio.pmx_importer = binding
    try:
        yield
    finally:
        if fileio.pmx_importer is binding:
            fileio.pmx_importer = importer


class ModelImports:
    def __init__(self, paths):
        self.rigid = self.importer = self.reader = None
        # These internal call sites and mutation rules are version specific.
        if bpy.app.version[:2] != (5, 3) or mmd_tools_version_tuple() != (4, 5, 14):
            return
        try:
            rigid = mmd_module("core.rigid_body")
            importer = mmd_module("core.pmx.importer")
            context = rigid.FnContext
            if context is not mmd_module("bpyutils").FnContext or importer.pmx is not mmd_module("core.pmx"):
                return
            if not isinstance(vars(context).get("duplicate_object"), staticmethod):
                return
            fallback = context.duplicate_object
            reader = _PmxReader(importer.pmx)
        except (ImportError, AttributeError):
            return

        class PoolContext(context):
            @staticmethod
            def duplicate_object(context, object_to_duplicate, target_count):
                return _duplicate_pool(context, object_to_duplicate, target_count, fallback)

        self.rigid, self.context, self.pool = rigid, context, PoolContext
        self.importer = importer
        self.reader = reader
        self.remaining = Counter(paths)

    @contextmanager
    def model(self, path, preview=None):
        if self.rigid is None:
            yield
            return
        # Only substitute the two local bindings used by the importers.
        # Leave the shared FnContext class and the public pmx.load alone.
        rigid, importer, reader = self.rigid, self.importer, self.reader
        pools = rigid.FnContext is self.context
        self.remaining[path] -= 1
        cached = reader.key is not None and reader.key[0] == path
        cache = (
            (self.remaining[path] > 0 or cached)
            and importer.pmx is reader.pmx
            and path.lower().endswith(".pmx")
        )
        try:
            if pools:
                rigid.FnContext = self.pool
            if cache:
                reader.path = path
                reader.last = self.remaining[path] == 0
                importer.pmx = reader
            with _mesh_preview(importer, preview if path.lower().endswith(".pmx") else None):
                yield
        finally:
            if cache and importer.pmx is reader:
                importer.pmx = reader.pmx
            if pools and rigid.FnContext is self.pool:
                rigid.FnContext = self.context
