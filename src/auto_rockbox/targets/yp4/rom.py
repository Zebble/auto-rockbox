"""The SL6806 boot ROM's USB download mode (301a:2800) and what runs in it.

Two paths, both through smtlink_dump:

- The ROM's own flash commands (`init`, read_flash, check_flash, erase_flash,
  write_flash). They work on the SL6806 (unlike the SL6801's, whose SPI
  controller is unclocked in ROM USB).
- A small Thumb service payload (payload/svc.c) for 32-bit reads and writes,
  the PMU bridge and resets, loaded again for every call so a call that dies
  leaves nothing behind.

Facts and their evidence: docs/yp4/hardware.md in the port tree.

Two traps of this ROM:
- The YP3 (SL6801) shows the same USB IDs. Every session checks the ROM's
  serial (20220320000001 = SL6806) before talking to it.
- After `init`, every RAM load (write_mem, read_mem, simple_exec: the ROM's
  WRITERAM at 0x3fb000) also erases and programs flash sector 0x3FB000. So
  a session runs payload calls before its first flash command where it can,
  and 0x3FB000 is outside WRITABLE and never holds our data.
"""

from __future__ import annotations

import hashlib
import os
import struct
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import IntEnum
from functools import cached_property
from pathlib import Path

from ...errors import ArbError
from ...workspace import ConfigError

ROM_VID, ROM_PID = "301a", "2800"   # boot ROM USB download (and the YP3's: check the serial)
ROM_SERIAL = "20220320000001"       # the SL6806 ROM's serial (smartlink_flash README)
SMTLINK_CHIP = "6806"               # smtlink_dump's chip selector

PAYLOAD_LOAD = 0x806000             # above the ROM's data and stack (ROM vector SP 0x806000)
PAYLOAD_ENTRY = PAYLOAD_LOAD | 1
ARGS = 0x808000                     # struct svc_args {magic, op, a0, a1, a2}
REPLY_BYTES = 64
SVC_MAGIC = 0x56533459              # "Y4SV"
REPLY_MAGIC = 0x50523459            # "Y4RP"

SECTOR = 4096                       # NOR erase sector
IMAGE_SIZE = 4 * 1024 * 1024        # the whole NOR
# Below: boot header, stock bootloader, partition table. From 0x3FB000: the
# ROM's WRITERAM scratch sector, then PSMP (this player's settings).
WRITABLE = (0x10000, 0x3FB000)
FLASH_WINDOW = 0xC00000              # flash offset X runs at FLASH_WINDOW + X (after `init`)
SCRATCH = 0x3FB000                  # programmed by every RAM load after `init`
CRC_BATCH = 128                     # check_flash commands per smtlink_dump call

# SRAM an image may be loaded into: above the payload, its stack and args
# (0x806000..0x808040) and the ROM's own data and stack below them.
LOAD_RANGE = (0x810000, 0x900000)

REASON_FIRMWARE = 0                 # boot reason: the bootloader loads FIRM
REASON_USB = 7                      # boot reason: the bootloader serves ROM USB download

PAYLOAD_SOURCES = ("svc.c", "lcd.c", "adc.c", "sd.c", "svc.h", "entry.S", "svc.ld")
PAYLOAD_CFLAGS = ("-mcpu=cortex-m4", "-mthumb", "-Os", "-ffreestanding", "-fno-builtin",
                  "-nostdlib", "-Wall", "-Wextra", "-ffunction-sections")


class Op(IntEnum):
    INFO = 0            # reply: caller MSP, IPSR, PRIMASK, CONTROL, VTOR, CPUID, reply buffer
    READ32 = 1          # a0 = address
    WRITE32 = 2         # a0 = address, a1 = value; reply: read back
    PMU_READ = 3        # a0 = PMU index
    PMU_WRITE = 4       # a0 = PMU index, a1 = value; reply: read back
    RESET = 5           # a0 = boot reason (0..7), then PMU reset; no reply on success
    LCD_INIT = 6        # pads, clock, LCDC, reset pulse, panel init table (payload/lcd.c)
    LCD_FILL = 7        # a0 = RGB565 colour, a1 = pattern (0 solid, 1 bands + square)
    LCD_BACKLIGHT = 8   # a0 = 0/1: pad 1.3 GPIO out at that level; 2: pad 1.3 to PWM mux
    CPU_CLOCK = 9       # reply: processor clock in Hz (SysTick over 10 ms of the 1 MHz counter)
    LAUNCH = 10         # a0 = Thumb entry, a1 = SP, a2 = VTOR (0 = leave); no reply on success
    ADC_KEYS = 11       # reply: ADC channels 0, 2, 3, 9, bank 1 input, ADC CTRL (payload/adc.c)
    SD_PROBE = 12       # a0 = host 0 (A) or 1 (B): CMD0, CMD8, ACMD41 at 375 kHz (payload/sd.c)


class Status(IntEnum):
    OK = 0
    BAD_ARGS = 1
    PMU = 9
    LCD_BUSY = 10       # the LCDC stayed busy
    LCD_DONE = 11       # a transfer never reported done


INFO_NAMES = ("msp", "ipsr", "primask", "control", "vtor", "cpuid", "reply_buf")


class DeviceError(ArbError):
    """The player did not answer as expected in ROM USB"""


@dataclass(frozen=True)
class UsbId:
    """One USB device as sysfs names it; a re-enumeration gets a new devnum"""

    name: str
    bus: int
    dev: int
    serial: str

    @property
    def node(self) -> Path:
        return Path(f"/dev/bus/usb/{self.bus:03d}/{self.dev:03d}")


def rom_devices() -> list[UsbId]:
    """Every 301a:2800 device, whichever chip (the serial tells them apart)"""
    found = []
    for d in Path("/sys/bus/usb/devices").iterdir():
        try:
            if ((d / "idVendor").read_text().strip(), (d / "idProduct").read_text().strip()) \
                    == (ROM_VID, ROM_PID):
                serial = (d / "serial").read_text().strip() if (d / "serial").exists() else ""
                found.append(UsbId(d.name, int((d / "busnum").read_text()),
                                   int((d / "devnum").read_text()), serial))
        except OSError:
            continue
    return found


def wait_rom(deadline: float, previous: UsbId | None = None,
             tick: Callable[[], None] | None = None) -> UsbId | None:
    """Until exactly one SL6806 ROM device (other than PREVIOUS) is present,
    accessible and stable for three polls"""
    stable, last = 0, None
    while time.monotonic() < deadline:
        if tick:
            tick()
        nodes = [d for d in rom_devices() if d.serial == ROM_SERIAL]
        cur = nodes[0] if len(nodes) == 1 else None
        if cur and cur != previous:
            ok = cur == last and os.access(cur.node, os.R_OK | os.W_OK)
            stable = stable + 1 if ok else 0
            if stable >= 3:
                return cur
        else:
            stable = 0
        last = cur
        time.sleep(0.1)
    return None


def build_payload(out: Path, toolchain: str) -> Path:
    """The payload binary in OUT, rebuilt when its sources or flags change.
    TOOLCHAIN is the arm-none-eabi- prefix (workspace [paths] toolchain)."""
    src = Path(__file__).with_name("payload")
    digest = hashlib.sha256(repr((PAYLOAD_CFLAGS, toolchain)).encode())
    for name in PAYLOAD_SOURCES:
        digest.update((src / name).read_bytes())
    binary, stamp = out / "svc.bin", out / "svc.stamp"
    if binary.exists() and stamp.exists() and stamp.read_text() == digest.hexdigest():
        return binary
    out.mkdir(parents=True, exist_ok=True)
    units = [n for n in PAYLOAD_SOURCES if n.endswith((".c", ".S"))]
    objs = [str(out / Path(n).with_suffix(".o").name) for n in units]
    steps = [
        *([f"{toolchain}gcc", *PAYLOAD_CFLAGS, "-c", str(src / n), "-o", o]
          for n, o in zip(units, objs, strict=True)),
        [f"{toolchain}ld", "-T", str(src / "svc.ld"), "--gc-sections", *objs,
         "-o", str(out / "svc.elf")],
        [f"{toolchain}objcopy", "-O", "binary", "--only-section=.text", str(out / "svc.elf"),
         str(binary)],
    ]
    for argv in steps:
        try:
            subprocess.run(argv, check=True, capture_output=True, text=True)
        except FileNotFoundError as e:
            raise ConfigError(f"[paths] toolchain: {argv[0]} not found (the yp4 payload "
                              "needs arm-none-eabi gcc, ld and objcopy)") from e
        except subprocess.CalledProcessError as e:
            raise DeviceError(f"payload build failed: {e.stderr.strip()}") from e
    stamp.write_text(digest.hexdigest())
    return binary


@dataclass(frozen=True)
class Reply:
    status: Status | int
    words: tuple[int, ...]          # the 16 reply words; results from words[3]

    @property
    def value(self) -> int:
        return self.words[3]


def crc16(data: bytes) -> int:
    """CRC16-CCITT, init 0xFFFF: the ROM's check_flash and every stock check word"""
    c = 0xFFFF
    for b in data:
        c ^= b << 8
        for _ in range(8):
            c = ((c << 1) ^ 0x1021) & 0xFFFF if c & 0x8000 else (c << 1) & 0xFFFF
    return c


def _hex_lines(text: str, header: str, nbytes: int) -> bytes:
    """The bytes smtlink_dump's print_mem printed after a HEADER line"""
    lines = text.splitlines()
    at = next((i for i, line in enumerate(lines) if line.startswith(header)), None)
    if at is None:
        raise DeviceError(f"no '{header}' in: {text.strip()[-200:]}")
    out = bytearray()
    for line in lines[at + 1:]:
        if len(out) >= nbytes:
            break
        out += bytes(int(t, 16) for t in line.split("|")[0].split())
    if len(out) != nbytes:
        raise DeviceError(f"short reply ({len(out)} of {nbytes} bytes)")
    return bytes(out)


class Rom:
    """One conversation with the ROM. Not locked: callers hold the target's
    device lock around it."""

    def __init__(self, smtlink: Path, payload: Callable[[], Path]) -> None:
        self.tool = smtlink
        self._build = payload
        self._tmp = tempfile.TemporaryDirectory(prefix="arb-yp4-")
        self.tmp = Path(self._tmp.name)
        self.flash_ready = False    # `init` sent in this conversation

    @cached_property
    def payload(self) -> Path:
        return self._build()

    def close(self) -> None:
        self._tmp.cleanup()

    def check_device(self) -> UsbId:
        """The one attached ROM device must be an SL6806 (a YP3 shares the IDs)"""
        devs = rom_devices()
        if len(devs) != 1:
            raise DeviceError(f"{len(devs)} ROM USB devices attached (301a:2800); "
                              "leave exactly one")
        if devs[0].serial != ROM_SERIAL:
            raise DeviceError(f"ROM USB device serial {devs[0].serial!r} is not an SL6806 "
                              f"({ROM_SERIAL}); another player (a YP3?) is attached")
        return devs[0]

    def smtlink(self, *cmds: str | int | Path, timeout: float = 20.0,
                usb_timeout_ms: int | None = None) -> str:
        argv = [str(self.tool), "--id", f"{ROM_VID}:{ROM_PID}", "--wait", "1",
                "chip", SMTLINK_CHIP]
        if usb_timeout_ms:
            argv += ["timeout", str(usb_timeout_ms)]
        argv += [str(c) for c in cmds]
        try:
            p = subprocess.run(argv, capture_output=True, timeout=timeout, text=True,
                               check=False)
        except subprocess.TimeoutExpired as e:
            raise DeviceError(f"smtlink timeout: {' '.join(map(str, cmds))[:120]}") from e
        if p.returncode:
            raise DeviceError(f"smtlink rc={p.returncode}: {p.stderr.strip()[-300:]}")
        return p.stderr

    # ---- the service payload ----

    def call(self, op: Op, a0: int = 0, a1: int = 0, a2: int = 0, *,
             usb_timeout_ms: int | None = None) -> Reply:
        args = self.tmp / "args.bin"
        args.write_bytes(struct.pack("<5I", SVC_MAGIC, op, a0, a1, a2))
        text = self.smtlink("write_mem", hex(PAYLOAD_LOAD), 0, 0, self.payload,
                            "write_mem", hex(ARGS), 0, 0, args,
                            "exec_ret", hex(PAYLOAD_ENTRY), REPLY_BYTES,
                            usb_timeout_ms=usb_timeout_ms)
        words = struct.unpack("<16I", _hex_lines(text, f"result ({REPLY_BYTES})", REPLY_BYTES))
        if words[0] != REPLY_MAGIC or words[1] != op:
            raise DeviceError(f"{op.name.lower()}: bad reply {[hex(w) for w in words[:4]]}")
        st = words[2]
        return Reply(Status(st) if st in Status._value2member_map_ else st, words)

    def ok(self, op: Op, a0: int = 0, a1: int = 0, a2: int = 0) -> Reply:
        r = self.call(op, a0, a1, a2)
        if r.status != Status.OK:
            raise DeviceError(f"{op.name.lower()} {a0:#x} {a1:#x}: {_status(r.status)}")
        return r

    def info(self) -> dict[str, int]:
        return dict(zip(INFO_NAMES, self.ok(Op.INFO).words[3:3 + len(INFO_NAMES)], strict=True))

    def cpu_hz(self) -> int:
        return self.ok(Op.CPU_CLOCK).value

    def read32(self, addr: int) -> int:
        return self.ok(Op.READ32, addr).value

    def write32(self, addr: int, value: int) -> int:
        return self.ok(Op.WRITE32, addr, value).value

    def pmu_read(self, index: int) -> int:
        return self.ok(Op.PMU_READ, index).value & 0xFF

    def pmu_ack(self, index: int, bits: int) -> int:
        """Write BITS to a write-1-to-clear event register (no read-back
        check: the other pending bits stay); returns what it reads after"""
        return self.ok(Op.PMU_WRITE, index, bits & 0xFF).value & 0xFF

    def pmu_write(self, index: int, value: int) -> None:
        back = self.ok(Op.PMU_WRITE, index, value & 0xFF).value & 0xFF
        if back != value & 0xFF:
            raise DeviceError(f"pmu {index:#x}: wrote {value & 0xFF:#x}, reads {back:#x}")

    def lcd(self, op: Op, a0: int = 0, a1: int = 0) -> Reply:
        """A display op; the reply's status says whether it got through"""
        return self.call(op, a0, a1, usb_timeout_ms=15000)

    def load(self, addr: int, data: bytes) -> None:
        """Write DATA to SRAM at ADDR, inside LOAD_RANGE, through the ROM.
        Refused after `init` in this conversation: then every RAM load also
        programs flash sector 0x3FB000."""
        if not (LOAD_RANGE[0] <= addr and addr + len(data) <= LOAD_RANGE[1]):
            raise ValueError(f"load {addr:#x}+{len(data):#x} outside SRAM "
                             f"[{LOAD_RANGE[0]:#x}, {LOAD_RANGE[1]:#x})")
        if self.flash_ready:
            raise DeviceError("RAM load after a flash command in the same session")
        f = self.tmp / "load.bin"
        f.write_bytes(data)
        self.smtlink("write_mem", hex(addr), 0, 0, f, timeout=60 + len(data) / 100_000)

    def adc_keys(self) -> tuple[list[int], int]:
        """The key ladder channels (0, 2, 3, 9) and bank 1's input word; the
        first call sets the ADC and the key and detect pads up"""
        w = self.ok(Op.ADC_KEYS).words
        return list(w[3:7]), w[7]

    def read_mem(self, addr: int, n: int) -> bytes:
        """N bytes of memory at ADDR, read by the ROM itself (no payload)"""
        f = self.tmp / "read.bin"
        self.smtlink("read_mem", hex(addr), hex(n), f, timeout=30 + n / 100_000)
        data = f.read_bytes()
        if len(data) != n:
            raise DeviceError(f"read_mem {addr:#x}: {len(data)} of {n} bytes")
        return data

    def read_mem_init(self, addr: int, n: int) -> bytes:
        """read_mem() with the flash `init` first. The stock bootloader's USB
        download (boot reason 7) wedges without it: the read stub goes
        through a flash program (SCRATCH) that never ends with the
        controller off (found by jaydens-tasty-slop, auto-rockbox)."""
        f = self.tmp / "read.bin"
        f.unlink(missing_ok=True)
        self.smtlink("init", "read_mem", hex(addr), hex(n), f, timeout=60 + n / 20_000)
        self.flash_ready = True
        data = f.read_bytes() if f.exists() else b""
        if len(data) != n:
            raise DeviceError(f"read_mem {addr:#x}: {len(data)} of {n} bytes")
        return data

    def launch(self, entry: int, sp: int, vtor: int = 0) -> None:
        """Hand the CPU to a loaded image; the ROM's USB stops answering,
        so a call that times out is the good outcome"""
        try:
            r = self.call(Op.LAUNCH, entry, sp, vtor, usb_timeout_ms=2000)
        except DeviceError:
            return
        raise DeviceError(f"launch {entry:#x}: {_status(r.status)}")

    def reset(self, reason: int) -> UsbId | None:
        """Sets the boot reason and resets the PMU: REASON_FIRMWARE boots the
        flashed firmware, REASON_USB comes back in USB download through the
        stock bootloader. The player drops off USB, so no reply is the good
        outcome; returns the ROM device it was, to wait for a new one."""
        before = rom_devices()
        try:
            r = self.call(Op.RESET, reason, usb_timeout_ms=3000)
        except DeviceError:
            return before[0] if before else None
        raise DeviceError(f"reset returned {_status(r.status)} "
                          f"pmu13/14={[hex(x) for x in r.words[3:5]]}")

    # ---- the ROM's flash commands ----

    def _flash(self, *cmds: str | int | Path, timeout: float = 60.0) -> str:
        pre: tuple[str, ...] = () if self.flash_ready else ("init",)
        text = self.smtlink(*pre, *cmds, timeout=timeout, usb_timeout_ms=10000)
        self.flash_ready = True
        return text

    def flash_on(self) -> None:
        """Send `init` once: the flash controller clocked and the window on
        (single line). After a replug the controller is off (its registers
        and clock read 0), and an image that reads the window or sends it a
        command then stalls the bus."""
        if not self.flash_ready:
            self._flash()

    def read_flash(self, addr: int, n: int) -> bytes:
        if addr < 0 or n < 0 or addr + n > IMAGE_SIZE:
            raise ValueError(f"flash read {addr:#x}+{n:#x} outside the flash")
        out = self.tmp / "flash.bin"
        out.unlink(missing_ok=True)
        self._flash("read_flash", hex(addr), hex(n), out, timeout=60 + n / 100_000)
        data = out.read_bytes() if out.exists() else b""
        if len(data) != n:
            raise DeviceError(f"flash read {addr:#x}: {len(data)} of {n} bytes")
        return data

    def flash_crcs(self, addrs: list[int], n: int = SECTOR) -> list[int]:
        """The ROM's CRC16 of flash [a, a+N) for each a in ADDRS, CRC_BATCH per call"""
        out: list[int] = []
        for i in range(0, len(addrs), CRC_BATCH):
            batch = addrs[i:i + CRC_BATCH]
            cmds: list[str | int | Path] = []
            for a in batch:
                cmds += ["check_flash", hex(a), hex(n)]
            text = self._flash(*cmds)
            crcs = [int(line.split(":")[1], 16) for line in text.splitlines()
                    if line.startswith("flash_crc:")]
            if len(crcs) != len(batch):
                raise DeviceError(f"check_flash: {len(crcs)} CRCs for {len(batch)} ranges")
            out += crcs
        return out

    def write_sector(self, addr: int, data: bytes) -> None:
        """Erase and program one sector inside WRITABLE; smtlink_dump's writer
        verifies it with the ROM's CRC and fails otherwise"""
        if addr % SECTOR or len(data) != SECTOR or not WRITABLE[0] <= addr < WRITABLE[1]:
            raise ValueError(f"sector {addr:#x}: outside the writable flash "
                             f"[{WRITABLE[0]:#x}, {WRITABLE[1]:#x})")
        f = self.tmp / "sector.bin"
        f.write_bytes(data)
        self._flash("write_flash", hex(addr), 0, hex(SECTOR), f)

    def program(self, addr: int, data: bytes, echo: Callable[[str], None] = print) -> int:
        """Puts DATA at flash offset ADDR (sector-aligned, inside WRITABLE;
        the last sector's tail is 0xFF): writes only the sectors whose CRC
        differs, then checks those again. The number of sectors written."""
        n = -(-len(data) // SECTOR) * SECTOR
        if addr % SECTOR or not (WRITABLE[0] <= addr and addr + n <= WRITABLE[1]):
            raise ValueError(f"flash {addr:#x}+{n:#x}: outside the writable flash "
                             f"[{WRITABLE[0]:#x}, {WRITABLE[1]:#x}) or not sector-aligned")
        data = data.ljust(n, b"\xff")
        addrs = list(range(addr, addr + n, SECTOR))
        want = {a: crc16(data[a - addr:a - addr + SECTOR]) for a in addrs}
        t0 = time.monotonic()
        diff = [a for a, got in zip(addrs, self.flash_crcs(addrs), strict=True) if got != want[a]]
        for a in diff:
            self.write_sector(a, data[a - addr:a - addr + SECTOR])
        if diff:
            still = [hex(a) for a, got in zip(diff, self.flash_crcs(diff), strict=True)
                     if got != want[a]]
            if still:
                raise DeviceError(f"verify failed: {still}")
        echo(f"flash {addr:#x}+{n:#x}: {len(diff)} of {len(addrs)} sectors written "
             f"({time.monotonic() - t0:.1f} s)")
        return len(diff)

    def flash(self, image: bytes, echo: Callable[[str], None] = print) -> None:
        """Writes the sectors of IMAGE (a whole-flash image) that differ from
        the flash, inside WRITABLE only, then checks them all again"""
        if len(image) != IMAGE_SIZE:
            raise ValueError(f"a flash image is {IMAGE_SIZE} bytes, not {len(image)}")
        t0 = time.monotonic()
        addrs = list(range(WRITABLE[0], WRITABLE[1], SECTOR))
        want = {a: crc16(image[a:a + SECTOR]) for a in addrs}
        diff = [a for a, got in zip(addrs, self.flash_crcs(addrs), strict=True) if got != want[a]]
        echo(f"{len(diff)} sectors to write")
        for n, a in enumerate(diff):
            self.write_sector(a, image[a:a + SECTOR])
            if n % 16 == 15:
                echo(f"  {n + 1}/{len(diff)}")
        still = [hex(a) for a, got in zip(diff, self.flash_crcs(diff), strict=True)
                 if got != want[a]]
        if still:
            raise DeviceError(f"verify failed: {still}")
        echo(f"flash verified ({time.monotonic() - t0:.1f} s)")


def _status(st: Status | int) -> str:
    return st.name.lower() if isinstance(st, Status) else f"status {st}"
