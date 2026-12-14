"""The dev block: run config and log ring in the top 64 KiB of SRAM, which
no image links into and the return to ROM USB leaves alone. The layout is
shared with the dev build (firmware/target/arm/sl6806/yp4/dev-yp4.h):

    +0x000  run config, written by the host before a launch, consumed once:
            magic "Y4DC", then "key=value" lines and a NUL
    +0x400  log header: magic "Y4LG", bytes ever written, ring size, boots;
            the ring follows to the end of SRAM
"""

from __future__ import annotations

import struct
from collections.abc import Mapping
from dataclasses import dataclass

from ...errors import ArbError

DEV_BLOCK = 0x008F0000
DEV_BLOCK_SIZE = 0x10000
CFG = DEV_BLOCK
CFG_MAGIC = 0x43443459          # "Y4DC"
CFG_BYTES = 0x400
LOG = DEV_BLOCK + CFG_BYTES
LOG_MAGIC = 0x474C3459          # "Y4LG"
LOG_HEADER = 16
RING_BYTES = DEV_BLOCK_SIZE - CFG_BYTES - LOG_HEADER
EMPTY_LOG_HEADER = bytes(LOG_HEADER)    # written before a launch: the image starts a fresh log
DEFAULT_RETURN_S = 60           # the image's return time when it finds no config
RETURN_LINE = "returning to ROM USB at tick"


class DevBlockError(ArbError):
    pass


def run_config(lines: Mapping[str, str]) -> bytes:
    """The config area for LINES (Target.run_config)"""
    text = "".join(f"{k}={v}\n" for k, v in lines.items()).encode()
    if len(text) >= CFG_BYTES - 4:
        raise DevBlockError(f"run config over {CFG_BYTES - 5} bytes (a long key script?)")
    return struct.pack("<I", CFG_MAGIC) + text.ljust(CFG_BYTES - 4, b"\0")


@dataclass(frozen=True)
class LogHeader:
    total: int                  # bytes ever written
    boots: int                  # images started since the host cleared the log


def log_header(raw: bytes) -> LogHeader:
    """The ring's header; a missing or bad one is an error"""
    magic, total, size, boots = struct.unpack_from("<IIII", raw)
    if magic != LOG_MAGIC or size != RING_BYTES:
        raise DevBlockError(f"no dev log at {LOG:#010x} (no dev image ran since the host "
                            "cleared it, or the player was reset since)")
    return LogHeader(total, boots)


def log_text(total: int, ring: bytes) -> str:
    """The ring unwrapped, oldest first, and a last line saying how much was
    logged and whether older lines are lost"""
    size = len(ring)
    if total <= size:
        text = ring[:total]
    else:
        start = total % size
        text = ring[start:] + ring[:start]
    s = text.decode("latin-1")
    if s and not s.endswith("\n"):
        s += "\n"
    return s + f"-- {total} bytes logged{' (ring wrapped)' if total > size else ''}\n"
