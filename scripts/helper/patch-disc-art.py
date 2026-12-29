#!/usr/bin/env python3
#
# Disc cover art patcher for the PSBBN Definitive Project
#
# SPDX-License-Identifier: GPL-3.0-or-later
#
# PSBBN's Game Collection shows a default picture and a generic title for every
# physical disc. This patches game.amx so that it reads the game ID from the disc
# and shows:
#   the title in  /opt1/database/sqlite/disc_titles.db
#   the cover that database lists, in the disc_art folder of the __contents partition
# The default picture or title is still used when there is no match.
# disc-art-covers.py creates the database and the covers.
#
# Usage:
#   patch-disc-art.py status <game.amx>
#       prints original, patched, outdated (an earlier version of this patch) or unknown
#   patch-disc-art.py patch  <game.amx> <output>

import hashlib
import struct
import sys

# game.amx from psbbn-definitive-patch v5.1.2
ORIGINAL_SHA256 = "7a91784e1d265fdbd426c42e7b9ea6f0f60e8ae1b4a3ba80baf883762bee0c01"

COVER_PATH = "pfs:/__contents/disc_art/%s.png"
OLD_COVER_PATH = "file:/opt0/bn/data/tex/disc_art/%s.png"   # earlier versions
TITLE_DB = "disc_titles"
VERSION = "disc-art 6"      # change this whenever the patch changes
READ_ATTEMPTS = 10          # the disc may not be readable yet when it is detected
READ_DELAY = 200            # milliseconds
TITLE_QUERY = "select title, art from disc_titles where id='%s'"

# Addresses in the original script
COVER_HOOK = 0xF13C         # disc mode: send the default picture to the album item
COVER_HOOK_CELLS = 8        # whole instructions replaced at COVER_HOOK
COVER_HOOK_RETURN = 0xF198  # where both the disc and installed game paths continue
LOAD_CALL = 0xE99C          # call that loads the list of games, or checks the disc
TITLE_CALL = 0xC410         # call that displays the title of a disc
LOAD_LIST = 0xF4F4
SET_HEADING = 0x5BA8
WAIT_DATABASE = 0xF94
DELAY = 0x8
MSG_ID = 0xC0               # converts a message name to its numeric ID
STR_TEX = 7232              # "TEX"
STR_DCDE = 7236             # "DCDE"
VAR_MEDIA = 2584            # type of the inserted disc
VAR_DEFAULT_TEX = 2060      # default picture

ONE = 0x3F800000            # 1.0
GAME_ID_CELLS = 16          # 64 bytes, the longest text the menu returns for a disc
TITLE_CELLS = 256
ART_CELLS = 16              # 64 bytes, for the name of the cover

OPCODES = {
    "load.pri": 1, "load.s.pri": 3, "load.s.alt": 4, "lodb.i": 10,
    "const.pri": 11, "const.alt": 12, "addr.pri": 13, "addr.alt": 14, "stor.s.pri": 17,
    "strb.i": 24, "align.pri": 29, "move.alt": 34, "push.pri": 36,
    "push.c": 39, "push": 40, "push.s": 41, "stack": 44, "proc": 46,
    "retn": 48, "call": 49, "jump": 51, "jzer": 53, "jnz": 54,
    "jsless": 61, "jsgrtr": 63, "jsgeq": 64, "add": 78, "zero.pri": 89,
    "zero": 91, "zero.s": 92,
    "eq.c.pri": 105, "inc.s": 110, "fill": 119, "sysreq.c": 123,
    "pushaddr": 133,
}
BRANCHES = ("call", "jump", "jzer", "jnz", "jsless", "jsgrtr", "jsgeq")


class Script:
    """A compact-encoded AMX file. Untouched cells keep their original bytes."""

    def __init__(self, data):
        self.data = data
        size, magic, _, _, flags, self.defsize = struct.unpack_from("<iHbbhh", data, 0)
        (self.cod, self.dat, self.hea, self.stp, self.cip,
         self.publics, self.natives, self.libraries) = struct.unpack_from("<8i", data, 12)
        if magic != 0xF1E0 or not flags & 4 or size != len(data):
            raise ValueError("not a compact AMX script")

        self.cells = []
        i = self.cod
        while i < size:
            start = i
            while data[i] & 0x80:
                i += 1
            i += 1
            self.cells.append(data[start:i])

        self.code_cells = (self.dat - self.cod) // 4
        if len(self.cells) != (self.hea - self.cod) // 4:
            raise ValueError("unexpected script size")

    def native(self, name):
        for index, offset in enumerate(range(self.natives, self.libraries, self.defsize)):
            entry = self.data[offset + 4:offset + self.defsize].split(b"\0")[0]
            if entry.decode("ascii") == name:
                return index
        raise ValueError(f"native function {name} not found")

    def build(self, code, strings):
        cells = self.cells[:self.code_cells] + code + self.cells[self.code_cells:] + strings
        body = b"".join(cells)
        added_code, added = len(code) * 4, (len(code) + len(strings)) * 4
        header = bytearray(self.data[:self.cod])
        struct.pack_into("<i", header, 0, len(header) + len(body))
        struct.pack_into("<3i", header, 16,
                         self.dat + added_code, self.hea + added, self.stp + added)
        return bytes(header) + body


def encode(value):
    """Compact-encode one cell: 7 bits per byte, most significant group first."""
    value &= 0xFFFFFFFF
    if value >> 31:
        value -= 1 << 32
    groups = [value & 0x7F]
    value >>= 7
    while not (value == 0 and not groups[-1] & 0x40) and not (value == -1 and groups[-1] & 0x40):
        groups.append(value & 0x7F)
        value >>= 7
    groups.reverse()
    return bytes([g | 0x80 for g in groups[:-1]] + groups[-1:])


def label_addresses(source, base):
    labels, address = {}, base
    for item in source:
        if isinstance(item, str):
            labels[item] = address
        else:
            address += 4 * len(item)
    return labels


def assemble(source, base):
    """Assemble (opcode, operand) pairs; a plain string is a label."""
    labels = label_addresses(source, base)
    cells = []
    for item in source:
        if isinstance(item, str):
            continue
        cells.append(encode(OPCODES[item[0]]))
        if len(item) == 2:
            operand = item[1]
            if item[0] in BRANCHES and isinstance(operand, str):
                operand = labels[operand]
            cells.append(encode(operand))
    return cells


def pack_string(text):
    raw = text.encode("ascii") + b"\0"
    raw += b"\0" * (-len(raw) % 4)
    return [encode(v) for v in struct.unpack(f">{len(raw) // 4}I", raw)]


def functions(script, data):
    """Assembly for the added functions. data maps names to data addresses."""
    game_id, title, art = data["game_id"], data["title"], data["art"]

    def native(name, *arguments):
        """Call a native function. Arguments are (opcode, operand) pairs."""
        return [*reversed(arguments), ("push.c", 4 * len(arguments)),
                ("sysreq.c", script.native(name)), ("stack", 4 * len(arguments) + 4)]

    # load(mode): load the list, then identify the disc in disc mode (1)
    result, raw, query, index, char, length = -4, -260, -388, -392, -396, -400
    attempt, frame = -404, 404

    load = [
        "load",
        ("proc",), ("stack", -frame),
        ("zero.pri",), ("addr.alt", -frame), ("fill", frame),
        ("zero", game_id), ("zero", title), ("zero", art),
        ("push.s", 12), ("push.c", 4), ("call", LOAD_LIST), ("stor.s.pri", result),
        ("load.s.pri", 12), ("eq.c.pri", 1), ("jzer", "load_end"),
        ("load.s.pri", result), ("jzer", "load_end"),
    ]

    # Same functions the menu uses to identify a disc when launching it
    load += ["read"]
    for media, target in ((16, "ps1"), (17, "ps1"), (18, "ps2cd"), (19, "ps2cd"), (20, "ps2dvd")):
        load += [("load.pri", VAR_MEDIA), ("eq.c.pri", media), ("jnz", target)]
    load += [("jump", "load_end")]
    for target, name in (("ps1", "err10002"), ("ps2cd", "err10003"), ("ps2dvd", "err10004")):
        load += [target, *native(name, ("pushaddr", raw)), ("jump", "parse")]

    # "cdrom0:\SLUS_203.12;1" or "SCUS_942.28" -> the ID alone.
    # The menu returns at most 64 characters.
    load += [
        "parse", ("jzer", "loop"),
        ("inc.s", attempt), ("load.s.pri", attempt), ("eq.c.pri", READ_ATTEMPTS), ("jnz", "load_end"),
        ("push.c", READ_DELAY), ("push.c", 4), ("call", DELAY), ("jump", "read"),
        "loop",
        ("load.s.pri", index), ("eq.c.pri", 63), ("jnz", "done"),
        ("addr.pri", raw), ("load.s.alt", index), ("add",), ("align.pri", 1), ("lodb.i", 1),
        ("stor.s.pri", char), ("jzer", "done"),
        ("load.s.pri", char), ("eq.c.pri", ord(";")), ("jnz", "done"),
    ]
    for separator in ":\\/":
        load += [("load.s.pri", char), ("eq.c.pri", ord(separator)), ("jnz", "restart")]
    load += [
        ("const.pri", game_id), ("load.s.alt", length), ("add",), ("align.pri", 1), ("move.alt",),
        ("load.s.pri", char), ("strb.i", 1),
        ("inc.s", length), ("jump", "next"),
        "restart", ("zero.s", length),
        "next", ("inc.s", index), ("jump", "loop"),
        "done",
        ("const.pri", game_id), ("load.s.alt", length), ("add",), ("align.pri", 1), ("move.alt",),
        ("zero.pri",), ("strb.i", 1),
        # Game IDs have 11 characters, or 12 for the LSP series
        ("load.s.pri", length), ("eq.c.pri", 11), ("jnz", "find_title"),
        ("load.s.pri", length), ("eq.c.pri", 12), ("jnz", "find_title"),
        ("zero", game_id), ("jump", "load_end"),
    ]

    def wait_database():
        return [("push.c", 0), ("call", WAIT_DATABASE), ("move.alt",), ("zero.pri",),
                ("jsgrtr", "close")]

    load += [
        "find_title",
        ("push.c", 0), ("sysreq.c", script.native("datClose")), ("stack", 4),
        *native("datOpen", ("push.c", 3), ("push.c", data["database"]), ("push.c", 3)),
        ("jnz", "load_end"),
        *wait_database(),
        *native("sprintf", ("pushaddr", query), ("push.c", data["query"]), ("push.c", game_id)),
        *native("datSQLExec", ("pushaddr", query)),
        ("jnz", "close"),
        *wait_database(),
        ("push.c", 0), ("sysreq.c", script.native("datGetNum")), ("stack", 4),
        ("move.alt",), ("zero.pri",), ("jsgeq", "close"),
        # Rows are numbered from 0, columns from 1
        *native("datGetData", ("push.c", 0), ("push.c", 1), ("push.c", title), ("push.c", TITLE_CELLS)),
        *native("datGetData", ("push.c", 0), ("push.c", 2), ("push.c", art), ("push.c", ART_CELLS)),
        "close",
        ("push.c", 0), ("sysreq.c", script.native("datClose")), ("stack", 4),
        "load_end", ("load.s.pri", result), ("stack", frame), ("retn",),
    ]

    # heading(position, text): show the title that was found instead of text
    heading = [
        "heading",
        ("proc",), ("load.pri", title), ("jzer", "generic"),
        ("push.c", title), ("jump", "show"),
        "generic", ("push.s", 16),
        "show", ("push.s", 12), ("push.c", 8), ("call", SET_HEADING), ("retn",),
    ]

    # cover(item): queue the default picture as a fallback, then load the cover
    def message(name):
        return [("push.c", name), ("push.c", 4), ("call", MSG_ID), ("push.pri",), ("push.s", 12)]

    def send_default(wait_for_cover):
        return [("push.c", 0), ("push.c", wait_for_cover), ("push.c", ONE),
                ("push", VAR_DEFAULT_TEX), *message(STR_TEX),
                ("push.c", 24), ("sysreq.c", script.native("SendMessage")), ("stack", 28)]

    path = -256
    cover = [
        "cover",
        ("proc",), ("stack", path),
        ("load.pri", art), ("jzer", "default"),
        *native("sprintf", ("pushaddr", path), ("push.c", data["cover_path"]), ("push.c", art)),
        *send_default(1),
        ("pushaddr", path), *message(STR_DCDE),
        ("push.c", 12), ("sysreq.c", script.native("SendMessageStr")), ("stack", 16),
        ("jump", "cover_end"),
        "default", *send_default(0),
        "cover_end", ("zero.pri",), ("stack", -path), ("retn",),
    ]
    return load + heading + cover


def patch(original):
    script = Script(original)

    # New strings and variables go after the existing data
    data, cells = {}, []
    for name, content in (("game_id", [encode(0)] * GAME_ID_CELLS),
                          ("title", [encode(0)] * TITLE_CELLS),
                          ("art", [encode(0)] * ART_CELLS),
                          ("cover_path", pack_string(COVER_PATH)),
                          ("database", pack_string(TITLE_DB)),
                          ("query", pack_string(TITLE_QUERY)),
                          ("version", pack_string(VERSION))):
        data[name] = script.hea - script.dat + 4 * len(cells)
        cells += content

    base = script.dat - script.cod
    source = functions(script, data)
    code = assemble(source, base)
    labels = label_addresses(source, base)

    for address, old, new in ((LOAD_CALL, LOAD_LIST, labels["load"]),
                              (TITLE_CALL, SET_HEADING, labels["heading"])):
        if script.cells[address // 4:address // 4 + 2] != [encode(OPCODES["call"]), encode(old)]:
            raise ValueError(f"unexpected code at {address:#x}")
        script.cells[address // 4 + 1] = encode(new)

    hook = assemble([("push.s", -4), ("push.c", 4), ("call", labels["cover"]),
                     ("jump", COVER_HOOK_RETURN)], COVER_HOOK)
    if len(hook) != COVER_HOOK_CELLS:
        raise ValueError("hook has the wrong size")
    script.cells[COVER_HOOK // 4:COVER_HOOK // 4 + COVER_HOOK_CELLS] = hook
    return script.build(code, cells)


def main():
    if len(sys.argv) < 3 or sys.argv[1] not in ("status", "patch"):
        sys.exit("Usage: patch-disc-art.py status <game.amx> | patch <game.amx> <output>")

    with open(sys.argv[2], "rb") as f:
        data = f.read()
    original = hashlib.sha256(data).hexdigest() == ORIGINAL_SHA256

    if sys.argv[1] == "status":
        if original:
            print("original")
        elif b"".join(pack_string(VERSION)) in data:
            print("patched")
        elif any(b"".join(pack_string(p)) in data for p in (COVER_PATH, OLD_COVER_PATH)):
            print("outdated")
        else:
            print("unknown")
        return

    if not original:
        sys.exit("This version of game.amx is not supported.")
    if len(sys.argv) != 4:
        sys.exit("No output file given.")
    with open(sys.argv[3], "wb") as f:
        f.write(patch(data))


if __name__ == "__main__":
    main()
