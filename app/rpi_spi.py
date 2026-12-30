"""
rpi_spi.py — Raspberry Pi SPI frame sender for RGB-565 display.

Fixed-size frame protocol
─────────────────────────
  Frame  = FrameStart  (8 B)
          + 16 × [ ChunkHeader (8 B) + pixel data (19 200 B) ]
          + FrameEnd   (8 B)

  Total  = 8 + 16 × (8 + 19200) + 8  =  307 344 bytes per frame

All multi-byte fields are little-endian.
Pixel data is big-endian RGB-565 (high byte first — standard for SPI displays).
"""

import struct
import time
from typing import Iterable, Optional

import numpy as np

# ── Protocol constants ────────────────────────────────────────────────────────

WIDTH            = 480
HEIGHT           = 320
BPP              = 2                            # bytes per pixel (RGB-565)
LINES_PER_CHUNK  = 20                           # HEIGHT must stay divisible by this
CHUNK_SIZE       = WIDTH * LINES_PER_CHUNK * BPP   # 480 × 20 × 2 = 19 200 B
CHUNKS_PER_FRAME = HEIGHT // LINES_PER_CHUNK        # 320 / 20    = 16

# Magic numbers
MAGIC_FRAME_START = 0xA55A
MAGIC_CHUNK       = 0x55AA
MAGIC_CHUNK_RLE   = 0x55AC     # chunk with RLE payload (needs matching firmware)
MAGIC_FRAME_END   = 0xAA55

# Estimated STM32 drawing time (72 MHz, pixel time measured on the board: 0.126 us).
# The LCD bus disturbs SCK, so the firmware draws only while SPI is silent:
# send_frame() leaves this long a gap after each chunk. Too short is safe (the
# firmware pauses drawing) but wastes time; far too short overflows its 32 KB ring.
RLE_RUN_S     = 0.7e-6                          # per 3-byte run
PIXEL_S       = 0.13e-6                         # per pixel written to the LCD
RAW_CHUNK_S   = 5.0e-3                          # per raw chunk

# Command codes
CMD_FRAME_START = 0x0001
CMD_FRAME_END   = 0x0002

# Struct layout: 4 × uint16_t, little-endian = 8 bytes
_HDR_FMT = "<HHHH"


# ── Struct packers ────────────────────────────────────────────────────────────

def pack_frame_start(frame_id: int) -> bytes:
    """8 bytes: magic=0xA55A, frame_id, command=0x0001, reserved=0."""
    return struct.pack(_HDR_FMT, MAGIC_FRAME_START, frame_id & 0xFFFF, CMD_FRAME_START, 0)


def pack_chunk_header(frame_id: int, chunk_id: int) -> bytes:
    """8 bytes: magic=0x55AA, frame_id, chunk_id (0-15), reserved=0."""
    return struct.pack(_HDR_FMT, MAGIC_CHUNK, frame_id & 0xFFFF, chunk_id & 0xFFFF, 0)


def pack_frame_end(frame_id: int) -> bytes:
    """8 bytes: magic=0xAA55, frame_id, command=0x0002, reserved=0."""
    return struct.pack(_HDR_FMT, MAGIC_FRAME_END, frame_id & 0xFFFF, CMD_FRAME_END, 0)


# ── Pixel conversion ─────────────────────────────────────────────────────────

def rgb888_to_rgb565(arr: np.ndarray) -> np.ndarray:
    """Convert (H, W, 3) uint8 RGB array to an (H, W) uint16 RGB-565 array.

    RGB-565 bit layout: RRRRR GGGGGG BBBBB
      R → bits 15-11 (5 bits, shift right 3)
      G → bits 10-5  (6 bits, shift right 2)
      B → bits 4-0   (5 bits, shift right 3)
    """
    r = arr[:, :, 0].astype(np.uint16)
    g = arr[:, :, 1].astype(np.uint16)
    b = arr[:, :, 2].astype(np.uint16)
    return ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)


def rgb888_to_rgb565_bytes(arr: np.ndarray) -> bytes:
    """(H, W, 3) uint8 RGB → big-endian RGB-565 bytes (what the STM32 expects)."""
    return rgb888_to_rgb565(arr).astype(">u2").tobytes()


def rle_encode(px: np.ndarray) -> bytes:
    """uint16 RGB-565 pixels → runs of { count u8 (1-255), colour big-endian }."""
    flat = px.ravel()
    starts = np.concatenate(([0], np.flatnonzero(flat[1:] != flat[:-1]) + 1))
    lens = np.diff(np.append(starts, flat.size))
    parts = (lens + 254) // 255                     # runs > 255 are split
    out = np.empty(parts.sum(), dtype=[("n", "u1"), ("c", ">u2")])   # packed, 3 B
    out["n"] = 255
    out["n"][np.cumsum(parts) - 1] = lens - (parts - 1) * 255
    out["c"] = np.repeat(flat[starts], parts)
    return out.tobytes()


# ── SPI init ─────────────────────────────────────────────────────────────────

def init_spi(bus: int = 0, device: int = 0, speed_hz: int = 32_000_000):
    """Open and configure the SPI bus on Raspberry Pi.

    Args:
        bus:      SPI bus number  (default 0 → /dev/spidev0.x)
        device:   CE line number  (default 0 → /dev/spidev0.0)
        speed_hz: clock speed in Hz (default 32 MHz)

    Returns:
        Configured spidev.SpiDev instance, ready to use.

    Requires:
        pip install spidev     (pre-installed on Raspberry Pi OS)
        /boot/config.txt must have: dtparam=spi=on
    """
    import spidev  # type: ignore  — only available on RPi

    spi = spidev.SpiDev()
    spi.open(bus, device)
    spi.max_speed_hz = speed_hz
    spi.mode         = 0    # CPOL=0 CPHA=0 — most display controllers use this
    spi.bits_per_word = 8
    return spi


# ── READY/BUSY handshake (optional flow control) ──────────────────────────────

def init_ready_pin(pin: int, pull: str = "none") -> None:
    """Configure a BCM GPIO as the STM32 READY/BUSY input.

    Call once before send_frame(..., ready_pin=pin). The STM32 drives this line
    "busy" while it consumes/DMAs a chunk and releases it to "ready" when it can
    accept the next one; the Pi waits for "ready" before each packet.

    Args:
        pin:  BCM GPIO number wired to the STM32's READY/BUSY output.
        pull: "up" | "down" | "none". Use "up"/"down" if the STM32 drives the
              line open-drain; "none" for a normal push-pull output.
    """
    import RPi.GPIO as GPIO  # type: ignore — RPi-only

    pud = {"up": GPIO.PUD_UP, "down": GPIO.PUD_DOWN, "none": GPIO.PUD_OFF}[pull]
    GPIO.setmode(GPIO.BCM)
    GPIO.setwarnings(False)
    GPIO.setup(pin, GPIO.IN, pull_up_down=pud)


def _wait_ready(pin: int, ready_level: int, timeout_s: float) -> None:
    """Busy-poll the READY/BUSY pin until it reads `ready_level`.

    Polling (not edge-wait) keeps latency to the loop overhead — tens of µs —
    and never misses an already-asserted ready state.
    """
    import RPi.GPIO as GPIO  # type: ignore

    deadline = time.monotonic() + timeout_s
    while GPIO.input(pin) != ready_level:
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"STM32 not ready on GPIO{pin} within {timeout_s:.3f}s "
                f"(waiting for level {ready_level})"
            )


# ── Frame sender ─────────────────────────────────────────────────────────────

def send_frame(spi, frame_rgb: np.ndarray, frame_id: int,
               chunk_delay_s: float = 0.0,
               ready_pin: Optional[int] = None,
               ready_level: int = 0,
               ready_timeout_s: float = 1.0,
               chunk_ids: Optional[Iterable[int]] = None,
               rle: bool = False) -> int:
    """Send a 480×320 frame over SPI using the chunk protocol.

    frame_rgb may be (H, W, 3) uint8 RGB-888, or an (H, W) uint16 RGB-565 array
    already converted with rgb888_to_rgb565() (saves converting twice when the
    caller also uses 565 for change detection).

    Transfer layout per frame:
        FRAME_START  frame_id
        CHUNK i      lines i*20 … i*20+19   (ChunkHeader + 19 200 B pixel data)
        ...                                  (one packet per id in chunk_ids)
        FRAME_END    frame_id

    Each packet is its own SPI transaction (CS pulses per packet); the magic
    numbers let the STM32 resync per packet.

    Full vs partial (diff) frame:
        chunk_ids=None  → send all 16 chunks (a full frame).
        chunk_ids=[...] → send only those chunk indices (0-15). The receiver
                          updates just those 20-row bands in its persistent
                          framebuffer and leaves the rest untouched — used by
                          diff streaming to transmit only changed regions.
        Each chunk still carries its true chunk_id, so order/subset is explicit.

    Flow control before each chunk (and FRAME_END), in priority order:
        1. ready_pin set → wait for the STM32 READY/BUSY line (exact, adaptive).
        2. else chunk_delay_s set → sleep a fixed time (blind fallback).
        3. else → no wait (fastest; only safe if the slave always keeps up).

    Args:
        spi:             spidev.SpiDev instance from init_spi()
        frame_rgb:       (HEIGHT, WIDTH, 3) uint8 RGB, or (HEIGHT, WIDTH) uint16 565
        frame_id:        uint16 frame counter (wraps at 65535)
        chunk_delay_s:   fixed pre-packet pause (seconds); used only if ready_pin
                         is None.
        ready_pin:       BCM GPIO of the STM32 READY/BUSY line (configure it first
                         with init_ready_pin). None disables the handshake.
        ready_level:     GPIO level that means "ready" — 0 if the STM32 drives the
                         line HIGH while busy, 1 if it drives it LOW while busy.
        ready_timeout_s: raise TimeoutError if "ready" never arrives.
        chunk_ids:       iterable of chunk indices (0-15) to send; None = all 16.
        rle:             RLE-compress each chunk that gets smaller by it. Needs
                         firmware that knows MAGIC_CHUNK_RLE (PROTOCOL.md §5.4).

    Returns the number of bytes sent.
    """
    px = rgb888_to_rgb565(frame_rgb) if frame_rgb.ndim == 3 else frame_rgb
    if px.shape != (HEIGHT, WIDTH):
        raise ValueError(
            f"Expected frame shape ({HEIGHT}, {WIDTH}, 3) or ({HEIGHT}, {WIDTH}), "
            f"got {frame_rgb.shape}"
        )
    px_be = px.astype(">u2")                                # big-endian on the wire

    if chunk_ids is None:
        ids = list(range(CHUNKS_PER_FRAME))
    else:
        ids = sorted(set(chunk_ids))
        if ids and not (0 <= ids[0] and ids[-1] < CHUNKS_PER_FRAME):
            raise ValueError(f"chunk_ids must be within 0-{CHUNKS_PER_FRAME - 1}")

    busy_until = 0.0                                        # when the STM32 is done drawing

    def _gate() -> None:
        """Wait until the STM32 can accept the next packet."""
        if ready_pin is not None:
            _wait_ready(ready_pin, ready_level, ready_timeout_s)
        elif chunk_delay_s:
            time.sleep(chunk_delay_s)
        if ready_pin is None:
            time.sleep(max(0.0, busy_until - time.monotonic()))

    spi.writebytes2(pack_frame_start(frame_id))
    sent = 2 * 8                                            # FRAME_START + FRAME_END

    for chunk_id in ids:
        _gate()                                             # wait before sending
        y0 = chunk_id * LINES_PER_CHUNK
        y1 = y0 + LINES_PER_CHUNK
        pixel_bytes  = px_be[y0:y1].tobytes()               # 20 rows → 19 200 B
        assert len(pixel_bytes) == CHUNK_SIZE, "pixel data size mismatch"
        packet = pack_chunk_header(frame_id, chunk_id) + pixel_bytes
        draw_s = RAW_CHUNK_S
        if rle:
            runs = rle_encode(px[y0:y1])
            if len(runs) < CHUNK_SIZE:
                packet = struct.pack(_HDR_FMT, MAGIC_CHUNK_RLE, frame_id & 0xFFFF,
                                     chunk_id, len(runs)) + runs
                draw_s = len(runs) // 3 * RLE_RUN_S + CHUNK_SIZE // BPP * PIXEL_S
        spi.writebytes2(packet)
        busy_until = time.monotonic() + draw_s              # drawing starts after the packet
        sent += len(packet)

    _gate()                                                 # before FRAME_END
    spi.writebytes2(pack_frame_end(frame_id))
    return sent
