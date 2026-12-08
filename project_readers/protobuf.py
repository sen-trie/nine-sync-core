"""Subset of the protobuf wire format used by nanoem's proto2 schemas."""

import math
import struct

from ..pmm import PmmError


MISSING = object()


def varint(data, offset):
    value = 0
    for shift in range(0, 70, 7):
        if offset >= len(data):
            break
        byte = data[offset]
        offset += 1
        if shift == 63 and byte > 1:
            break
        value |= (byte & 127) << shift
        if byte < 128:
            return value, offset
    raise PmmError("Invalid nanoem protobuf varint")


class Message:
    def __init__(self, payload):
        data = memoryview(payload)
        self.fields = {}
        offset = 0
        while offset < len(data):
            tag, offset = varint(data, offset)
            number, wire = tag >> 3, tag & 7
            if not 0 < number < 2**29 or wire not in (0, 1, 2, 5):
                raise PmmError("Invalid nanoem protobuf field")
            if wire == 0:
                value, offset = varint(data, offset)
            else:
                if wire == 2:
                    size, offset = varint(data, offset)
                else:
                    size = 8 if wire == 1 else 4
                end = offset + size
                if end > len(data):
                    raise PmmError("Truncated nanoem protobuf field %d" % number)
                value = data[offset:end]
                offset = end
            self.fields.setdefault(number, []).append((wire, value))

    def repeated(self, number, wire):
        for kind, value in self.fields.get(number, ()):
            if kind != wire:
                raise PmmError("Unexpected wire type for nanoem field %d" % number)
            yield value

    def field(self, number, wire, default=MISSING):
        entries = self.fields.get(number)
        if entries is None:
            if default is MISSING:
                raise PmmError("Missing required nanoem field %d" % number)
            return default
        values = list(self.repeated(number, wire))
        if len(values) != 1:
            raise PmmError("Repeated singular nanoem field %d" % number)
        return values[0]

    def message(self, number, required=False):
        return Message(self.field(number, 2, MISSING if required else b""))

    def messages(self, number):
        return (Message(payload) for payload in self.repeated(number, 2))

    def text(self, number, default=MISSING):
        payload = self.field(number, 2, default)
        if payload is default:
            return default
        try:
            return bytes(payload).decode("utf-8")
        except UnicodeDecodeError as error:
            raise PmmError("Invalid UTF-8 in nanoem field %d" % number) from error

    def float(self, number):
        value, = struct.unpack("<f", self.field(number, 5))
        if not math.isfinite(value):
            raise PmmError("Non-finite nanoem field %d" % number)
        return value
