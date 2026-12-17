"""Stock backups: what counts as one, and that install and stock write
nothing without it."""

from __future__ import annotations

import struct
from argparse import Namespace
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from auto_rockbox.registry import Context
from auto_rockbox.targets.yp4 import Yp4, commands
from auto_rockbox.targets.yp4.rom import IMAGE_SIZE, SECTOR, crc16
from auto_rockbox.targets.yp4.stockimage import other_bootloader, problems
from auto_rockbox.workspace import Workspace

FIRM, PSMP = 0x10000, 0x3FC000


def image() -> bytearray:
    """A made-up stock image: header, bootloader, FIRM and PSMP"""
    d = bytearray(b"\xff" * IMAGE_SIZE)
    boot, firm = b"boot" * 64, b"firm" * 512
    d[0x60:0x60 + len(boot)] = boot
    d[FIRM:FIRM + len(firm)] = firm
    d[:0x5C] = struct.pack("<4s8I", b"HLKJ", 0x81FC00, 0x820001, 0x60, len(boot),
                           crc16(boot), 2, 0x502, 0xF000).ljust(0x5C, b"\0")
    d[0x5C:0x60] = struct.pack("<I", crc16(bytes(d[:0x5C])))
    d[0xF000:0xF010] = struct.pack("<4I", 2, 3, 0x30, 0)
    d[0xF010:0xF030] = (struct.pack("<4s3I", b"FIRM", FIRM, len(firm), crc16(firm) << 16)
                        + struct.pack("<4s3I", b"PSMP", PSMP, 0x4000, 4))
    return d


def test_problems() -> None:
    assert problems(bytes(image())) == []
    assert problems(b"\xff" * IMAGE_SIZE) == ["no SL6806 boot header"]
    assert problems(bytes(image())[:-1]) == [f"{IMAGE_SIZE - 1} bytes, not {IMAGE_SIZE}"]
    for addr, want in ((0x30, "boot header: wrong CRC"), (0x70, "bootloader: wrong CRC"),
                       (FIRM + 8, "FIRM: wrong CRC")):
        d = image()
        d[addr] ^= 1
        assert problems(bytes(d)) == [want], hex(addr)
    d = image()
    d[PSMP] ^= 1                        # settings change; no check word
    assert problems(bytes(d)) == []
    d[0xF000] = 1
    assert problems(bytes(d)) == ["PSMP: missing"]
    d[0xF000] = 0
    assert problems(bytes(d)) == ["no partition table"]


class FakeRom:
    def __init__(self, flash: bytes) -> None:
        self.contents, self.written, self.was_reset = flash, False, False

    def flash_crcs(self, addrs: list[int]) -> list[int]:
        return [crc16(self.contents[a:a + SECTOR]) for a in addrs]

    def flash(self, _image: bytes) -> None:
        self.written = True

    def program(self, _addr: int, _data: bytes) -> None:
        self.written = True

    def reset(self, _reason: int) -> None:
        self.was_reset = True


def _run(name: str, flash: bytes, backup: bytes | None) -> tuple[int, FakeRom]:
    rom = FakeRom(flash)

    @contextmanager
    def session(_self: Yp4) -> Generator[FakeRom]:
        yield rom

    with TemporaryDirectory() as tmp, mock.patch.object(Yp4, "session", session), \
            mock.patch.object(commands, "Elf"), \
            mock.patch.object(commands, "firm_slot", return_value=[mock.Mock()]):
        conf = {}
        if backup is not None:
            path = Path(tmp) / "stock.bin"
            path.write_bytes(backup)
            conf["stock_image"] = str(path)
        ws = Workspace(Path(tmp), {"targets": {"yp4": conf}})
        ctx = mock.Mock(spec=Context, t=Yp4(ws))
        args = Namespace(image=None, elf=Path("rockbox.elf"), boot=True)
        return getattr(commands, name)(ctx, args), rom


def test_writes_need_a_backup() -> None:
    good = bytes(image())
    bad, other = image(), image()
    bad[FIRM] ^= 1
    other[0x9000] ^= 1                  # below the writable flash, outside any CRC
    for name in ("stock", "install"):
        code, rom = _run(name, good, good)
        assert (code, rom.written, rom.was_reset) == (0, True, True), name
        for backup in (None, bytes(bad), bytes(other)):
            code, rom = _run(name, good, backup)
            assert (code, rom.written, rom.was_reset) == (1, False, False), name


def test_other_bootloader() -> None:
    d = image()
    d[0x9000] ^= 1
    d[FIRM] ^= 1                        # writable: not looked at
    rom = mock.Mock()
    rom.flash_crcs = FakeRom(bytes(d)).flash_crcs
    assert other_bootloader(rom, bytes(image())) == [0x9000]
