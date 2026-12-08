"""Read the release-pinned MikuMikuStudio PMM extension trailer."""

import codecs
import os
import struct
import zlib

from ..pmm import PmmError, Reader, decode_text, link_outside_bones, parse_pmm, parse_v2_body, read_version
from .mms_morph_curves import apply_morph_curves
from .mms_timeline import apply_negative_keys


FOOTER = struct.Struct("<8sQQII")
RECORD = struct.Struct("<II")
U32 = struct.Struct("<I")
MARKERS = (b"MMSXPMM2", b"MDSXPMM2")
NAMESPACE = "org.mikudancestudio."
NEGATIVE_KEYS = NAMESPACE + "timeline.negative_keys.v1"
MORPH_CURVES = NAMESPACE + "model.%d.morphCurve.v1"


class MmsReader(Reader):
    def __init__(self, data, capture_bindings=False):
        super().__init__(data)
        self.raw_names = [] if capture_bindings else None
        self.path_alternatives = {}

    @staticmethod
    def text(raw):
        if not raw.startswith(codecs.BOM_UTF8):
            return decode_text(raw)
        try:
            return raw.split(b"\x00", 1)[0].decode("utf-8-sig")
        except UnicodeDecodeError as error:
            raise PmmError("Invalid UTF-8 text in MikuMikuStudio PMM") from error

    def var_string(self):
        return self.text(self.raw(self.u8()))

    def fixed_string(self, length):
        return self.text(self.raw(length))

    def reference_path(self, length, key):
        raw = self.raw(length).split(b"\x00", 1)[0]
        path = self.text(raw)
        if raw.isascii() or raw.startswith(codecs.BOM_UTF8):
            return path
        # Native saves also use unmarked paths when the writer's Windows code page
        # can encode the reference. Keep the byte-only parse deterministic.
        candidates = [path]
        for encoding in ("utf-8", "gbk", "cp950", "cp949"):
            try:
                alternative = raw.decode(encoding)
            except UnicodeDecodeError:
                continue
            if alternative not in candidates:
                candidates.append(alternative)
        if len(candidates) > 1:
            self.path_alternatives[key] = tuple(candidates)
        return path

    def model_names(self, count):
        if self.raw_names is None:
            return super().model_names(count)
        raw = [bytes(self.raw(self.u8())) for _ in range(count)]
        self.raw_names.append(raw)
        return list(map(self.text, raw))


def extension_records(records):
    values = {}
    offset = 0
    while offset < len(records):
        if len(records) - offset < RECORD.size:
            raise PmmError("Incomplete MikuMikuStudio extension record")
        key_size, value_size = RECORD.unpack_from(records, offset)
        start = offset + RECORD.size
        offset = start + key_size + value_size
        if not 1 <= key_size <= 255 or offset > len(records):
            raise PmmError("Invalid MikuMikuStudio extension record length")
        try:
            name = bytes(records[start:start + key_size]).decode("utf-8")
        except UnicodeDecodeError as error:
            raise PmmError("Invalid MikuMikuStudio extension record name") from error
        if "\x00" in name or name in values:
            raise PmmError("Invalid or duplicate MikuMikuStudio extension record name")
        values[name] = records[start + key_size:offset]
    return values


def unicode_names(record, model):
    reader = Reader(record)

    def number():
        return reader.unpack(U32)[0]

    def name():
        raw = bytes(reader.raw(number()))
        if b"\x00" in raw:
            raise PmmError("Invalid MikuMikuStudio Unicode name")
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as error:
            raise PmmError("Invalid MikuMikuStudio Unicode name") from error

    def name_pair():
        return name(), name()

    if number() != 1:
        return None
    title = name_pair()
    if number() != len(model.bone_names):
        return None
    bones = [name_pair()[0] for _ in model.bone_names]
    if number() != len(model.morph_names):
        return None
    morphs = [name_pair()[0] for _ in model.morph_names]
    groups = number()
    number()  # Facial display rows are editor metadata.
    reader.need(groups * 12)
    for _ in range(groups):
        name_pair()
        if number() > 255:
            raise PmmError("Invalid MikuMikuStudio display group state")
    if reader.pos != len(record):
        raise PmmError("Unexpected bytes in MikuMikuStudio Unicode metadata")
    return title, bones, morphs


def restore_model_names(project, records):
    restored = set()
    for model in project.models:
        key = NAMESPACE + "model.%d.unicode.v1" % model.index
        if key not in records:
            continue
        names = unicode_names(records[key], model)
        if names is None:
            continue
        (model.name, model.name_en), model.bone_names, model.morph_names = names
        restored.add(key)
    if restored:
        link_outside_bones(project.models)
    return restored


def read_mms(data):
    end = len(data) - FOOTER.size
    _marker, standard_size, extension_size, crc, reserved = FOOTER.unpack_from(data, end)
    if reserved or standard_size < 30 or standard_size + extension_size != end:
        raise PmmError("Invalid MikuMikuStudio PMM footer lengths or reserved field")
    records = memoryview(data)[standard_size:end]
    if zlib.crc32(records) != crc:
        raise PmmError("MikuMikuStudio PMM extension checksum mismatch")
    records = extension_records(records)
    version = read_version(data)
    if version not in (2, 3):
        raise PmmError("Unsupported MikuMikuStudio PMM version %04d. Use a standard PMM 0002 save if available." % version)
    # The pinned editor uses the same body writer for both versions. Accept
    # version 3 only after verifying its producer footer and body boundary.
    capture_bindings = NEGATIVE_KEYS in records or any(name.endswith(".morphCurve.v1") for name in records)
    reader = MmsReader(data[:standard_size], capture_bindings=capture_bindings)
    project = parse_v2_body(reader, version)
    project._path_alternatives = tuple(reader.path_alternatives.items())
    error = project.scene_error or project.accessory_error or project.audio_error
    if error:
        raise PmmError("Incomplete standard data in MikuMikuStudio PMM (%s)" % error)
    project.producer = "MikuMikuStudio"
    diagnostics = []
    remaining = records.keys() - restore_model_names(project, records)
    if capture_bindings:
        for model, names in zip(project.models, reader.raw_names[1::2], strict=True):
            key = MORPH_CURVES % model.index
            if key in remaining:
                apply_morph_curves(model, records[key], names)
                remaining.remove(key)
    if NEGATIVE_KEYS in remaining:
        remaining.remove(NEGATIVE_KEYS)
        diagnostics.extend(apply_negative_keys(project, records[NEGATIVE_KEYS],
                                               zip(reader.raw_names[::2], reader.raw_names[1::2], strict=True)))
    if remaining:
        diagnostics.append("MikuMikuStudio extension settings require the original editor (%d record(s))" % len(remaining))
    if any(name.startswith(NAMESPACE + "view.") for name in remaining):
        diagnostics.append("MikuMikuStudio renderer settings are present in the extension")
    if any(name.startswith(NAMESPACE + "model.") and name.endswith(".unicode.v1") for name in remaining):
        diagnostics.append("MikuMikuStudio Unicode metadata did not match every model slot")
    project.diagnostics = tuple(diagnostics)
    return project


def resolve_reference_paths(project, source_path):
    if not project._path_alternatives:
        return
    alternatives = dict(project._path_alternatives)
    directory = os.path.dirname(os.path.abspath(source_path))

    def resolve(current, key):
        candidates = [(candidate, candidate.replace("\\", os.sep))
                      for candidate in alternatives.get(key, ())]
        for candidate, local in candidates:
            if os.path.isfile(os.path.join(directory, local)):
                return candidate
        for candidate, local in candidates:
            if os.path.isfile(os.path.join(directory, os.path.basename(local))):
                return candidate
        return current

    for model in project.models:
        model.path = resolve(model.path, ("model", model.index))
    for accessory in project.accessories:
        accessory.path = resolve(accessory.path, ("accessory", accessory.index))
    if project.audio_path:
        project.audio_path = resolve(project.audio_path, ("audio", 0))


def read_pmm_source(data):
    end = len(data) - FOOTER.size
    if end >= 0 and data[end:end + 8] in MARKERS:
        return read_mms(data)
    if any(marker in data[-(FOOTER.size - 1):] for marker in MARKERS):
        raise PmmError("Incomplete MikuMikuStudio PMM footer")
    return parse_pmm(data)
