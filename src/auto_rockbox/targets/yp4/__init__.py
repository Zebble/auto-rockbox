"""The YP4: a cheap SL6806 MP3 player (Cortex-M4F, 1 MiB SRAM, 512 KiB boot
ROM, 4 MiB SPI NOR run in place at 0xc00000, SD card, colour LCD, FM, BT).

The host reaches it through the boot ROM's USB download mode (rom.py): M
held while USB is plugged in (the ROM's strap on pad 1.9), or the stock
bootloader's boot reason 7 after a PMU reset. Flash goes through the ROM's
own commands; PMU access and resets through a service payload.

The dev loop runs images from SRAM (0x810000 up): the host writes the run
config into the dev block (devblock.py), loads the ELF's segments and starts
it; the image logs into the dev block's ring and, after the run's time, goes
back to ROM USB by itself (sl6806_return_to_rom in the port), where the host
reads the log. A hung image needs M + plug in again.
"""

from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path

from ...elf import Elf
from ...lock import DeviceLock
from ...registry import register_target
from ...target import Battery, Lcd, RunRequest, Target
from ...workspace import ConfigError
from . import devblock
from .native import firm_slot
from .power import guard
from .rom import (
    FLASH_WINDOW,
    LOAD_RANGE,
    ROM_PID,
    ROM_VID,
    WRITABLE,
    DeviceError,
    Rom,
    UsbId,
    build_payload,
    rom_devices,
    wait_rom,
)

CHARGE_LIMIT_MV = 4180                  # the charge guard's default


@register_target
class Yp4(Target):
    """SL6806 player, reached through its boot ROM's USB download mode.

    Config ([targets.yp4] in auto-rockbox.toml):
        smtlink        the smtlink_dump binary (the smartlink_flash project) that
                       talks to ROM USB; required by every command that does
        stock_image    a full 4 MiB read of this player's flash (stock), for
                       `stock`, and checked before `install`; no default.
                       Private: it holds this player's settings (PSMP).
        charge_limit_mv = 4180
                       before a run the charger goes off at or above this
        battery_log = "<paths.build>/yp4-battery.log"
                       a line per battery reading and charger change
        lock = "auto-rockbox-yp3.lock"
                       the device lock file in the temp dir: shared with the YP3
                       by default, since both answer as 301a:2800 in ROM USB
    The service payload is built with the workspace's cross toolchain
    ([paths] toolchain, arm-none-eabi-).
    """

    name = "yp4"
    summary = "SL6806, 4 MiB NOR (XIP), 1 MiB SRAM; boot ROM USB 301a:2800 (M + plug in)"
    lcd = Lcd(240, 296)                 # measured (docs/yp4/hardware.md, Panel)
    key_letters = "UDLRSMB"             # d-pad, S = centre (PMU power key), M, B = Back
    capabilities = frozenset({"battery"})
    return_line = devblock.RETURN_LINE

    _crashlog = False   # the last launch had crashlog=1

    def lock(self) -> DeviceLock:
        return DeviceLock(self.name, file=self.conf.string("lock", "auto-rockbox-yp3.lock"))

    @property
    def battery_log(self) -> Path:
        return self.conf.path("battery_log", str(self.ws.build_dir / "yp4-battery.log"))

    def _transport(self) -> Rom:
        if "smtlink" not in self.conf.data:
            raise ConfigError(f"[targets.{self.name}] smtlink: the path of the smtlink_dump "
                              "binary (smartlink_flash) is needed to reach ROM USB")
        tool = self.conf.path("smtlink")
        if not tool.is_file():
            raise ConfigError(f"[targets.{self.name}] smtlink: {tool} does not exist")
        prefix = self.ws.tool("")
        return Rom(tool, lambda: build_payload(self.ws.build_dir / "arb" / self.name, prefix))

    @contextmanager
    def rom(self) -> Generator[Rom]:
        """The player in ROM USB, checked to be an SL6806; the caller holds
        the device lock"""
        if not rom_devices():
            raise DeviceError(f"no ROM USB device ({ROM_VID}:{ROM_PID}): hold M and "
                              "plug in USB")
        rom = self._transport()
        try:
            rom.check_device()
            yield rom
        finally:
            rom.close()

    @contextmanager
    def session(self) -> Generator[Rom]:
        """rom() under the device lock"""
        with self.lock(), self.rom() as rom:
            yield rom

    def battery(self) -> Battery:
        """The caller holds the device lock (commands/core.py battery)"""
        with self.rom() as rom:
            return guard(rom, self.conf.integer("charge_limit_mv", CHARGE_LIMIT_MV),
                         self.battery_log)

    # ---- the dev loop ----

    @staticmethod
    def start(rom: Rom, elf: Elf, sp: int = LOAD_RANGE[1]) -> UsbId:
        """Load ELF's segments into SRAM, write those in the flash window to
        flash with the FIRM slot (changed sectors only), and start it; the ROM device it was, to
        wait for a new one. Segments anywhere else (the dev block, the boot
        loader's or the settings' flash) are refused before anything is
        written."""
        segs = [s for s in elf.segments if s.memsz]
        ram, flash = [], []
        for s in segs:
            end = s.paddr + s.memsz
            if LOAD_RANGE[0] <= s.paddr and end <= devblock.DEV_BLOCK:
                ram.append(s)
            elif (FLASH_WINDOW + WRITABLE[0] <= s.paddr
                  and end <= FLASH_WINDOW + WRITABLE[1] and len(s.data) == s.memsz):
                flash.append(s)
            else:
                raise DeviceError(f"segment {s.paddr:#x}+{s.memsz:#x} neither in SRAM "
                                  f"[{LOAD_RANGE[0]:#x}, {devblock.DEV_BLOCK:#x}) nor in "
                                  f"the writable flash window")
        # SRAM first: after the flash `init` every RAM load also rewrites the
        # ROM's scratch sector (module docstring). `init` turns the window on.
        for s in ram:
            if s.data:
                rom.load(s.paddr, s.data)
        # An image with code in flash also gets the FIRM slot, so the stock
        # bootloader starts the same build at power-on (native.py); one that
        # runs from SRAM alone leaves the installed one.
        if flash:
            for p in firm_slot(elf):
                rom.program(p.offset, p.data)
        rom.flash_on()      # every image starts with the controller on
        old = rom.check_device()
        rom.launch(elf.entry, sp)
        return old

    def launch(self, req: RunRequest) -> None:
        config = devblock.run_config(self.run_config(req))
        self._crashlog = "crashlog" in req.settings
        elf = Elf(req.image)
        with self.rom() as rom:
            rom.load(devblock.CFG, config)
            rom.load(devblock.LOG, devblock.EMPTY_LOG_HEADER)
            self._before = self.start(rom, elf)
        print(f"launched {req.image.name} (entry {elf.entry:#x}); return after {req.seconds} s")

    def wait_return(self, deadline: float, tick: Callable[[], None]) -> bool:
        return wait_rom(deadline, self._before, tick) is not None

    def read_log(self, elf: Path | None = None) -> str:
        with self.rom() as rom:
            # after a crashlog=1 run the player may be in the bootloader's mode
            read = rom.read_mem_init if self._crashlog else rom.read_mem
            raw = read(devblock.LOG, devblock.LOG_HEADER + devblock.RING_BYTES)
        head = devblock.log_header(raw[:devblock.LOG_HEADER])
        text = devblock.log_text(head.total, raw[devblock.LOG_HEADER:])
        if self._crashlog and devblock.RETURN_LINE not in text and "FAULT: " not in text:
            text += ("-- the run ended in a reset: now in the bootloader's USB download "
                     "(only `arb yp4 ram` works there; M + reset for the rest)\n")
        return text if head.boots == 1 else text + f"-- {head.boots} boots since the launch\n"


from . import commands  # noqa: E402, F401  (it registers, and uses Yp4)
