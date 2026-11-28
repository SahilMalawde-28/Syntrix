"""
utils/guacamole.py — minimal, dependency-free Guacamole wire-protocol helpers.

An instruction is  <len>.<opcode>,<len>.<arg1>,...,<len>.<argN>;
where every <len> is the number of Unicode CODE POINTS in the element that
follows (NOT bytes). Python's len(str) is exactly that, so we always work on
decoded text and only touch bytes at the socket boundary.
"""

from __future__ import annotations

import codecs
from typing import Iterable

INTERNAL_OPCODE = ""   # "0.,..." — tunnel-internal frames (uuid, ping); never sent to guacd


def encode(opcode: str, *args: str) -> str:
    """Encode one instruction."""
    parts = [opcode, *args]
    return ",".join(f"{len(p)}.{p}" for p in parts) + ";"


def parse_instruction(text: str) -> list[str]:
    """Parse ONE complete instruction string into [opcode, arg1, ...]."""
    elements: list[str] = []
    pos = 0
    while pos < len(text):
        dot = text.index(".", pos)
        length = int(text[pos:dot])
        start = dot + 1
        end = start + length
        elements.append(text[start:end])
        terminator = text[end:end + 1]
        pos = end + 1
        if terminator == ";":
            return elements
        if terminator != ",":
            raise ValueError("malformed Guacamole instruction")
    raise ValueError("incomplete Guacamole instruction")


def split_instructions(buffer: str) -> tuple[list[str], str]:
    """
    Split `buffer` into (complete_instructions, remainder).
    Walks the length prefixes, so a ';' or ',' INSIDE an element value is never
    mistaken for a terminator.
    """
    out: list[str] = []
    pos = 0          # start of the instruction currently being scanned
    cur = 0          # scan cursor
    n = len(buffer)
    while cur < n:
        dot = buffer.find(".", cur)
        if dot == -1:
            break
        try:
            length = int(buffer[cur:dot])
        except ValueError as exc:
            raise ValueError("malformed Guacamole length prefix") from exc
        end = dot + 1 + length
        if end >= n:                       # element value or its terminator not here yet
            break
        term = buffer[end]
        if term == ";":
            out.append(buffer[pos:end + 1])
            pos = cur = end + 1
        elif term == ",":
            cur = end + 1
        else:
            raise ValueError("malformed Guacamole terminator")
    return out, buffer[pos:]


class InstructionStream:
    """Feed raw bytes from guacd; get back complete instruction strings."""

    def __init__(self) -> None:
        self._dec = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._buf = ""
        # Complete instructions already received but not yet consumed (used by
        # the handshake, which reads guacd's replies one instruction at a time).
        self.queue: list[str] = []

    def feed(self, data: bytes) -> list[str]:
        self._buf += self._dec.decode(data)
        complete, self._buf = split_instructions(self._buf)
        return complete


def opcode_of(instruction: str) -> str:
    dot = instruction.find(".")
    if dot == -1:
        return ""
    length = int(instruction[:dot])
    return instruction[dot + 1:dot + 1 + length]


def build_connect_args(arg_names: Iterable[str], params: dict[str, str]) -> list[str]:
    """
    Answer guacd's `args` instruction. guacd lists the exact, ordered parameter
    names it wants; we must reply with one value per name, in that order.
    A name starting with VERSION_ is a protocol-version handshake: echo it back.
    Unknown names get an empty string (= guacd default).
    """
    values: list[str] = []
    for name in arg_names:
        if name.startswith("VERSION_"):
            values.append(name)
        else:
            values.append(str(params.get(name, "")))
    return values


# Guacamole status codes we surface to the browser (carried in the WebSocket
# close *reason*, which guacamole-common-js parses as a status code).
STATUS_SERVER_ERROR = 512
STATUS_RESOURCE_NOT_FOUND = 516     # e.g. unknown device id
STATUS_UPSTREAM_NOT_FOUND = 519     # guacd's code for "cannot reach the VNC server"
STATUS_UPSTREAM_UNAVAILABLE = 520
STATUS_UNAUTHORIZED = 769
STATUS_FORBIDDEN = 771


def error_instruction(message: str, status: int) -> str:
    return encode("error", message, str(status))
