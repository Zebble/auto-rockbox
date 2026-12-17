"""Is a flash image a whole, undamaged stock image? Read from the image's own
check words (docs/yp4/hardware.md, Layout): the boot header, the bootloader it
points at and every partition carry a CRC16, except PSMP, this player's
settings. A flash that holds Rockbox fails at FIRM."""

from __future__ import annotations

import struct

from .rom import IMAGE_SIZE, SECTOR, WRITABLE, Rom, crc16

MAGIC = b"HLKJ"
HEADER_CRC = 0x5C                       # CRC16 of the header's bytes before it
MAX_PARTITIONS = 16
SETTINGS = b"PSMP"                      # no CRC: the field is 4
NEEDED = {b"FIRM", SETTINGS}


def problems(image: bytes) -> list[str]:
    """What is wrong with IMAGE as a stock backup; empty: nothing found"""
    if len(image) != IMAGE_SIZE:
        return [f"{len(image)} bytes, not {IMAGE_SIZE}"]
    if image[:4] != MAGIC:
        return ["no SL6806 boot header"]
    out: list[str] = []
    if crc16(image[:HEADER_CRC]) != struct.unpack_from("<I", image, HEADER_CRC)[0]:
        out.append("boot header: wrong CRC")
    src, size, crc = struct.unpack_from("<3I", image, 0xC)
    table = struct.unpack_from("<I", image, 0x20)[0]
    if src + size > WRITABLE[0] or crc16(image[src:src + size]) != crc:
        out.append("bootloader: wrong CRC")
    if table + 16 * (MAX_PARTITIONS + 1) > WRITABLE[0]:
        return [*out, "no partition table"]
    count = struct.unpack_from("<I", image, table)[0]
    if not 0 < count <= MAX_PARTITIONS:
        return [*out, "no partition table"]
    tags = set()
    for i in range(count):
        tag, start, size, check = struct.unpack_from("<4s3I", image, table + 16 * (i + 1))
        tags.add(tag)
        name = tag.decode("ascii", "replace")
        if start + size > IMAGE_SIZE:
            out.append(f"{name}: past the end of the flash")
        elif tag != SETTINGS and crc16(image[start:start + size]) != check >> 16:
            out.append(f"{name}: wrong CRC")
    out += [f"{t.decode()}: missing" for t in sorted(NEEDED - tags)]
    return out


def other_bootloader(rom: Rom, image: bytes) -> list[int]:
    """The sectors below the writable flash (boot header, bootloader,
    partition table: never written) where the player differs from IMAGE"""
    addrs = list(range(0, WRITABLE[0], SECTOR))
    return [a for a, got in zip(addrs, rom.flash_crcs(addrs), strict=True)
            if got != crc16(image[a:a + SECTOR])]
