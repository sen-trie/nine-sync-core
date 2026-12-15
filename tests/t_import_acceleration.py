"""PMX cache isolation, physics allocation and MMD Tools compatibility guards."""
import importlib
import os
import sys
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import bpy

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import Checks, load, stage


stage("ninesync")
load("ninesync")
accel = importlib.import_module("ninesync.sync.import_acceleration")
setup = importlib.import_module("ninesync.sync.setup")
checks = Checks()


class Sdef:
    weight = 0.25
    r0 = (1, 0, 0)
    r1 = (0, 1, 0)


class VertexMorph:
    name = "same name"

    def __init__(self):
        self.offsets = [NS(index=3, offset=(1, 2, 3))]


class UVMorph:
    def __init__(self):
        self.name = "same name"
        self.offsets = [NS(index=3, offset=(1, 2, 3, 4))]


def read(path):
    vertex = NS(weight=NS(bones=[4, 2], weights=Sdef()))
    return NS(vertices=[vertex], faces=[(0, 1, 2)], materials=[NS(vertex_count=3)],
              morphs=[VertexMorph(), UVMorph()], path=path)


pmx = NS(load=Mock(side_effect=read), BoneWeightSDEF=Sdef, VertexMorph=VertexMorph, UVMorph=UVMorph)
reader = accel._PmxReader(pmx)
reader.path = "a.pmx"
with patch.object(accel, "file_stamp", return_value=1) as stamp:
    first = reader.load(reader.path)
    first.vertices[0].weight.bones.reverse()
    first.vertices[0].weight.weights.weight = 0.75
    first.vertices[0].weight.weights.r0 = (0, 0, 0)
    first.vertices.clear()
    first.faces.clear()
    first.materials[0].vertex_count = 0
    for morph in first.morphs:
        morph.name = "renamed"
        morph.offsets[0].index = 1
    second = reader.load(reader.path)
    checks.check("one parse per repeated PMX", pmx.load.call_count == 1)
    checks.check("cleaner changes isolated", second.faces == [(0, 1, 2)] and second.materials[0].vertex_count == 3)
    checks.check("morph changes isolated", all(m.name == "same name" and m.offsets[0].index == 3 for m in second.morphs))
    weight = second.vertices[0].weight
    checks.check("SDEF changes isolated", weight.bones == [4, 2] and weight.weights.weight == 0.25
                 and weight.weights.r0 == (1, 0, 0))
    stamp.return_value = 2
    reader.load(reader.path)
    checks.check("changed file invalidates the cache", pmx.load.call_count == 2)
    reader.last = True
    reader.load(reader.path)
    checks.check("last import consumes the cache", reader.source is None and pmx.load.call_count == 2)
    reader.last = False
    stamp.side_effect = [3, 4]
    reader.load(reader.path)
    checks.check("file changed during read is not cached", reader.source is None)


class Context:
    @staticmethod
    def duplicate_object(context, obj, count):
        return "original"


order = []


class PMXImporter:
    def __importBones(self):
        order.append("bones")


rigid = NS(FnContext=Context)
importer = NS(pmx=pmx, PMXImporter=PMXImporter)
fileio = NS(pmx_importer=importer)
modules = {"core.rigid_body": rigid, "core.pmx.importer": importer, "core.pmx": pmx,
           "bpyutils": rigid, "operators.fileio": fileio}
paths = ["a.pmx", "b.pmx", "a.pmx"]
with patch.object(accel, "mmd_module", side_effect=modules.__getitem__), \
        patch.object(accel, "bpy", NS(app=NS(version=(5, 3, 1)))), \
        patch.object(accel, "mmd_tools_version_tuple", return_value=(4, 5, 14)) as version:
    imports = accel.ModelImports(paths)
    with imports.model("b.pmx"):
        checks.check("unique PMX bypasses the cache", importer.pmx is pmx)
        checks.check("no viewport adapter for blocking imports", fileio.pmx_importer is importer)
    with accel.ModelImports(["b.pmx"]).model("b.pmx", lambda: order.append("draw")):
        fileio.pmx_importer.PMXImporter()._PMXImporter__importBones()
    checks.check("one preview before rigging", order == ["draw", "bones"] and fileio.pmx_importer is importer)
    try:
        with imports.model("a.pmx", Mock()):
            checks.check("only the importer bindings change", rigid.FnContext is not Context and importer.pmx is not pmx)
            context = NS(scene=NS(rigidbody_world=None))
            checks.check("unknown physics setup falls back", rigid.FnContext.duplicate_object(context, None, 2) == "original")
            raise RuntimeError("simulated import failure")
    except RuntimeError as exc:
        checks.check("failure propagated", str(exc) == "simulated import failure")
    checks.check("bindings restored after failure", rigid.FnContext is Context and importer.pmx is pmx
                 and fileio.pmx_importer is importer)

    # Two moved PMM references resolve to the same file. A third copy is
    # already linked, and a fourth is excluded by the import review.
    models = [NS(index=i, name=str(i), path=path) for i, path in enumerate(
        ("old/a.pmx", "a.pmx", "a.pmx", "a.pmx", "old/a.pmx")
    )]
    rows = [NS(key=setup.model_key(m), pmm_name=m.name, target=None) for m in models]
    rows[2].target = object()
    parsed = []

    def import_model(path, scale):
        parsed.append(importer.pmx.load(path))
        return bpy.data.objects.new("Imported", None)

    with patch.object(setup, "refresh_targets"), patch.object(setup, "target_usable", return_value=True), \
            patch.object(setup, "find_model_file", return_value="a.pmx") as resolve, \
            patch.object(setup, "import_pmx", side_effect=import_model), patch.object(setup, "bind_pmx_sdef"), \
            patch.object(setup, "remember_visibility"), patch.object(accel, "file_stamp", return_value=1), \
            patch.object(accel, "_import_copy", wraps=accel._import_copy) as copies:
        pmx.load.reset_mock()
        selected = {r.key for r in rows if r is not rows[3]}
        result = setup.setup_models(NS(targets=rows), NS(models=models), "test.pmm", 1, selected)
        checks.check("only pending slots import", result == (["0", "1", "4"], [], []) and not rows[3].enabled)
        checks.check("resolve each stored path once", resolve.call_count == 2)
        checks.check("resolved aliases share one parse", pmx.load.call_count == 1 and len({id(r) for r in parsed}) == 3)
        checks.check("skipped slots do not force another copy", copies.call_count == 2)

    version.return_value = (4, 5, 15)
    with accel.ModelImports(paths).model("a.pmx", Mock()):
        checks.check("unverified versions use stock import", rigid.FnContext is Context and importer.pmx is pmx
                     and fileio.pmx_importer is importer)


def verify_sdef_reuse():
    # Use Blender shape keys and a stand-in for NineSync's operator call.
    # No MMD Tools installation or changes to its operator are needed.
    modes = {}
    source = ("a.pmx", 1)
    operator = Mock()
    prop = NS(type="ENUM", enum_items={"1", "2"})
    operator.get_rna_type.return_value.properties = {"mode": prop}
    api = NS(data=bpy.data, context=bpy.context, ops=NS(mmd_tools=NS(sdef_bind=operator)))

    def bind(identity=source, *, bulk=False, count=1, expression=None, cache=modes):
        meshes = []
        for _ in range(count):
            obj = bpy.data.objects.new("SDEF", bpy.data.meshes.new("SDEF"))
            bpy.context.collection.objects.link(obj)
            obj.modifiers.new("mmd_armature", "ARMATURE").object = arm
            for name in ("Basis", "mmd_sdef_c", "mmd_sdef_r0", "mmd_sdef_r1"):
                obj.shape_key_add(name=name, from_mix=False)
            meshes.append(obj)

        def execute(**kwargs):
            for obj in meshes:
                key = obj.shape_key_add(name="mmd_sdef_skinning", from_mix=False)
                curve = key.driver_add("value")
                curve.mute = True
                driver = curve.driver
                driver.use_self = True
                driver.expression = expression or (
                    f"mmd_sdef_driver(self, obj, bulk_update={bulk}, use_skip=False, use_scale=False)"
                )
            return {"FINISHED"}

        operator.side_effect = execute
        root = NS(mmd_root=NS(use_sdef=True), children_recursive=meshes)
        with patch.object(setup, "bpy", api):
            setup.bind_pmx_sdef(root, modes=cache, source=identity)
        return operator.call_args.kwargs

    arm = bpy.data.objects.new("Armature", bpy.data.armatures.new("Armature"))
    bpy.context.collection.objects.link(arm)
    auto = {"use_skip": False}
    checks.check("first copy benchmarks", bind() == auto)
    checks.check("normal mode reused", bind() == dict(auto, mode="1"))
    changed = ("a.pmx", 2)
    checks.check("changed PMX benchmarks", bind(changed, bulk=True) == auto)
    checks.check("bulk mode reused", bind(changed) == dict(auto, mode="2"))
    checks.check("different file benchmarks", bind(("b.pmx", 1)) == auto)
    checks.check("new session benchmarks", bind(cache={}) == auto)
    checks.check("ambiguous meshes benchmark", bind(count=2) == auto)
    before = modes.copy()
    bind(None)
    bind(("unknown.pmx", 1), expression="0.0")
    prop.enum_items.clear()
    bind(("unsupported.pmx", 1))
    checks.check("missing stamp, unfamiliar driver or unsupported mode never cached", modes == before)


verify_sdef_reuse()


# Exercise Blender's real auto-linking of copied bodies and constraints.
def verify_pool(kind):
    is_body = kind == "RIGID_BODY"
    data = bpy.data.meshes.new(kind) if is_body else None
    obj = bpy.data.objects.new(kind, data)
    bpy.context.collection.objects.link(obj)
    obj.mmd_type = kind
    bpy.context.view_layer.objects.active = obj
    if is_body:
        bpy.ops.rigidbody.object_add(type="ACTIVE")
    else:
        bpy.ops.rigidbody.constraint_add(type="GENERIC_SPRING")
    world = bpy.context.scene.rigidbody_world
    group = world.collection if is_body else world.constraints
    fallback = Mock(side_effect=AssertionError("unexpected fallback"))
    pool = accel._duplicate_pool(bpy.context, obj, 4, fallback)
    checks.check(kind + " created four objects", pool[0] == obj and len(set(pool)) == 4)
    checks.check(kind + " scene and physics links", all(
        item.name in group.objects and item.name in bpy.context.collection.objects for item in pool
    ))
    if is_body:
        checks.check("body meshes are independent", len({item.data for item in pool}) == 4)
        pool[1].rigid_body.mass = 7.0
        checks.check("body properties are independent", obj.rigid_body.mass != 7.0)
    else:
        pool[1].rigid_body_constraint.enabled = False
        checks.check("joint properties are independent", obj.rigid_body_constraint.enabled)


temporary_type = not hasattr(bpy.types.Object, "mmd_type")
if temporary_type:
    bpy.types.Object.mmd_type = bpy.props.StringProperty()
try:
    verify_pool("RIGID_BODY")
    verify_pool("JOINT")
finally:
    if temporary_type:
        del bpy.types.Object.mmd_type

checks.finish()
