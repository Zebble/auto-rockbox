"""The cell and the charger from ROM USB, through the payload's PMU access.

Nothing in ROM USB supervises the charger: it stays as stock last left it
(found off after M + plug-in, but stock turns it on at "vbus in"). So a run
switches it off at a limit before it starts. Facts (docs/yp4/hardware.md,
"Power"; measured 2026-12-14 unless marked):
    PMU 0x17 bit 2      charger on (measured: +~120 mV at the cell when set)
    PMU 0x2A bit 2      VBUS present
    battery one-shot    0x47 = 0x01 (ADC on), wait for 0x30 bit 0 (sample
                        done), 0x47 = 0x11, read 0x2E, 0x47 = 0, write 0x30 =
                        0x01 (clears bit 0 only). Bit 4 alone reads 0.
    mV = 2800 + 14.173 * (raw & 0x7F)   stock's conversion; not yet checked
                                        against a meter
"""

from __future__ import annotations

import time
from pathlib import Path

from ...target import Battery
from .rom import DeviceError, Rom

PMU_CHARGE = 0x17           # bit 2: the charger on
CHARGE_ON = 0x04
PMU_POWER = 0x2A            # bit 2: VBUS present
EXT_POWER = 0x04
PMU_ADC = 0x47              # 0x01: ADC on; 0x11: ADC on + sample into PMU_BATTERY
ADC_ON = 0x01
ADC_SAMPLE = 0x10
PMU_EVENTS = 0x30           # bit 0: battery sample done (write 1 to clear)
SAMPLE_DONE = 0x01
PMU_BATTERY = 0x2E          # the battery sample, low 7 bits
PLAUSIBLE_MV = (3000, 4400)  # a reading outside this is a failed read, not a cell


def millivolts(raw: int) -> int:
    return int(2800 + 14.173 * (raw & 0x7F))


def read_millivolts(rom: Rom) -> int:
    old = rom.pmu_read(PMU_ADC)
    rom.pmu_write(PMU_ADC, ADC_ON)
    try:
        for _ in range(10):
            if rom.pmu_read(PMU_EVENTS) & SAMPLE_DONE:
                break
            time.sleep(0.05)
        else:
            raise DeviceError("battery: no sample-done (PMU 0x30 bit 0)")
        rom.pmu_write(PMU_ADC, ADC_ON | ADC_SAMPLE)
        raw = rom.pmu_read(PMU_BATTERY)
    finally:
        rom.pmu_write(PMU_ADC, old)
        rom.pmu_ack(PMU_EVENTS, SAMPLE_DONE)
    mv = millivolts(raw)
    if not PLAUSIBLE_MV[0] <= mv <= PLAUSIBLE_MV[1]:
        raise DeviceError(f"battery: implausible reading {mv} mV (raw {raw:#x})")
    return mv


def guard(rom: Rom, limit_mv: int, log: Path, stop: bool = False) -> Battery:
    """Reads the cell; the charger goes off at LIMIT_MV, or at any voltage
    with STOP. One line per call in LOG."""
    charge = rom.pmu_read(PMU_CHARGE)
    on = bool(charge & CHARGE_ON)
    note = ""
    try:
        mv = read_millivolts(rom)
    except DeviceError:
        if on:      # no trustworthy reading: never leave it charging unseen
            rom.pmu_write(PMU_CHARGE, charge & ~CHARGE_ON)
            _log(log, "battery unreadable, charger was on -> charging disabled")
        raise
    vbus = bool(rom.pmu_read(PMU_POWER) & EXT_POWER)
    msg = (f"battery ~{mv} mV, charging {'on' if on else 'off'} (pmu17={charge:#x}), "
           f"vbus {'in' if vbus else 'out'}")
    if on and (stop or mv >= limit_mv):
        rom.pmu_write(PMU_CHARGE, charge & ~CHARGE_ON)
        on = False
        note = "charging disabled" + ("" if stop else f" (limit {limit_mv} mV)")
        msg += " -> " + note
    _log(log, msg)
    return Battery(mv, on, note)


def set_charging(rom: Rom, on: bool) -> int:
    p17 = rom.pmu_read(PMU_CHARGE)
    want = p17 | CHARGE_ON if on else p17 & ~CHARGE_ON
    if want != p17:
        rom.pmu_write(PMU_CHARGE, want)
    return want


def _log(log: Path, msg: str) -> None:
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a") as f:
        f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {msg}\n")
