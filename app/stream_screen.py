#!/usr/bin/env python3
"""
stream_screen.py — capture the screen and send it to the STM32 over SPI.

Grabs the screen, scales each frame to 480×320 and sends it with
rpi_spi.send_frame() to the STM32 on /dev/spidev0.1. The sender leaves the STM32
enough time to draw each chunk; --chunk-delay adds a further fixed pause.

Capture backends:
    grim         Wayland. Needs `grim`.
    mss          X11 desktop. Needs DISPLAY set and the `mss` package.
    framebuffer  raw /dev/fb0 (often blank under Wayland/KMS).

Usage:
    # one frame, then exit (a "screenshot to the STM32")
    python3 stream_screen.py --once

    # live mirror of a Wayland desktop at ~15 fps
    python3 stream_screen.py --method grim --fps 15

    # capture a specific Wayland output
    python3 stream_screen.py --method grim --output HDMI-A-1 --diff --rle

    # X11 desktop via mss
    DISPLAY=:0 python3 stream_screen.py --method mss --monitor 1
"""

import argparse
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
from PIL import Image

import rpi_spi

W, H = rpi_spi.WIDTH, rpi_spi.HEIGHT      # 480 × 320
LINES = rpi_spi.LINES_PER_CHUNK           # 20 rows per protocol chunk
NCHUNKS = rpi_spi.CHUNKS_PER_FRAME        # 16 chunks per frame


# ── Capture backends ──────────────────────────────────────────────────────────

def _grab_framebuffer(fb_path: str = "/dev/fb0") -> np.ndarray:
    """Read /dev/fb0 and return an (H, W, 3) RGB array.

    Auto-detects geometry and pixel depth from sysfs and decodes the three
    common framebuffer formats: 16-bpp RGB565, 24-bpp BGR, 32-bpp BGRA.
    """
    sysfs = "/sys/class/graphics/fb0"
    try:
        fb_w, fb_h = map(int, open(f"{sysfs}/virtual_size").read().strip().split(","))
        bpp = int(open(f"{sysfs}/bits_per_pixel").read().strip())
    except Exception:
        fb_w, fb_h, bpp = 480, 320, 16

    bytes_pp = bpp // 8
    with open(fb_path, "rb") as fb:
        raw = fb.read(fb_w * fb_h * bytes_pp)

    if bpp == 16:                                   # RGB565, little-endian uint16
        v = np.frombuffer(raw, dtype="<u2").reshape(fb_h, fb_w)
        r = (((v >> 11) & 0x1F) << 3).astype(np.uint8)
        g = (((v >> 5) & 0x3F) << 2).astype(np.uint8)
        b = ((v & 0x1F) << 3).astype(np.uint8)
        return np.dstack((r, g, b))
    if bpp == 24:                                   # BGR
        arr = np.frombuffer(raw, dtype=np.uint8).reshape(fb_h, fb_w, 3)
        return arr[:, :, ::-1]
    # default: 32-bpp BGRA
    arr = np.frombuffer(raw, dtype=np.uint8).reshape(fb_h, fb_w, 4)
    return arr[:, :, [2, 1, 0]]


def _resize(arr: np.ndarray) -> np.ndarray:
    """Fit any (h, w, 3) RGB array to the panel (480×320)."""
    return np.asarray(Image.fromarray(arr).resize((W, H), Image.BILINEAR),
                      dtype=np.uint8)


def make_flipper(flip: str):
    """Return a function that flips a frame to match the panel orientation."""
    if flip == "h":
        return lambda a: a[:, ::-1, :]          # mirror left-right
    if flip == "v":
        return lambda a: a[::-1, :, :]          # mirror top-bottom
    if flip == "hv":
        return lambda a: a[::-1, ::-1, :]       # 180° rotation
    return lambda a: a                          # none


def changed_chunks(curr: np.ndarray, prev: np.ndarray) -> list:
    """Indices of the 20-row chunks whose RGB-565 pixels differ at all.

    Exact compare on what the panel actually shows (565), so every visible
    change is sent and the panel can never drift from the screen.
    """
    rows_changed = (curr != prev).reshape(NCHUNKS, LINES * W).any(axis=1)
    return np.flatnonzero(rows_changed).tolist()


def _grab_grim(cmd: list) -> np.ndarray:
    """Capture one Wayland frame via `grim` (PPM on stdout) → (H, W, 3) RGB."""
    import io
    import subprocess

    proc = subprocess.run(cmd, capture_output=True)
    if proc.returncode != 0:
        raise RuntimeError(
            "grim failed: " + (proc.stderr.decode(errors="replace").strip()
                               or f"exit {proc.returncode}")
            + "\n(run inside the Wayland session, or set WAYLAND_DISPLAY and "
              "XDG_RUNTIME_DIR; install with: sudo apt install grim)"
        )
    img = Image.open(io.BytesIO(proc.stdout)).convert("RGB")
    if img.size == (W, H):
        return np.asarray(img)
    return np.asarray(img.resize((W, H), Image.BILINEAR), dtype=np.uint8)


def make_grabber(method: str, monitor: int, output: str = None):
    """Return a zero-arg callable that yields one (H, W, 3) RGB frame."""
    if method == "framebuffer":
        return lambda: _resize(_grab_framebuffer())

    if method == "grim":
        # PPM is uncompressed → fast to decode vs PNG. -o picks a named output.
        cmd = ["grim", "-t", "ppm"]
        if output:
            cmd += ["-o", output]
        cmd.append("-")
        return lambda: _grab_grim(cmd)

    # mss (X11 / Windows / macOS)
    import mss
    sct = mss.mss()
    mon = sct.monitors[monitor]            # 0 = all, 1 = first physical monitor
    return lambda: _resize(np.array(sct.grab(mon), dtype=np.uint8)[:, :, [2, 1, 0]])


# ── Main ──────────────────────────────────────────────────────────────────────

def main() -> None:
    ap = argparse.ArgumentParser(description="Stream the screen to the STM32 over SPI.")
    ap.add_argument("--method", choices=["mss", "framebuffer", "grim"],
                    default="framebuffer",
                    help="capture backend: grim (Wayland), mss (X11), or framebuffer")
    ap.add_argument("--monitor", type=int, default=1,
                    help="mss monitor index (1 = first screen; only for --method mss)")
    ap.add_argument("--output", default=None, metavar="NAME",
                    help="grim output to capture, e.g. HDMI-A-1 (default: all; "
                         "list with `wlr-randr` or `grim -h`)")
    ap.add_argument("--once", action="store_true",
                    help="send a single frame and exit, instead of streaming")
    ap.add_argument("--fps", type=float, default=15.0,
                    help="target frames per second when streaming (default 15)")
    ap.add_argument("--device", type=int, default=1,
                    help="SPI CE line (default 1 = STM32 on /dev/spidev0.1)")
    ap.add_argument("--speed", type=int, default=10_000_000,
                    help="SPI clock in Hz (default 10 MHz)")
    ap.add_argument("--chunk-delay", type=float, default=0.0, metavar="MS",
                    help="pause this many ms before each packet (flow control)")
    ap.add_argument("--diff", action="store_true",
                    help="send only the 20-row chunks that changed since the last "
                         "frame (big bandwidth/fps win for mostly-static screens)")
    ap.add_argument("--refresh", type=float, default=0.0, metavar="S",
                    help="in --diff mode, also resend one chunk at a time so the whole "
                         "screen is renewed every S seconds, even when static; heals "
                         "corruption on a noisy SPI cable (0 = off)")
    ap.add_argument("--rle", action="store_true",
                    help="RLE-compress chunks (UI screens shrink ~10x); the STM32 "
                         "firmware must support it, see PROTOCOL.md §5.4")
    ap.add_argument("--flip", choices=["none", "h", "v", "hv"], default="none",
                    help="flip the frame to match panel orientation: h=mirror "
                         "left-right, v=top-bottom, hv=180° (default none)")
    ap.add_argument("--keyframe", type=int, default=0, metavar="N",
                    help="in --diff mode, force a full frame every N sent frames "
                         "to heal corrupted/stale chunks (0 = never)")
    ap.add_argument("--selftest", action="store_true",
                    help="run the offline self-check (no SPI/screen needed) and exit")
    args = ap.parse_args()

    if args.selftest:
        selftest()
        return

    _grab = make_grabber(args.method, args.monitor, args.output)
    flip = make_flipper(args.flip)
    # Convert to the panel's RGB-565 once; used for both diffing and sending.
    grab = lambda: rpi_spi.rgb888_to_rgb565(flip(_grab()))

    def timed_grab(start: float):
        """Wait for the frame's time slot, then capture: (start, seconds, pixels)."""
        time.sleep(max(0.0, start - time.monotonic()))
        start = time.monotonic()
        px = grab()
        return start, time.monotonic() - start, px

    spi = rpi_spi.init_spi(bus=0, device=args.device, speed_hz=args.speed)
    chunk_delay_s = args.chunk_delay / 1000.0

    print(f"capture={args.method}  →  /dev/spidev0.{args.device} @ "
          f"{args.speed // 1_000_000} MHz  ·  {args.chunk_delay:g} ms/chunk")

    frame_id = 0
    period = 1.0 / args.fps if args.fps > 0 else 0.0
    prev = None                      # last frame sent, for --diff comparison
    try:
        if args.once:
            rpi_spi.send_frame(spi, grab(), 1, chunk_delay_s=chunk_delay_s, rle=args.rle)
            print("sent 1 frame")
            return

        mode = "diff" if args.diff else "full"
        print(f"streaming at ~{args.fps:g} fps ({mode}) — Ctrl+C to stop")
        next_report = time.monotonic() + 1.0
        frames_since = chunks_since = bytes_since = grabs = 0
        cap_s = send_s = 0.0             # time spent capturing / sending
        since_key = 0                    # diff frames sent since last full frame
        heal, next_heal = 0, 0.0         # --refresh: next chunk to renew, and when
        # Capture the next frame while this one is being sent.
        pool = ThreadPoolExecutor(1)
        pending = pool.submit(timed_grab, 0.0)
        while True:
            prev_id = frame_id
            t0, took, curr = pending.result()
            pending = pool.submit(timed_grab, t0 + period)
            t1 = time.monotonic()
            cap_s += took
            grabs += 1

            # Send a full frame for: full mode, the first frame, or a keyframe.
            full = (not args.diff) or prev is None
            if args.diff and not full and args.keyframe and since_key >= args.keyframe:
                full = True

            if full:
                frame_id = (frame_id + 1) & 0xFFFF
                bytes_since += rpi_spi.send_frame(
                    spi, curr, frame_id, chunk_delay_s=chunk_delay_s, rle=args.rle)
                chunks_since += NCHUNKS
                frames_since += 1
                since_key = 0
                prev = curr
            else:
                ids = changed_chunks(curr, prev)
                if args.refresh and t1 >= next_heal:
                    ids = sorted({*ids, heal})
                    heal = (heal + 1) % NCHUNKS
                    next_heal = t1 + args.refresh / NCHUNKS
                if ids:
                    frame_id = (frame_id + 1) & 0xFFFF
                    bytes_since += rpi_spi.send_frame(
                        spi, curr, frame_id, chunk_delay_s=chunk_delay_s,
                        chunk_ids=ids, rle=args.rle)
                    chunks_since += len(ids)
                    frames_since += 1
                    since_key += 1
                prev = curr              # exact diff: every changed chunk was sent

            now = time.monotonic()
            if prev_id != frame_id:          # a frame went out: diff + compress + send
                send_s += now - t1
            if now >= next_report:
                n = frames_since or 1
                if sys.stdout.isatty():          # not into the service journal
                    print(f"\r{frames_since} fps · {chunks_since / n:.1f} chunks/frame · "
                          f"{bytes_since / n / 1024:.0f} KB/frame · capture "
                          f"{cap_s / grabs * 1000:.0f} ms · send {send_s / n * 1000:.0f} ms   ",
                          end="", flush=True)
                frames_since = chunks_since = bytes_since = grabs = 0
                cap_s = send_s = 0.0
                next_report = now + 1.0
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        spi.close()


def selftest() -> None:
    """Offline check of 565 conversion, exact diffing and the wire format."""
    class FakeSpi:
        def __init__(self):
            self.packets = []

        def writebytes2(self, data):
            self.packets.append(bytes(data))

    rng = np.random.default_rng(0)
    rgb = rng.integers(0, 256, (H, W, 3), dtype=np.uint8)
    px = rpi_spi.rgb888_to_rgb565(rgb)

    # 565 known values (PROTOCOL.md §3)
    assert rpi_spi.rgb888_to_rgb565(np.array([[[255, 0, 0]]], np.uint8))[0, 0] == 0xF800
    assert rpi_spi.rgb888_to_rgb565(np.array([[[0, 0, 255]]], np.uint8))[0, 0] == 0x001F

    # exact diff: one pixel in chunk 7 -> [7]; a change invisible in 565 -> []
    nxt = px.copy()
    nxt[7 * LINES + 3, 100] ^= 0x0001
    assert changed_chunks(nxt, px) == [7]
    rgb2 = rgb.copy()
    rgb2[0, 0, 0] = (rgb2[0, 0, 0] & 0xF8) | ((rgb2[0, 0, 0] + 1) & 0x07)  # low red bits only
    assert changed_chunks(rpi_spi.rgb888_to_rgb565(rgb2), px) == []
    assert changed_chunks(px, px) == []

    # wire format: full frame = 307,344 B; 565 input == RGB888 input
    a, b = FakeSpi(), FakeSpi()
    rpi_spi.send_frame(a, rgb, 1)
    rpi_spi.send_frame(b, px, 1)
    assert a.packets == b.packets
    assert sum(map(len, a.packets)) == 8 + NCHUNKS * (8 + rpi_spi.CHUNK_SIZE) + 8 == 307_344
    v = int(px[0, 0])
    assert a.packets[1][8:10] == bytes([v >> 8, v & 0xFF])            # big-endian pixels

    # partial frame: START + chunks 3, 9 (true ids, ascending) + END
    p = FakeSpi()
    rpi_spi.send_frame(p, px, 5, chunk_ids=[9, 3])
    assert len(p.packets) == 4
    assert [int.from_bytes(q[4:6], "little") for q in p.packets[1:3]] == [3, 9]
    assert p.packets[2][8:] == px[9 * LINES:10 * LINES].astype(">u2").tobytes()

    # RLE: flat chunks compress and decode back exactly, noisy ones stay raw
    ui = px.copy()
    ui[:5 * LINES] = 0x1234
    ui[3, 7:300] = 0xF800
    r = FakeSpi()
    n = rpi_spi.send_frame(r, ui, 9, rle=True)
    assert n == sum(map(len, r.packets))
    for i, q in enumerate(r.packets[1:-1]):
        magic, fid, cid, length = (int.from_bytes(q[k:k + 2], "little") for k in (0, 2, 4, 6))
        want = ui[i * LINES:(i + 1) * LINES].astype(">u2").tobytes()
        assert (fid, cid) == (9, i)
        if i < 5:
            runs = q[8:]
            assert magic == 0x55AC and length == len(runs) < rpi_spi.CHUNK_SIZE
            got = b"".join(runs[k + 1:k + 3] * runs[k] for k in range(0, length, 3))
        else:
            assert magic == 0x55AA
            got = q[8:]
        assert got == want
    print("selftest OK")


if __name__ == "__main__":
    main()
