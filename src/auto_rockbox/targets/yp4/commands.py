"""The YP4's own commands in ROM USB: state, PMU, charger, flash and the
resets into stock firmware and back into USB download."""

from __future__ import annotations

import sys
import time
from argparse import Namespace
from pathlib import Path

from ...elf import Elf
from ...fb import decode, scaled
from ...registry import Context, arg, command
from . import Yp4
from .native import firm_slot
from .power import set_charging
from .rom import (
    IMAGE_SIZE,
    LOAD_RANGE,
    REASON_FIRMWARE,
    REASON_USB,
    SECTOR,
    WRITABLE,
    DeviceError,
    Op,
    Rom,
    Status,
    _status,
    crc16,
    rom_devices,
    wait_rom,
)
from .stockimage import other_bootloader, problems

YP4 = {"yp4"}


def _yp4(ctx: Context) -> Yp4:
    t = ctx.t
    if not isinstance(t, Yp4):
        raise TypeError(f"{t.name}: not a YP4")
    return t


def _backup(t: Yp4, path: Path | None) -> bytes | None:
    """The stock image at PATH, or the configured one; None, with the
    reason printed, unless it can bring the stock firmware back"""
    path = path or t.conf.opt_path("stock_image")
    if path is None:
        print("no stock backup: read the flash with `read-flash` while the stock firmware "
              "is on it and set [targets.yp4] stock_image", file=sys.stderr)
        return None
    if not path.is_file():
        print(f"stock backup {path}: no such file", file=sys.stderr)
        return None
    image = path.read_bytes()
    bad = problems(image)
    for what in bad:
        print(f"stock backup {path}: {what}", file=sys.stderr)
    return None if bad else image


def _same_player(rom: Rom, image: bytes) -> bool:
    """The player has the backup's bootloader and partition table, which
    nothing here writes; prints why not"""
    diff = other_bootloader(rom, image)
    if diff:
        print("the player's bootloader or partition table is not the backup's (flash "
              f"{', '.join(hex(a) for a in diff)}): nothing written", file=sys.stderr)
    return not diff


def num(s: str) -> int:
    return int(s, 0)


@command("wait", help="wait for the player in ROM USB (SL6806 serial)", target=YP4,
         args=[arg("seconds", type=float, nargs="?", default=60.0)])
def wait(ctx: Context, args: Namespace) -> int:
    ident = wait_rom(time.monotonic() + args.seconds)
    if ident is None:
        print("timeout: no SL6806 ROM USB", file=sys.stderr)
        return 1
    print(f"rom {ident.name} (bus {ident.bus} device {ident.dev})")
    return 0


@command("state", help="the payload's view (MSP, IPSR, VTOR, CPUID), the CPU clock and the "
                         "boot-reason PMU bits",
         target=YP4)
def state(ctx: Context, args: Namespace) -> int:
    with _yp4(ctx).session() as rom:
        info = rom.info()
        p13, p14 = rom.pmu_read(0x13), rom.pmu_read(0x14)
        hz = rom.cpu_hz()
    print(" ".join(f"{n}={v:#x}" for n, v in info.items()))
    print(f"cpu clock ~{hz / 1e6:.1f} MHz (SysTick over 10 ms of the 1 MHz counter)")
    print(f"pmu13={p13:#x} pmu14={p14:#x} boot reason={((p13 & 3) << 1) | (p14 & 1)}")
    return 0


@command("pmu", help="read a PMU register, or write it with VALUE (read back)", target=YP4,
         args=[arg("index", type=num), arg("value", type=num, nargs="?")])
def pmu(ctx: Context, args: Namespace) -> int:
    with _yp4(ctx).session() as rom:
        if args.value is not None:
            rom.pmu_write(args.index, args.value)
        v = rom.pmu_read(args.index)
    print(f"pmu[{args.index:#04x}] = {v:#04x}")
    return 0


@command("charger", help="switch the charger on or off (PMU 0x17 bit 2)", target=YP4,
         args=[arg("state", choices=["on", "off"])])
def charger(ctx: Context, args: Namespace) -> int:
    with _yp4(ctx).session() as rom:
        p17 = set_charging(rom, args.state == "on")
    print(f"charger {args.state} (pmu17={p17:#x})")
    return 0


@command("read-flash", help="read flash to a file (default: all 4 MiB)", target=YP4,
         args=[arg("out", type=Path), arg("--addr", type=num, default=0),
               arg("--size", type=num, default=IMAGE_SIZE)])
def read_flash(ctx: Context, args: Namespace) -> int:
    with _yp4(ctx).session() as rom:
        data = rom.read_flash(args.addr, args.size)
    args.out.write_bytes(data)
    print(f"{args.out}: {len(data)} bytes from {args.addr:#x}")
    if len(data) == IMAGE_SIZE:
        bad = problems(data)
        print("not a stock backup: " + "; ".join(bad) if bad
              else "a complete stock backup (its check words match)")
    return 0


@command("verify", help="compare the flash with a full 4 MiB image, sector by sector "
                        "(the ROM's CRC16, no transfer of the data)", target=YP4,
         args=[arg("image", type=Path)])
def verify(ctx: Context, args: Namespace) -> int:
    image = args.image.read_bytes()
    if len(image) != IMAGE_SIZE:
        print(f"{args.image}: {len(image)} bytes, not {IMAGE_SIZE}", file=sys.stderr)
        return 1
    with _yp4(ctx).session() as rom:
        addrs = list(range(0, IMAGE_SIZE, SECTOR))
        diff = [a for a, got in zip(addrs, rom.flash_crcs(addrs), strict=True)
                if got != crc16(image[a:a + SECTOR])]
    writable = [a for a in diff if WRITABLE[0] <= a < WRITABLE[1]]
    for a in diff:
        print(f"differs: {a:#08x}{'' if a in writable else ' (protected)'}")
    print(f"{len(diff)} of {IMAGE_SIZE // SECTOR} sectors differ, {len(writable)} writable "
          "(the exit status counts those: the tool scratch and PSMP always may differ)")
    return 1 if writable else 0


@command("stock", help="write a stock backup back (all but the bootloader and this "
                       "player's settings, which stay as they are) and boot it",
         target=YP4, args=[arg("image", type=Path, nargs="?",
                               help="a full 4 MiB read (default: [targets.yp4] stock_image)")])
def stock(ctx: Context, args: Namespace) -> int:
    t = _yp4(ctx)
    image = _backup(t, args.image)
    if image is None:
        return 1
    with t.session() as rom:
        if not _same_player(rom, image):
            return 1
        rom.flash(image)
        rom.reset(REASON_FIRMWARE)
    print("stock firmware booting")
    return 0


@command("install", help="write an image to the FIRM slot so the stock bootloader starts "
                         "it at power-on (changed sectors only), then optionally boot it; "
                         "needs the stock backup ([targets.yp4] stock_image)",
         target=YP4, args=[arg("elf", type=Path),
                           arg("--boot", action="store_true", help="reset into it after")])
def install(ctx: Context, args: Namespace) -> int:
    t = _yp4(ctx)
    parts = firm_slot(Elf(args.elf))
    image = _backup(t, None)
    if image is None:
        return 1
    with t.session() as rom:
        if not _same_player(rom, image):
            return 1
        for p in parts:
            rom.program(p.offset, p.data)
        if args.boot:
            rom.reset(REASON_FIRMWARE)
    print(f"installed {args.elf.name}" + (": booting" if args.boot else ""))
    return 0


@command("boot", help="reset into the flashed firmware (boot reason 0, PMU reset)", target=YP4)
def boot(ctx: Context, args: Namespace) -> int:
    with _yp4(ctx).session() as rom:
        rom.reset(REASON_FIRMWARE)
    print("reset sent")
    return 0


@command("rom", help="reset into the stock bootloader's USB mode (boot reason 7, PMU "
                     "reset). It answers INQUIRY only: vendor commands wedge it (hardware.md)",
         target=YP4)
def rom_cmd(ctx: Context, args: Namespace) -> int:
    with _yp4(ctx).session() as rom:
        old = rom.reset(REASON_USB)
        print("reset sent")
    ident = wait_rom(time.monotonic() + 30, old)
    print(f"rom {ident.name} (serial {ident.serial})" if ident
          else f"did not return; 301a:2800 now: {rom_devices()}")
    return 0 if ident else 1


@command("peek", help="read 32-bit words through the payload", target=YP4,
         args=[arg("addr", type=num), arg("count", type=num, nargs="?", default=1)])
def peek(ctx: Context, args: Namespace) -> int:
    with _yp4(ctx).session() as rom:
        for i in range(args.count):
            a = args.addr + 4 * i
            print(f"{a:#010x}: {rom.read32(a):#010x}")
    return 0


ADC_CHANNELS = (0, 2, 3, 9)            # the key ladder channels (docs/yp4/hardware.md)
DETECT_PADS = {5: "jack", 6: "sd", 7: "pad1.7"}     # bank 1 GPIO inputs, active low
ADC_STEP = 0x100                        # a change this large prints a line
PMU_KEY_EVENTS = 0x31                   # PMU events; bits 4-6 the power key (read, write back)
PMU_POWER_KEY = 0x70


@command("adc", help="the key ADC channels, detect pads and PMU key events, a line at each change, "
         "for SECONDS (press keys meanwhile)", target=YP4,
         args=[arg("seconds", type=float, nargs="?", default=0,
                   help="0: one reading")])
def adc(ctx: Context, args: Namespace) -> int:
    end = time.monotonic() + args.seconds
    last: list[int] | None = None
    t0 = time.monotonic()
    with _yp4(ctx).session() as rom:
        while True:
            try:
                samples, inputs = rom.adc_keys()
            except DeviceError as e:
                # A key that resets the player: say when, and go on once it is back
                print(f"{time.monotonic() - t0:6.2f}s ROM USB lost ({e})", flush=True)
                gone = next(iter(rom_devices()), None)  # a wedged device stays enumerated
                back = wait_rom(min(end, time.monotonic() + 30), gone)
                print(f"{time.monotonic() - t0:6.2f}s "
                      + (f"back (device {back.dev})" if back else "not back"), flush=True)
                if not back:
                    return 1
                last = None
                continue
            pmu31 = rom.pmu_read(PMU_KEY_EVENTS)
            if pmu31 & PMU_POWER_KEY:
                rom.pmu_ack(PMU_KEY_EVENTS, pmu31 & PMU_POWER_KEY)
            now = [*samples, inputs, pmu31]
            if last is None or now[-2:] != last[-2:] or any(
                    abs(a - b) >= ADC_STEP for a, b in zip(now, last, strict=True)):
                chans = " ".join(f"ch{c}={v:#06x}" for c, v in zip(ADC_CHANNELS, samples,
                                                                   strict=True))
                low = [n for pin, n in DETECT_PADS.items() if not inputs >> pin & 1]
                print(f"{time.monotonic() - t0:6.2f}s {chans}  low: {' '.join(low) or '-'}"
                      f"  pmu31={pmu31:#04x}", flush=True)
                last = now
            if time.monotonic() >= end:
                return 0


SD_PROBE_REPORT = ("gate_on", "ctrl", "cmd0_events", "cmd8_events", "cmd8_resp",
                   "status", "acmd41_events", "acmd41_resp")


@command("sd-probe", help="bring SD host A or B up and send CMD0, CMD8 and ACMD41; "
         "a card on it answers CMD8 with 0x1aa", target=YP4,
         args=[arg("host", choices=("a", "b"))])
def sd_probe(ctx: Context, args: Namespace) -> int:
    with _yp4(ctx).session() as rom:
        r = rom.call(Op.SD_PROBE, "ab".index(args.host), usb_timeout_ms=5000)
    print(f"host {args.host}: {_status(r.status)}")
    for name, v in zip(SD_PROBE_REPORT, r.words[3:3 + len(SD_PROBE_REPORT)], strict=True):
        print(f"  {name:14} {v:#010x}")
    return 0 if r.status == Status.OK else 1


LCD_REPORT = ("fail_step", "lcd_status", "lcd_ctrl", "lcd_if", "clk_64", "clk_74",
              "clk_sel_3f", "timer_moved", "transfers")


@command("lcd", help="display test from ROM USB (payload/lcd.c): init, fill, bars, backlight",
         target=YP4,
         args=[arg("action", choices=["init", "fill", "bars", "backlight"]),
               arg("value", type=num, nargs="?", default=0,
                   help="fill/bars: RGB565 colour (bars: the corner square); "
                        "backlight: 0 = low, 1 = high, 2 = PWM mux")])
def lcd(ctx: Context, args: Namespace) -> int:
    op = {"init": Op.LCD_INIT, "fill": Op.LCD_FILL, "bars": Op.LCD_FILL,
          "backlight": Op.LCD_BACKLIGHT}[args.action]
    with _yp4(ctx).session() as rom:
        r = rom.lcd(op, args.value, 1 if args.action == "bars" else 0)
    if op == Op.LCD_BACKLIGHT:
        print(f"pad 1.3 mux word {r.words[3]:#010x}, bank 1 input {r.words[4]:#010x}")
    else:
        vals = r.words[3:3 + len(LCD_REPORT)]
        print(" ".join(f"{n}={v:#x}" for n, v in zip(LCD_REPORT, vals, strict=True)))
    print(f"status: {r.status.name.lower() if isinstance(r.status, Status) else r.status}")
    return 0 if r.status == Status.OK else 1


@command("load", help="load an ELF's segments into SRAM through the ROM and start it "
                      "(no flash written; the ROM's USB stops until M + plug-in)",
         target=YP4,
         args=[arg("elf", type=Path),
               arg("--sp", type=num, default=LOAD_RANGE[1],
                   help="initial SP (the image's start-up code sets its own)"),
               arg("--wait", type=float, default=0, metavar="SECONDS",
                   help="then wait this long for the image to return to ROM USB")])
def load(ctx: Context, args: Namespace) -> int:
    elf = Elf(args.elf)
    t0 = time.monotonic()
    with _yp4(ctx).session() as rom:
        old = Yp4.start(rom, elf, args.sp)
    print(f"loaded {sum(len(s.data) for s in elf.segments)} bytes and started in "
          f"{time.monotonic() - t0:.1f} s; entry {elf.entry:#x}")
    if not args.wait:
        return 0
    back = wait_rom(time.monotonic() + args.wait, old)
    print(f"back in ROM USB ({back.name}, device {back.dev})" if back
          else f"no return to ROM USB within {args.wait:.0f} s")
    return 0 if back else 1


@command("fb", help="read the framebuffer an image left in SRAM (after its run, in ROM USB) "
                    "into a PNG",
         target=YP4,
         args=[arg("elf", type=Path, help="the image that ran (for lcd_static_framebuffer)"),
               arg("out", type=Path, nargs="?", default=Path("fb.png")),
               arg("--scale", type=int, default=2)])
def fb(ctx: Context, args: Namespace) -> int:
    t = _yp4(ctx)
    addr, size = Elf(args.elf).symbols["lcd_static_framebuffer"]
    need = 2 * t.lcd.width * t.lcd.height
    if size < need:
        raise DeviceError(f"lcd_static_framebuffer: {size} bytes, {need} needed")
    with t.session() as rom:
        raw = rom.read_mem(addr, need)
    im = decode(raw, t.lcd)
    (scaled(im, args.scale) if args.scale > 1 else im).save(args.out)
    print(f"{args.out}: {t.lcd.width}x{t.lcd.height} from {addr:#x}")
    return 0


@command("ram", help="SRAM to a file, flash `init` first: also after a crashlog=1 run's reset",
         target=YP4, args=[arg("addr", type=num), arg("n", type=num), arg("out", type=Path)])
def ram(ctx: Context, args: Namespace) -> int:
    with _yp4(ctx).session() as rom:
        args.out.write_bytes(rom.read_mem_init(args.addr, args.n))
    print(f"{args.out}: {args.n:#x} bytes from {args.addr:#x}")
    return 0


@command("mem", help="hex dump of memory, read by the boot ROM (in ROM USB)", target=YP4,
         args=[arg("addr", type=num), arg("n", type=num, nargs="?", default=64)])
def mem(ctx: Context, args: Namespace) -> int:
    with _yp4(ctx).session() as rom:
        data = rom.read_mem(args.addr, args.n)
    for off in range(0, len(data), 16):
        row = data[off:off + 16]
        text = "".join(chr(b) if 32 <= b < 127 else "." for b in row)
        print(f"{args.addr + off:08x}  {row.hex(' ')}  {text}")
    return 0
