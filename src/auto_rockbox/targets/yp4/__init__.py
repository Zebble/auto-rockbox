"""The YP4: a cheap SL6806 MP3 player (Cortex-M4F, 1 MiB SRAM, 512 KiB boot
ROM, 4 MiB SPI NOR run in place at 0xc00000, SD card, colour LCD, FM, BT).

The host reaches it through the boot ROM's USB download mode (rom.py): M
held while USB is plugged in (the ROM's strap on pad 1.9), or the stock
bootloader's boot reason 7 after a PMU reset. Flash goes through the ROM's
own commands; PMU access and resets through a service payload.

Bring-up state: there is no YP4 dev build yet, so the dev loop (launch,
wait_return, read_log) is not wired; what works is the ROM side: state,
PMU, battery and charger guard, flash read/write inside WRITABLE, and the
resets into stock firmware and back into USB download.
"""

from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path

from ...lock import DeviceLock
from ...registry import register_target
from ...target import Battery, Lcd, RunRequest, Target, Unsupported
from ...workspace import ConfigError
from .power import guard
from .rom import ROM_PID, ROM_VID, DeviceError, Rom, build_payload, rom_devices

CHARGE_LIMIT_MV = 4180                  # the charge guard's default


@register_target
class Yp4(Target):
    """SL6806 player, reached through its boot ROM's USB download mode.

    Config ([targets.yp4] in auto-rockbox.toml):
        smtlink        the smtlink_dump binary (the smartlink_flash project) that
                       talks to ROM USB; required by every command that does
        stock_image    a full 4 MiB read of this player's flash (stock), for
                       `stock`; no default. Private: it holds this player's
                       settings (PSMP).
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
    lcd = Lcd(240, 320)                 # GUESS: the panel's size is not measured yet
    key_letters = "UDLRS"               # GUESS: d-pad + select until the key driver exists
    capabilities = frozenset({"battery"})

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

    # The dev loop needs a YP4 dev build (docs/yp4/TODO.md, Phase 2)

    def launch(self, req: RunRequest) -> None:
        raise Unsupported("yp4: no dev build yet (launch)")

    def wait_return(self, deadline: float, tick: Callable[[], None]) -> bool:
        raise Unsupported("yp4: no dev build yet (wait_return)")

    def read_log(self, elf: Path | None = None) -> str:
        raise Unsupported("yp4: no dev build yet (read_log)")


from . import commands  # noqa: E402, F401  (it registers, and uses Yp4)
