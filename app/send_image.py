#!/usr/bin/env python3
"""
send_image.py — push an image to the STM32 over SPI so it draws it on the display.

Bus layout:
    SPI0, CE0 (/dev/spidev0.0)  → XPT2046 touch controller   (see touch.py)
    SPI0, CE1 (/dev/spidev0.1)  → STM32                       (this script)
They share MOSI/MISO/SCLK but have independent chip-selects, so they coexist.
Don't transfer to both at the same instant from different threads.

Wire protocol (defined in rpi_spi.py):
    FrameStart(8B) + 16 × [ ChunkHeader(8B) + 19 200 B pixels ] + FrameEnd(8B)
    = 307 344 B total, 480×320, big-endian RGB-565.
Each of those 18 pieces is sent as its own SPI transaction, so CS pulses
between them — the magic numbers in every header let the STM32 resync on each
packet. The firmware implements the same protocol, see PROTOCOL.md.

Usage:
    python3 send_image.py photo.png                 # scale + send an image
    python3 send_image.py --pattern                 # send a colour-bar test frame
    python3 send_image.py photo.png --speed 8000000 # slow the SPI clock down
    python3 send_image.py photo.png --device 1      # CE line (default 1 = STM32)
"""

import argparse

import numpy as np
from PIL import Image

import rpi_spi


def load_image(path: str) -> np.ndarray:
    """Load any image, convert to RGB, and fit it to the panel (480×320)."""
    img = Image.open(path).convert("RGB").resize(
        (rpi_spi.WIDTH, rpi_spi.HEIGHT), Image.LANCZOS
    )
    return np.asarray(img, dtype=np.uint8)          # shape (320, 480, 3)


def test_pattern() -> np.ndarray:
    """Vertical colour bars inside a white border — for first bring-up."""
    w, h = rpi_spi.WIDTH, rpi_spi.HEIGHT
    bars = [(255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0),
            (0, 255, 255), (255, 0, 255), (255, 255, 255), (0, 0, 0)]
    arr = np.zeros((h, w, 3), dtype=np.uint8)
    bw = w // len(bars)
    for i, colour in enumerate(bars):
        arr[:, i * bw:(i + 1) * bw] = colour
    arr[0, :] = arr[-1, :] = arr[:, 0] = arr[:, -1] = (255, 255, 255)
    return arr


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Send an image to the STM32 over SPI for it to draw."
    )
    ap.add_argument("image", nargs="?", help="image file (omit when using --pattern)")
    ap.add_argument("--pattern", action="store_true",
                    help="send a built-in colour-bar test frame instead of a file")
    ap.add_argument("--device", type=int, default=1,
                    help="SPI CE line (default 1 = STM32 on /dev/spidev0.1)")
    ap.add_argument("--speed", type=int, default=10_000_000,
                    help="SPI clock in Hz (default 10 MHz; lower if frames corrupt)")
    ap.add_argument("--chunk-delay", type=float, default=0.0, metavar="MS",
                    help="blind fallback: pause this many ms before each packet "
                         "when no --ready-pin is given (default 0)")
    ap.add_argument("--ready-pin", type=int, default=None, metavar="BCM",
                    help="BCM GPIO wired to the STM32 READY/BUSY line; enables the "
                         "handshake (the Pi waits for 'ready' before each packet)")
    ap.add_argument("--busy-active", choices=["high", "low"], default="high",
                    help="level the STM32 drives while BUSY (default high → ready=low)")
    ap.add_argument("--ready-pull", choices=["up", "down", "none"], default="none",
                    help="input pull on --ready-pin; use up/down for an open-drain "
                         "STM32 output (default none)")
    ap.add_argument("--ready-timeout", type=float, default=1.0, metavar="S",
                    help="fail if the STM32 never signals ready (default 1.0 s)")
    ap.add_argument("--frame-id", type=int, default=1, help="uint16 frame counter")
    args = ap.parse_args()

    if args.pattern:
        frame = test_pattern()
    elif args.image:
        frame = load_image(args.image)
    else:
        ap.error("provide an image path or use --pattern")

    # ready=opposite of the busy level: busy HIGH → ready 0, busy LOW → ready 1
    ready_level = 0 if args.busy_active == "high" else 1
    if args.ready_pin is not None:
        rpi_spi.init_ready_pin(args.ready_pin, pull=args.ready_pull)

    spi = rpi_spi.init_spi(bus=0, device=args.device, speed_hz=args.speed)
    try:
        rpi_spi.send_frame(spi, frame, args.frame_id,
                           chunk_delay_s=args.chunk_delay / 1000.0,
                           ready_pin=args.ready_pin,
                           ready_level=ready_level,
                           ready_timeout_s=args.ready_timeout)
        if args.ready_pin is not None:
            flow_note = f", handshake on GPIO{args.ready_pin} (busy={args.busy_active})"
        elif args.chunk_delay:
            flow_note = f", {args.chunk_delay:g} ms/chunk"
        else:
            flow_note = ""
        print(f"sent {rpi_spi.WIDTH}×{rpi_spi.HEIGHT} frame (id={args.frame_id}) "
              f"to /dev/spidev0.{args.device} @ {args.speed // 1_000_000} MHz"
              f"{flow_note}")
    finally:
        spi.close()
        if args.ready_pin is not None:
            import RPi.GPIO as GPIO  # type: ignore
            GPIO.cleanup(args.ready_pin)


if __name__ == "__main__":
    main()
