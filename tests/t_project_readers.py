import importlib
import json
import math
import os
import shutil
import struct
import sys
import zipfile
import zlib
from copy import copy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import Checks, stage


stage("ninesync")
pmm = importlib.import_module("ninesync.pmm")
pmm_writer = importlib.import_module("ninesync.pmm_writer")
readers = importlib.import_module("ninesync.project_readers")
nanoem_archive = importlib.import_module("ninesync.project_readers.nanoem_archive")
nanoem = importlib.import_module("ninesync.project_readers.nanoem")
checks = Checks()
pack_camera_key = importlib.import_module("ninesync.sync.motion").pack_camera_key


def motion(location):
    model = pmm.PmmModel()
    model.bone_names = ["center"]
    model.bones = [[pmm.BoneKey(20, (location, 0, 0), (0, 0, 0, 1), bytes(16))]]
    return pmm.build_vmd(model)


def fails(path, substring):
    try:
        readers.read_project_file(path)
    except pmm.PmmError as error:
        return substring in str(error)
    return False


def mms_footer(standard, records, marker=b"MMSXPMM2", reserved=0):
    return standard + records + struct.pack("<8sQQII", marker, len(standard), len(records), zlib.crc32(records), reserved)


def mms_record(key, value):
    return struct.pack("<II", len(key), len(value)) + key + value


def mms_text(value):
    encoded = value.encode("utf-8")
    return struct.pack("<I", len(encoded)) + encoded


with TemporaryDirectory() as tmp:
    renamed = Path(tmp) / "studio-reference.data"
    template = Path(__file__).resolve().parents[1] / "assets" / "kagamine.pmm"
    standard = template.read_bytes()
    native = pmm.parse_pmm(standard)
    name = b"org.mikudancestudio.view.transparent_sort_precision"
    records = mms_record(name, b"\x02")
    for marker in (b"MMSXPMM2", b"MDSXPMM2"):
        data = mms_footer(standard, records, marker)
        renamed.write_bytes(data)
        project = readers.read_project_file(renamed)
        checks.check("MikuMikuStudio %s footer leaves standard PMM motion intact" % marker.decode(),
                     project.version == 2 and project.producer == "MikuMikuStudio" and project.diagnostics
                     and [m.bones for m in project.models] == [m.bones for m in native.models]
                     and project.camera_keys == native.camera_keys and project.light_keys == native.light_keys)
    renamed.write_bytes(data[:-1])
    checks.check("MikuMikuStudio recognizes a truncated trailer", fails(renamed, "Incomplete MikuMikuStudio PMM footer"))
    renamed.write_bytes(data[:len(standard)] + bytes([255]) + data[len(standard) + 1:])
    checks.check("MikuMikuStudio detects a corrupt record checksum", fails(renamed, "checksum mismatch"))
    renamed.write_bytes(mms_footer(standard, records * 2))
    checks.check("MikuMikuStudio rejects duplicate extension keys", fails(renamed, "duplicate MikuMikuStudio extension record"))
    renamed.write_bytes(mms_footer(standard, records, reserved=1))
    checks.check("MikuMikuStudio rejects a nonzero reserved field", fails(renamed, "reserved field"))
    invalid = bytearray(mms_footer(standard, records))
    struct.pack_into("<Q", invalid, len(invalid) - 24, len(standard) + 1)
    renamed.write_bytes(invalid)
    checks.check("MikuMikuStudio checks the standard boundary", fails(renamed, "footer lengths"))
    # The full editor selects 0003 for a camera pool beyond 10,000 keys.
    # Reproduce that layout without distributing the recorded editor project.
    camera_start, camera_end = native.spans[1:]
    camera_keys = [native.camera_keys[0]._replace(frame=i) for i in range(10005)]
    body = (b"Polygon Movie maker 0003".ljust(30, b"\0") + standard[30:camera_start]
            + pmm_writer.write_camera_track(camera_keys) + standard[camera_end:])
    renamed.write_bytes(mms_footer(body, records))
    extended = readers.read_project_file(renamed)
    checks.check("MikuMikuStudio 0003 imports the enlarged camera pool by its footer",
                 extended.version == 3 and extended.producer == "MikuMikuStudio"
                 and extended.camera_keys == camera_keys and extended.light_keys == native.light_keys)
    renamed.write_bytes(body)
    checks.check("A bare 0003 header still fails the native parser",
                 fails(renamed, "unsupported PMM version 3"))
    renamed.write_bytes(mms_footer(body[:camera_end], records))
    checks.check("A valid 0003 checksum cannot mask an incomplete body",
                 fails(renamed, "Incomplete standard data"))
    model = native.models[0]
    unicode_key = ("org.mikudancestudio.model.%d.unicode.v1" % model.index).encode()
    bone_names = ["銀河✨"] + model.bone_names[1:]
    morph_names = ["表情✨"] + model.morph_names[1:]
    unicode_record = (struct.pack("<I", 1) + mms_text("洩矢諏訪子") + mms_text("Suwako")
                      + struct.pack("<I", len(bone_names))
                      + b"".join(mms_text(name) + mms_text("") for name in bone_names)
                      + struct.pack("<I", len(morph_names))
                      + b"".join(mms_text(name) + mms_text("") for name in morph_names)
                      + struct.pack("<II", 0, 0))
    renamed.write_bytes(mms_footer(body, records + mms_record(unicode_key, unicode_record)))
    recovered = readers.read_project_file(renamed).models[0]
    checks.check("MikuMikuStudio restores indexed Unicode names and preserves tracks",
                 (recovered.name, recovered.name_en) == ("洩矢諏訪子", "Suwako")
                 and recovered.bone_names == bone_names and recovered.bones == model.bones
                 and recovered.morph_names == morph_names and recovered.morphs == model.morphs)
    signed_name = b"org.mikudancestudio.timeline.negative_keys.v1"
    signed_row = struct.Struct("<IIii20s16d")
    matrix = (1, 0, 0, 0, 1, 0, 0, 0, 1)
    rows = [
        signed_row.pack(model.index, 0, 0, -16, pmm.encode_name(model.bone_names[0], 20),
                        2, 0, 0, 0, 0, 0, 1, *matrix),
        signed_row.pack(model.index, 1, 0, -9, pmm.encode_name(model.morph_names[0], 20), .25, *([0] * 15)),
        signed_row.pack(255, 2, 2, -11, b"", 6, 7, 8, .1, .2, .3, -45, 30.25, 0, -1, -1, *([0] * 5)),
        signed_row.pack(255, 2, 3, -13, b"", -1, -2, 3, .25, .5, .75, *([0] * 10)),
        signed_row.pack(model.index, 3, -1, -12, b"", 0, *([0] * 15)),
    ]
    signed = mms_record(signed_name, struct.pack("<II", 1, len(rows)) + b"".join(rows))
    renamed.write_bytes(mms_footer(body, signed + mms_record(unicode_key, unicode_record)))
    project = readers.read_project_file(renamed)
    negative = project.models[0]
    checks.check("MikuMikuStudio merges signed keys using original binding bytes before Unicode display names",
                 negative.bone_names[0] == "銀河✨" and negative.bones[0][0].frame == -16
                 and negative.bones[0][0].location == (2, 0, 0)
                 and negative.bones[0][1:] == model.bones[0]
                 and negative.morphs[0][0] == (-9, .25)
                 and negative.visibility[0] == (-12, 0))
    checks.check("MikuMikuStudio signed scene keys precede the stock pools",
                 project.camera_keys[0].frame == -11 and project.camera_keys[0].fov == 30.25
                 and project.camera_keys[1:] == camera_keys
                 and project.light_keys[0].frame == -13 and project.light_keys[0].color == (.25, .5, .75))
    curved = copy(model)
    curved.bones = list(model.bones)
    ease = bytes((15, 70, 45, 110) * 4)
    initial = model.bones[0][0]._replace(interpolation=ease)
    later = initial._replace(frame=12)
    untouched = model.bones[1][0]._replace(interpolation=ease)
    curved.bones[0] = [initial, later]
    curved.bones[1] = [untouched]
    curved_body = pmm_writer.build_pmm(standard, [curved], native.camera_keys)
    renamed.write_bytes(mms_footer(curved_body, signed))
    curved_result = readers.read_project_file(renamed).models[0]
    checks.check("MikuMikuStudio ends signed bone motion with a linear segment to frame zero",
                 curved_result.bones[0][1:] == [initial._replace(interpolation=pmm.DEFAULT_BONE_INTERPOLATION), later]
                 and curved_result.bones[1] == [untouched])
    retime_keys = importlib.import_module("ninesync.sync.retime").retime_keys
    adjacent = [project.camera_keys[0]._replace(frame=frame) for frame in (-2, -1, 4)]
    checks.check("retiming consecutive signed camera keys scales both authored times",
                 [key.frame for key in retime_keys(adjacent, 2, True)] == [-4, -2, 8])
    invalid = mms_record(signed_name, struct.pack("<II", 1, 2) + rows[0] * 2)
    renamed.write_bytes(mms_footer(body, invalid))
    checks.check("MikuMikuStudio rejects duplicate signed keys even with a valid checksum",
                 fails(renamed, "duplicate MikuMikuStudio negative key"))
    curve_name = ("org.mikudancestudio.model.%d.morphCurve.v1" % model.index).encode()
    binding = b"m0:" + pmm.encode_name(model.morph_names[0], 20).hex().encode()
    curve_row = struct.Struct("<i5dII")
    curve_rows = [
        curve_row.pack(0, .25, 0, .12, .3, .2, 2, 0),
        curve_row.pack(10, .75, -.04, 0, .35, .25, 2, 0),
        curve_row.pack(15, .1, 0, 0, .3, .25, 0, 0),
    ]

    def morph_curve_record(binding, rows):
        track = struct.pack("<I", len(binding)) + binding + struct.pack("<BI", 0, len(rows)) + b"".join(rows)
        curve = struct.pack("<4sHHI", b"MMSC", 1, 0, 1) + track
        return mms_record(curve_name, struct.pack("<4sHHI", b"MMSC", 1, 0, len(curve)) + curve)

    renamed.write_bytes(mms_footer(body, signed + mms_record(unicode_key, unicode_record)
                                   + morph_curve_record(binding, curve_rows)))
    curved_morph = readers.read_project_file(renamed).models[0]
    morph_track = curved_morph.morphs[0]
    checks.check("MikuMikuStudio combines signed morphs with free curves by original binding",
                 curved_morph.morph_names[0] == "表情✨" and morph_track[:2] == [(-9, .25), (0, .25)]
                 and morph_track[2].interpolation == "BEZIER" and morph_track[3].interpolation == "CONSTANT"
                 and all(math.isclose(actual, expected) for actual, expected in
                         zip(morph_track[2].handles, (.2, .24, .35, .14))))
    morph_pack = importlib.import_module("ninesync.sync.motion").pack_morph_key
    checks.check("MikuMikuStudio free morph handle edits change the key fingerprint",
                 morph_pack(morph_track[2]) != morph_pack(morph_track[2]._replace(handles=(.2, .25, .35, .14))))
    renamed.write_bytes(mms_footer(body, morph_curve_record(binding[:-2] + b"ff", curve_rows)))
    checks.check("MikuMikuStudio rejects a morph curve bound to a different name",
                 fails(renamed, "morph curve binding does not match"))
    renamed.write_bytes(mms_footer(body, morph_curve_record(binding, curve_rows + curve_rows[-1:])))
    checks.check("MikuMikuStudio rejects a morph curve with repeated frames",
                 fails(renamed, "Invalid MikuMikuStudio morph curve key"))
    renamed.write_bytes(mms_footer(body, records + mms_record(unicode_key, unicode_record[:-1])))
    checks.check("MikuMikuStudio rejects a truncated Unicode record even with a valid checksum",
                 fails(renamed, "unexpected end of file"))
    # The editor marks paths outside its legacy encodings with a UTF-8 BOM.
    path_offset = body.index(model.path.encode("cp932") + b"\0")
    utf8_path = "Models/銀河✨.pmx"
    tagged_path = (b"\xef\xbb\xbf" + utf8_path.encode()).ljust(pmm.PATH_LENGTH, b"\0")
    path_body = body[:path_offset] + tagged_path + body[path_offset + pmm.PATH_LENGTH:]
    renamed.write_bytes(mms_footer(path_body, records))
    checks.check("MikuMikuStudio decodes BOM-tagged model paths",
                 readers.read_project_file(renamed).models[0].path == utf8_path)
    untagged = utf8_path.encode().ljust(pmm.PATH_LENGTH, b"\0")
    path_body = body[:path_offset] + untagged + body[path_offset + pmm.PATH_LENGTH:]
    renamed.write_bytes(mms_footer(path_body, records))
    default_path = readers.read_project_file(renamed).models[0].path
    asset = renamed.parent / utf8_path
    asset.parent.mkdir()
    asset.touch()
    checks.check("MikuMikuStudio resolves an untagged UTF-8 path by its local asset",
                 default_path != utf8_path and readers.read_project_file(renamed).models[0].path == utf8_path)
    checks.check("Resolving MikuMikuStudio paths leaves the cached byte-only parse unchanged",
                 readers.read_pmm(renamed.read_bytes()).models[0].path == default_path)
    renamed.write_bytes(standard)
    checks.check("A renamed stock PMM keeps the native route", not readers.read_project_file(renamed).producer)


with TemporaryDirectory() as tmp:
    path = Path(tmp) / "studio.mmdxproj"
    a = Path(tmp) / "A.vmd"
    b = Path(tmp) / "B.vmd"
    a.write_bytes(motion(1))
    b.write_bytes(motion(2))
    manifest = {
        "format": "mmdx12-studio-project",
        "version": 6,
        "models": [
            {"name": "Same", "path": "Models/a/rig.pmx", "motion": a.name},
            {"name": "Same", "path": "Models/a/rig.pmx", "motion": b.name},
            {"name": "Static", "path": "Models/b/rig.pmx"},
        ],
    }
    path.write_text(json.dumps(manifest), encoding="utf-8")
    project = readers.read_project_file(path)
    first, second, static = project.models
    checks.check("source slots disambiguate identical names", first.source_id != second.source_id)
    checks.check("a missing motion channel stays absent", not static.bones and not static.morphs)
    checks.check("relative asset folders are preserved", first.path != static.path and os.path.isabs(first.path))
    checks.check("motion is name-addressed", first.name_addressed and first.bone_names == ["center"])
    checks.check("separate sidecar transforms", [m.bones[0][0].location[0] for m in (first, second)] == [1, 2])
    b.write_bytes(motion(3))
    changed = readers.read_project_file(path)
    checks.check("only edited sidecar changes digest", changed.dependencies[0] == project.dependencies[0]
                 and changed.dependencies[1][2] != project.dependencies[1][2])
    camera_vmd = Path(tmp) / "camera.vmd"
    camera_keys = [
        pmm.CameraKey(frame, -30, (0, 8, 0), (0, 0, 0), -1, 0, bytes([20, 20, 107, 107] * 6), 0, fov)
        for frame, fov in ((0, 31), (12, 31), (30, 41))
    ]
    camera_vmd.write_bytes(pmm.build_scene_vmd(camera_keys)[:-4])
    manifest.update(camera=camera_vmd.name, fovExact=[[0, 31.125], [12, 31.375], [100, 60.5]])
    path.write_text(json.dumps(manifest), encoding="utf-8")
    exact = readers.read_project_file(path)
    checks.check("Studio restores exact FOV on matching camera keys", exact.camera_keys == [
        camera_keys[0]._replace(fov=31.125), camera_keys[1]._replace(fov=31.375), camera_keys[2]
    ])
    manifest["fovExact"][0][1] = 31.25
    path.write_text(json.dumps(manifest), encoding="utf-8")
    fov_edit = readers.read_project_file(path)
    checks.check("a fractional FOV edit changes only the camera key fingerprint",
                 exact.dependencies == fov_edit.dependencies
                 and pack_camera_key(exact.camera_keys[0]) != pack_camera_key(fov_edit.camera_keys[0])
                 and exact.camera_keys[1:] == fov_edit.camera_keys[1:])
    manifest["fovExact"] = [[0, "31.125"]]
    path.write_text(json.dumps(manifest), encoding="utf-8")
    checks.check("an invalid precise FOV fails before importing", fails(path, "finite number"))
    manifest.pop("camera")
    manifest.pop("fovExact")
    path.write_text(json.dumps(manifest), encoding="utf-8")
    duplicate = pmm.PmmModel()
    duplicate.bone_names = ["helper", "helper", "center"]
    duplicate.bones = [[pmm.BoneKey(20, (value, 0, 0), (0, 0, 0, 1), bytes(16))] for value in (1, 2, 3)]
    a.write_bytes(pmm.build_vmd(duplicate))
    ambiguous = readers.read_project_file(path)
    checks.check("duplicate VMD key frames are reported and the unambiguous track remains",
                 ambiguous.models[0].bone_names == ["center"]
                 and any("ambiguous VMD track 'helper'" in message for message in ambiguous.diagnostics))
    a.write_bytes(motion(1))
    b.write_bytes(motion(3)[:-1])
    checks.check("an incomplete save fails as a unit", fails(path, "unavailable or incomplete"))
    b.write_bytes(b"Vocaloid Motion Data file".ljust(30, b"\0") + bytes(10) + motion(3)[50:])
    checks.check("Studio keeps its VMD 0002 sidecar contract", fails(path, "Expected a VMD 0002 motion"))
    b.unlink()
    checks.check("a missing sidecar fails as a unit", fails(path, "unavailable or incomplete"))
    manifest["version"] = 7
    path.write_text(json.dumps(manifest), encoding="utf-8")
    checks.check("recognizable but unsupported version", fails(path, "Unsupported MMDX12 Studio manifest version"))
    manifest["format"] = "other"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    checks.check("renamed unrelated manifest fails detection", fails(path, "manifest signature"))
    a.write_bytes(motion(1))
    b.write_bytes(motion(2))
    manifest.update(format="mmdx12-studio-project", version=6)
    manifest["models"].extend([
        {"kind": "prop", "name": "Model prop", "path": "prop.pmx",
         "attach": {"parent": 1, "bone": "center", "t": [3, 5, 7]}},
        {"kind": "prop", "name": "X prop", "path": "prop.x",
         "attach": {"parent": 0, "bone": "center"},
         "accessory": [
             {"frame": 0, "parent": 2, "bone": "helper", "opacity": 0.75},
             {"frame": 20, "parent": 0, "r": [0, 90, 0], "visible": False},
         ]},
    ])
    path.write_text(json.dumps(manifest), encoding="utf-8")
    props = readers.read_project_file(path)
    checks.check("Studio model prop keeps its slot-relative placement",
                 props.models[3].placement_parent == (1, "center")
                 and props.models[3].placement[0] == (3, 5, 7))
    x_prop, = props.accessories
    first, last = x_prop.keys
    checks.check("Studio X prop uses the keyed parent rather than the static parent",
                 first.parent_model == 1 and props.models[1].bone_names[first.parent_bone] == "helper"
                 and first.opacity == 0.75 and last.parent_model == -1 and not last.visible)
    prop_entry = manifest["models"][-2]
    prop_entry["accessory"] = [
        {"frame": 20, "parent": 0, "r": [0, 90, 0], "s": 2, "visible": True, "opacity": .5},
        {"frame": 12, "parent": 2, "bone": "helper", "visible": False, "opacity": -0.5},
        {"frame": 2, "parent": 1, "bone": "center", "t": [2, 3, 5]},
    ]
    path.write_text(json.dumps(manifest), encoding="utf-8")
    props = readers.read_project_file(path)
    prop = props.models[3]
    checks.check("Studio PMX prop retains keyed offsets, visibility and clamped opacity",
                 [key.frame for key in prop.placement_keys] == [2, 12, 20]
                 and [key.parent for key in prop.placement_keys] == [(0, "center"), (1, "helper"), None]
                 and prop.placement_keys[0].placement[0] == (2, 3, 5)
                 and prop.last_frame == 20
                 and list(prop.visibility) == [(0, 1), (12, 0), (20, 1)]
                 and [key.opacity for key in prop.placement_keys] == [1, 0, .5])
    bad = prop_entry["accessory"][1]
    bad["frame"] = 20
    path.write_text(json.dumps(manifest), encoding="utf-8")
    checks.check("Studio PMX prop rejects duplicate frame numbers", fails(path, "Duplicate MMDX12 PMX prop frame"))
    prop_entry.pop("accessory")
    manifest["editor"] = {"focus": [
        {"frame": 20, "mode": "manual", "distance": 42.5, "aperture": 1.5},
        {"frame": 0, "mode": "manual", "distance": 24},
    ]}
    path.write_text(json.dumps(manifest), encoding="utf-8")
    focus_project = readers.read_project_file(path)
    checks.check("Studio manual focus is independent of the camera VMD",
                 not focus_project.camera_keys and focus_project.focus_keys == [
                     pmm.FocusKey(0, 24), pmm.FocusKey(20, 42.5, aperture=1.5)])
    manifest["editor"]["focus"].extend([
        {"frame": 30, "mode": "target", "target": 2, "bone": "upperBody", "transition": 8},
        {"frame": 45, "mode": "auto", "transition": 5},
    ])
    path.write_text(json.dumps(manifest), encoding="utf-8")
    mixed = readers.read_project_file(path)
    checks.check("Studio mixed focus retains source model slot, bone, and transition",
                 mixed.focus_keys[2:] == [pmm.FocusKey(30, 40, "target", 2, "upperBody", 8),
                                          pmm.FocusKey(45, 40, "auto", transition=5)])
    manifest["cameras"] = [
        {"uid": 17, "name": "Stage View", "motion": camera_vmd.name, "fovExact": [[12, 40.125]]},
        {"uid": 42, "name": "Stage View", "motion": camera_vmd.name, "visible": False},
    ]
    path.write_text(json.dumps(manifest), encoding="utf-8")
    extras = readers.read_project_file(path)
    cameras = extras.extra_cameras
    checks.check("Studio same-named extra cameras retain separate UIDs, fractional lenses and visibility",
                 not extras.camera_keys and [c.uid for c in cameras] == [17, 42]
                 and [c.keys[1].fov for c in cameras] == [40.125, 31]
                 and [c.visible for c in cameras] == [True, False])
    stage_path = path.parent / "stage.json"
    stage = {
        "format": "mmdx-stage", "formatVersion": 1,
        "cameras": [{"name": "wide"}],
        "screens": [{"id": name, "source": "camera", "camera": "wide"}
                    for name in ("main", "side", "off", "broken")],
    }
    stage_path.write_text(json.dumps(stage), encoding="utf-8")
    manifest["stages"] = [{
        "path": stage_path.name, "stageId": "test_stage", "uid": 14,
        "screens": {"side": {"camera": "uid:42", "brightness": 1.25},
                    "off": {"source": "image"}, "broken": {"camera": "uid:99"}},
    }]
    path.write_text(json.dumps(manifest), encoding="utf-8")
    feeds = readers.read_project_file(path)
    checks.check("Studio screen feeds inherit the stage defaults and resolve UID overrides independently of labels",
                 feeds.studio_screen_cameras == (
                     pmm.StudioScreenCamera(14, "test_stage", "main", "wide", None),
                     pmm.StudioScreenCamera(14, "test_stage", "side", "uid:42", 42),
                     pmm.StudioScreenCamera(14, "test_stage", "broken", "uid:99", None))
                 and any("unresolved camera feed reference uid:99" in note for note in feeds.diagnostics)
                 and any("feed from Stage View (uid:42)" in note for note in feeds.diagnostics))
    stage["screens"][0]["source"] = "none"
    stage_path.write_text(json.dumps(stage), encoding="utf-8")
    changed = readers.read_project_file(path)
    checks.check("Studio stage sidecar changes only the reported feed and stage dependency",
                 changed.extra_cameras == extras.extra_cameras
                 and changed.studio_screen_cameras == feeds.studio_screen_cameras[1:]
                 and changed.dependencies[:-1] == feeds.dependencies[:-1]
                 and changed.dependencies[-1][2] != feeds.dependencies[-1][2])
    stage_path.unlink()
    missing = readers.read_project_file(path)
    checks.check("A missing stage manifest reports the gap and leaves Studio camera motion usable",
                 missing.extra_cameras == extras.extra_cameras
                 and any("manifest unavailable for screen bindings" in note for note in missing.diagnostics))
    manifest["cameras"][1]["uid"] = 17
    path.write_text(json.dumps(manifest), encoding="utf-8")
    checks.check("Studio rejects duplicate camera UIDs", fails(path, "repeated MMDX12 camera UID"))


# Wire fixtures for the v34.10.0 project.proto and motion.proto channels NineSync reads.
def uint(value):
    out = bytearray()
    while value > 127:
        out.append((value & 127) | 128)
        value >>= 7
    return bytes(out) + bytes((value,))


def field(number, value):
    if isinstance(value, int):
        return uint(number << 3) + uint(value)
    if isinstance(value, float):
        return uint(number << 3 | 5) + struct.pack("<f", value)
    if isinstance(value, str):
        value = value.encode()
    return uint(number << 3 | 2) + uint(len(value)) + value


def vector(*values):
    return b"".join(field(i, float(value)) for i, value in enumerate(values, 1))


def nmd(x):
    keyframe = field(1, field(2, 20)) + field(2, 7) + field(3, vector(x, 0, 0)) + field(4, vector(0, 0, 0, 1))
    bone = field(2, field(1, 7) + field(2, "center")) + field(3, keyframe)
    return field(5, field(2, bone))


def nanoem_manifest(archived=False, shared=False, static_scene=None, native_paths=False):
    timeline = b"\x11" + struct.pack("<d", 20) + b"\x19" + struct.pack("<d", 0) + field(4, 30.0) + field(5, 0)
    data = field(5, 1)
    settings = {7: timeline, **(static_scene or {})}
    for number in range(6, 14):
        data += field(number, settings.get(number, b""))
    for number in range(14, 23):
        data += field(number, 0)
    for index in (10, 20):
        name = "rig%d" % index
        asset = "Model/%s/model.pmx" % name
        model = field(2, name) + field(3, asset) + field(4, 0) + field(5, 0) + field(6, 0) + field(8, index)
        model += field(10, field(2 if archived else 3, "../" + asset if native_paths else asset))
        data += field(3, model)
    for index in (20, 10):
        payload = field(1, index)
        motion = field(2, "rig%d" % index) + field(3, "")
        if not archived:
            if index == 10 and not shared:
                payload += field(2, nmd(index))
            else:
                motion += field(5, field(3, "../edited.nmd" if native_paths else "edited.nmd"))
        data += field(4, motion + field(9, payload))
    return data


class NanoemArchiveEntry(zipfile.ZipInfo):
    def _encodeFilenameFlags(self):
        return self.filename.encode("utf-8"), self.flag_bits


with TemporaryDirectory() as tmp:
    root = Path(tmp)
    nmm = root / "project.nmm"
    nmm.write_bytes(nanoem_manifest())
    sidecar = root / "edited.nmd"
    vmd = bytearray(motion(2.0))
    curve_offset = 54 + pmm.BONE_FRAME.size - 64
    vmd[curve_offset:curve_offset + 64] = bytes(range(1, 17)) + bytes(48)
    expected_curves = bytes((1, 5, 9, 13, 2, 6, 10, 14, 3, 7, 11, 15, 4, 8, 12, 16))
    for omitted in (16, 12, 8, 4, 0):
        sidecar.write_bytes(vmd[:len(vmd) - omitted])
        key, = readers.read_project_file(nmm).models[1].bones[0]
        checks.check("nanoem VMD reads primary curves with %d trailing bytes omitted" % omitted,
                     key.interpolation == expected_curves and key.location[0] == 2)
    for end in (len(vmd) - 20, len(vmd) - 15, len(vmd) - 9, len(vmd) - 2):
        sidecar.write_bytes(vmd[:end])
        checks.check("nanoem VMD rejects incomplete required data or count at %d" % end,
                     fails(nmm, "unexpected end of file"))
    legacy = b"Vocaloid Motion Data file".ljust(30, b" ") + b"legacy rig" + vmd[50:]
    sidecar.write_bytes(legacy[:-16])
    legacy_model = readers.read_project_file(nmm).models[1]
    sidecar.write_bytes(vmd)
    modern_model = readers.read_project_file(nmm).models[1]
    checks.check("nanoem type-1 VMD uses a ten-byte model name and the same bone curves as type 2",
                 legacy_model.bones == modern_model.bones and legacy_model.bone_names == modern_model.bone_names)
    sidecar.write_bytes(legacy[:39])
    checks.check("nanoem rejects a truncated type-1 model name", fails(nmm, "unexpected end of file"))
    sidecar.write_bytes(nmd(20))
    project = readers.read_project_file(nmm)
    checks.check("nanoem binds embedded and referenced motions by handle",
                 [m.bones[0][0].location[0] for m in project.models] == [10, 20])
    checks.check("nanoem display channel is absent when omitted",
                 not any(model.visibility for model in project.models))
    nmm.write_bytes(nanoem_manifest(native_paths=True))
    native_paths = readers.read_project_file(nmm)
    checks.check("nanoem resolves editor-written URIs that step past the project filename",
                 [m.path for m in native_paths.models] == [m.path for m in project.models]
                 and native_paths.dependencies == project.dependencies)
    constraint = field(1, 33) + field(2, 0)
    display = field(1, field(2, 12)) + field(2, 1) + field(3, constraint)
    motion_with_ik = field(4, field(1, 33) + field(2, "unrelated global track"))
    motion_with_ik += field(5, field(2, field(2, field(1, 33) + field(2, "left arm IK"))))
    motion_with_ik += field(5, field(6, field(2, display)))
    sidecar.write_bytes(motion_with_ik)
    _, controlled = readers.read_project_file(nmm).models
    checks.check("nanoem IK state resolves its local bone index without a bone key",
                 [controlled.bone_names[index] for index in controlled.constraints] == ["left arm IK"]
                 and [(key.frame, key.states) for key in controlled.ik_keys] == [(12, (0,))])
    sidecar.write_bytes(nmd(30))
    changed = readers.read_project_file(nmm)
    checks.check("nanoem fingerprints an independent NMD edit",
                 changed.dependencies[0][2] != project.dependencies[0][2]
                 and [m.bones[0][0].location[0] for m in changed.models] == [10, 30])
    nmm.write_bytes(nanoem_manifest(shared=True))
    shared = readers.read_project_file(nmm)
    checks.check("one nanoem motion dependency can drive multiple models",
                 len(shared.dependencies) == 1 and [m.bones[0][0].location[0] for m in shared.models] == [30, 30])
    load_motion = nanoem.load_motion

    def edit_shared_motion(payload, diagnostics=None):
        sidecar.write_bytes(nmd(40))
        return load_motion(payload, diagnostics)

    with patch.object(nanoem, "load_motion", side_effect=edit_shared_motion):
        checks.check("nanoem rejects a shared motion edited between model reads",
                     fails(nmm, "changed between model reads"))
    shadow = field(2, "Shadow") + field(3, "shadow.nmd") + field(8, b"")
    nmm.write_bytes(nanoem_manifest() + field(4, shadow))
    checks.check("nanoem rejects a missing referenced self-shadow motion",
                 fails(nmm, "shadow.nmd"))
    shadow_sidecar = root / "shadow.nmd"
    shadow_sidecar.write_bytes(field(5, field(9, b"")))
    parsed = readers.read_project_file(nmm)
    checks.check("nanoem fingerprints self-shadow sidecars and reports their playback limit",
                 any(Path(path) == shadow_sidecar for path, _, _ in parsed.dependencies)
                 and "nanoem self-shadow motion requires the original editor" in parsed.diagnostics)
    camera = field(2, vector(.25, .5, .75)) + field(3, vector(1, 2, 3))
    camera += field(4, 45.0) + field(5, math.radians(32)) + field(6, 0) + field(7, 1)
    light = field(2, vector(.25, .5, .75, 1)) + field(3, vector(-1, -2, 3))
    audio = field(2, .375) + field(3, field(3, "background.wav"))
    static = nanoem_manifest(static_scene={8: audio, 9: camera, 11: light})
    nmm.write_bytes(static)
    parsed = readers.read_project_file(nmm)
    static_camera, = parsed.camera_keys
    static_light, = parsed.light_keys
    checks.check("nanoem syncs a shared static camera in PMM units",
                 static_camera.frame == 0 and static_camera.distance == -45
                 and static_camera.fov == 32 and static_camera.perspective == 1
                 and static_camera.angle == (.25, .5, .75) and static_camera.look_at == (1, 2, 3))
    checks.check("nanoem syncs global static light without a sidecar",
                 static_light.color == (.25, .5, .75) and static_light.direction == (-1, -2, 3))
    checks.check("nanoem retains the referenced sound and source gain",
                 parsed.audio_enabled and Path(parsed.audio_path) == root / "background.wav"
                 and parsed.audio_volume == .375)
    fractional = field(2, vector(.25, .5, .75)) + field(3, vector(1, 2, 3))
    fractional += field(4, 45.0) + field(5, math.radians(31.375)) + field(6, 1) + field(7, 1)
    nmm.write_bytes(nanoem_manifest(static_scene={9: fractional}))
    lens, = readers.read_project_file(nmm).camera_keys
    checks.check("nanoem preserves the shared static camera's fractional FOV",
                 abs(lens.fov - 31.375) < .0001 and lens.perspective == 0, lens.fov)
    camera_key = field(1, field(2, 12)) + field(2, vector(4, 5, 6)) + field(3, vector(.25, .5, .75))
    camera_key += field(4, 35.0) + field(5, -40.0) + field(8, 1)
    camera_payload = field(1, field(5, field(3, field(2, camera_key))))
    for corrected in (False, True):
        motion = field(2, "Camera") + field(3, "") + field(6, camera_payload + field(2, int(corrected)))
        nmm.write_bytes(static + field(4, motion))
        parsed = readers.read_project_file(nmm)
        animated, = parsed.camera_keys
        checks.check("nanoem camera motion takes precedence (native correction %s)" % corrected,
                     animated.frame == 12 and animated.fov == 35 and animated.perspective == 0
                     and animated.angle == ((.25 if corrected else -.25), .5, .75)
                     and parsed.light_keys == [static_light])
    def binding_key(frame, model_index=None, target_index=3):
        key = field(1, field(2, frame)) + field(2, 1)
        if model_index is not None:
            key += field(5, field(1, 1) + field(2, model_index) + field(3, target_index))
        return field(2, key)

    tracks = b"".join(field(4, field(1, i) + field(2, name)) for i, name in
                      ((1, "hand"), (2, "rig20"), (3, "head"), (4, "rig10")))
    tracks += field(4, field(1, 5) + field(2, ""))
    binding_bundle = binding_key(12, 2) + binding_key(25, 4) + binding_key(30, 5, 5)
    sidecar.write_bytes(nmd(20) + tracks + field(5, field(6, binding_bundle)))
    # The shared dependency exercises same-model and cross-model target lookup with the
    # target's named bone absent from its ordinary motion bundle.
    nmm.write_bytes(nanoem_manifest(shared=True))
    parsed = readers.read_project_file(nmm)
    first, second = parsed.models
    hand = first.bone_names.index("hand")
    checks.check("nanoem resolves cross-model and same-model bindings and native empty-target release keys",
                 pmm.outside_parent_keys(first, hand) ==
                 [(0, None), (12, (1, -1)), (25, (0, -2)), (30, None)]
                 and first.outside_model_ids == {0: first.source_id, 1: second.source_id}
                 and set(first.outside_bones.values()) == {"head"} and first.last_frame == 30
                 and "head" not in second.bone_names)
    sidecar.write_bytes(nmd(20) + tracks + field(5, field(6, binding_key(12, 2, 99))))
    checks.check("nanoem rejects an unknown outside-parent global track", fails(nmm, "track index 99"))
    sidecar.write_bytes(nmd(20) + tracks + field(5, field(6, binding_key(12, 2, 5))))
    checks.check("nanoem rejects a partially empty outside-parent target", fails(nmm, "Empty nanoem motion track"))
    sidecar.write_bytes(nmd(20))
    accessory_uri = field(9, field(3, "prop.x"))
    accessory = field(2, "prop") + field(3, "prop.x") + field(4, 0) + field(5, 2) + field(7, 30) + accessory_uri
    binding = field(8, field(2, 3) + field(3, 4))
    key = field(1, field(2, 0)) + field(2, 0) + field(3, vector(1, 2, 3)) + field(4, vector(0, 0, 0, 1))
    key += field(5, 1.0) + field(6, 0.75) + binding + field(11, 1)
    payload = field(5, field(1, field(2, key)))
    payload += field(4, field(1, 3) + field(2, "rig10")) + field(4, field(1, 4) + field(2, "center"))
    accessory_motion = field(2, "prop") + field(3, "") + field(10, field(1, 30) + field(2, payload))
    nmm.write_bytes(nanoem_manifest() + field(2, accessory) + field(4, accessory_motion))
    parsed = readers.read_project_file(nmm)
    prop, = parsed.accessories
    checks.check("nanoem accessory retains its FX parent and opacity",
                 prop.additive and prop.draw_order == 2
                 and prop.keys[0].parent_model == prop.keys[0].parent_bone == 0
                 and prop.keys[0].opacity == 0.75 and prop.keys[0].position == (1, 2, 3))
    sidecar.unlink()
    checks.check("nanoem missing NMD fails before sync", fails(nmm, "Cannot read nanoem project"))
    nmm.write_bytes(nanoem_manifest()[:-1])
    checks.check("nanoem rejects a truncated project", fails(nmm, "Truncated nanoem protobuf"))
    nma = root / "archive.nma"
    with zipfile.ZipFile(nma, "w") as archive:
        archive.writestr("manifest.nmm", nanoem_manifest(archived=True))
        for index in (10, 20):
            archive.writestr("Motion/rig%d.nmd" % index, nmd(index))
            archive.writestr("Model/rig%d/model.pmx" % index, b"PMX %d" % index)
            archive.writestr(NanoemArchiveEntry("Model/rig%d/textures/肌.png" % index), b"image %d" % index)
    with patch.object(nanoem_archive, "cache_root", return_value=root / "cache"):
        archived = readers.read_project_file(nma)
        roundtrip = readers.read_project_file(nma)
    for model, index in zip(archived.models, (10, 20)):
        asset = Path(model.path)
        checks.check("nanoem extracts separate model and texture %d" % index,
                     asset.read_bytes() == b"PMX %d" % index
                     and asset.with_name("textures").joinpath("肌.png").read_bytes() == b"image %d" % index)
    checks.check("nanoem archive cache paths survive reopen",
                 [m.path for m in archived.models] == [m.path for m in roundtrip.models])
    if os.name == "nt":
        deep_cache = root / ("deep-profile-" + "x" * 150)
        try:
            with patch.object(nanoem_archive, "cache_root", return_value=deep_cache):
                deep_project = readers.read_project_file(nma)
                deep_reopened = readers.read_project_file(nma)
            deep_model = Path(deep_project.models[0].path)
            checks.check("nanoem extracts Windows cache assets beyond MAX_PATH",
                         len(str(deep_model)) > 264 and deep_model.read_bytes() == b"PMX 10"
                         and (deep_model.parent / "textures" / "肌.png").read_bytes() == b"image 10"
                         and deep_reopened.models[0].path == str(deep_model))
        finally:
            extended_cache = nanoem_archive.extended_windows_path(deep_cache)
            if extended_cache.is_dir():
                shutil.rmtree(extended_cache)
    with zipfile.ZipFile(nma, "a") as archive:
        archive.writestr("Model/../unsafe.pmx", b"PMX")
    checks.check("nanoem rejects archive traversal", fails(nma, "Invalid nanoem archive path"))

checks.finish()
