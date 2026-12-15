"""The FIRM slot image that the unmodified stock bootloader starts at power-on
(docs/yp4/hardware.md, Boot chain; re-yp4 xip-facts Q4).

The bootloader follows the first partition entry (flash 0xF014, which points
at 0x10000), reads a 0x30-byte header there, copies header[0x18] bytes from
the slot + 0x430 to header[0x10] in SRAM with flash commands and jumps to
header[0x14]. No CRC, tag or timestamp is checked. The copy must stay clear
of the bootloader's own live SRAM (from BL_RAM up).

So an image is its SRAM part (start-up, SRAM code, initialised data) behind
a header at the slot, and its flash part where it is linked in the window."""

from __future__ import annotations

import struct
from dataclasses import dataclass

from ...elf import Elf
from .rom import FLASH_WINDOW, LOAD_RANGE, WRITABLE, DeviceError

FIRM_SLOT = 0x10000         # flash offset the partition table points at
HEADER = 0x30               # header bytes; then 0x400 bytes the bootloader skips
PAYLOAD = FIRM_SLOT + HEADER + 0x400
BL_RAM = 0x81FC00           # the bootloader's image, BSS and stack start here
# The build's XIP codec area image (rockbox: make xipcodecs) and its flash
# offset (yp4.h XIP_CODEC_AREA_START less the window)
XIP_CODECS = "lib/rbcodec/codecs/xip/codecs.flash"
XIP_CODEC_AREA = 0x100000


@dataclass(frozen=True)
class Part:
    offset: int             # flash offset
    data: bytes


def firm_slot(elf: Elf) -> list[Part]:
    """The flash parts that make ELF start from the stock bootloader: the
    slot (header + SRAM part), the ELF's segments in the flash window and,
    if the build made one, its XIP codec area"""
    ram, flash = [], []
    for s in (s for s in elf.segments if s.memsz):
        if LOAD_RANGE[0] <= s.paddr < LOAD_RANGE[1]:
            if s.data:
                ram.append(s)
        elif FLASH_WINDOW + WRITABLE[0] <= s.paddr < FLASH_WINDOW + WRITABLE[1]:
            if len(s.data) != s.memsz:
                raise DeviceError(f"flash segment {s.paddr:#x} has a BSS part")
            flash.append(Part(s.paddr - FLASH_WINDOW, s.data))
        else:
            raise DeviceError(f"segment {s.paddr:#x}+{s.memsz:#x} in neither SRAM nor "
                              "the writable flash window")
    if not ram:
        raise DeviceError("no SRAM part to load")
    load = min(s.paddr for s in ram)
    end = max(s.paddr + len(s.data) for s in ram)
    if end > BL_RAM:
        raise DeviceError(f"SRAM part {load:#x}..{end:#x} reaches the bootloader's "
                          f"live SRAM at {BL_RAM:#x}")
    blob = bytearray(end - load)
    for s in ram:
        blob[s.paddr - load:s.paddr - load + len(s.data)] = s.data
    if not elf.entry & 1 or not load <= elf.entry & ~1 < end:
        raise DeviceError(f"entry {elf.entry:#x} is not Thumb code in the SRAM part")
    header = struct.pack("<12I", HEADER, 0, 0, 0, load, elf.entry, len(blob),
                         0, 0, 0, 0, 0)
    slot = header + b"\xff" * (PAYLOAD - FIRM_SLOT - HEADER) + bytes(blob)
    slot_end = FIRM_SLOT + len(slot)
    for p in flash:
        if p.offset < slot_end and p.offset + len(p.data) > FIRM_SLOT:
            raise DeviceError(f"flash segment {p.offset:#x} overlaps the slot "
                              f"{FIRM_SLOT:#x}..{slot_end:#x}")
    xip = elf.path.parent / XIP_CODECS
    if xip.exists():
        area = Part(XIP_CODEC_AREA, xip.read_bytes())
        area_end = area.offset + len(area.data)
        if area_end > WRITABLE[1]:
            raise DeviceError(f"{xip}: ends at {area_end:#x}, past the writable flash")
        for p in flash:
            if p.offset < area_end and p.offset + len(p.data) > area.offset:
                raise DeviceError(f"flash segment {p.offset:#x} overlaps the XIP codec "
                                  f"area {area.offset:#x}..{area_end:#x}")
        flash.append(area)
    return [Part(FIRM_SLOT, slot), *flash]
