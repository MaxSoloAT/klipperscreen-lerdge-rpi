#!/usr/bin/env python3
"""
touch_mouse.py — expose the XPT2046 panel as a real Linux *touchscreen*.

Creates an absolute multitouch device (MT protocol B, single slot) with the
INPUT_PROP_DIRECT property, so libinput/Wayland classify it as a touchscreen
rather than a mouse/touchpad. That gives KlipperScreen native touch behaviour:

    touch down  → immediate tap/press at that point   (no dwell, no lag)
    drag        → drag / kinetic scroll
    lift        → release

Run (needs /dev/uinput + /dev/spidev access):
    python3 touch_mouse.py [--flip h|v|hv|none]

--flip mirrors the coordinates so that taps line up with the image.
start.sh works it out from MIRROR and TOUCH_MIRROR in lcd.conf.
"""

import argparse
import time

from evdev import AbsInfo, UInput
from evdev import ecodes as e

from touch import SCREEN_H, SCREEN_W, XPT2046Touch

POLL_HZ = 120          # panel sampling rate; SPI reads are cheap


def build_touchscreen() -> UInput:
    """Create a single-finger absolute touchscreen (MT protocol B)."""
    caps = {
        e.EV_KEY: [e.BTN_TOUCH],
        e.EV_ABS: [
            (e.ABS_X, AbsInfo(0, 0, SCREEN_W - 1, 0, 0, 0)),
            (e.ABS_Y, AbsInfo(0, 0, SCREEN_H - 1, 0, 0, 0)),
            (e.ABS_MT_SLOT, AbsInfo(0, 0, 9, 0, 0, 0)),
            (e.ABS_MT_TRACKING_ID, AbsInfo(0, 0, 65535, 0, 0, 0)),
            (e.ABS_MT_POSITION_X, AbsInfo(0, 0, SCREEN_W - 1, 0, 0, 0)),
            (e.ABS_MT_POSITION_Y, AbsInfo(0, 0, SCREEN_H - 1, 0, 0, 0)),
        ],
    }
    try:
        # INPUT_PROP_DIRECT is what makes it a touchSCREEN (vs touchpad).
        return UInput(caps, name="xpt2046-touchscreen",
                      input_props=[e.INPUT_PROP_DIRECT])
    except TypeError:
        print("warning: evdev too old for input_props; device may be seen as a "
              "touchpad. Upgrade with: pip install -U evdev")
        return UInput(caps, name="xpt2046-touchscreen")


def main() -> None:
    ap = argparse.ArgumentParser(description="XPT2046 → Linux touchscreen.")
    ap.add_argument("--flip", choices=["none", "h", "v", "hv"], default="none",
                    help="mirror the touch coordinates "
                         "(h=left-right, v=top-bottom, hv=both)")
    args = ap.parse_args()
    flip_x = args.flip in ("h", "hv")
    flip_y = args.flip in ("v", "hv")

    touch = XPT2046Touch()
    ui = build_touchscreen()
    print(f"touchscreen 'xpt2046-touchscreen' ready "
          f"({SCREEN_W}×{SCREEN_H}, {POLL_HZ} Hz, flip={args.flip}) — Ctrl+C to quit")

    period = 1.0 / POLL_HZ
    down = False                 # finger currently in contact?
    tracking_id = 0              # unique id per contact (MT protocol B)

    try:
        while True:
            if touch.is_pressed():
                x, y = touch.read_position()
                if flip_x:
                    x = SCREEN_W - 1 - x
                if flip_y:
                    y = SCREEN_H - 1 - y

                ui.write(e.EV_ABS, e.ABS_MT_SLOT, 0)
                if not down:
                    # New contact: assign a tracking id and assert BTN_TOUCH.
                    ui.write(e.EV_ABS, e.ABS_MT_TRACKING_ID, tracking_id)
                    ui.write(e.EV_KEY, e.BTN_TOUCH, 1)
                    down = True
                ui.write(e.EV_ABS, e.ABS_MT_POSITION_X, x)
                ui.write(e.EV_ABS, e.ABS_MT_POSITION_Y, y)
                ui.write(e.EV_ABS, e.ABS_X, x)        # single-touch compat
                ui.write(e.EV_ABS, e.ABS_Y, y)
                ui.syn()
            elif down:
                # Contact released: end the MT slot.
                ui.write(e.EV_ABS, e.ABS_MT_SLOT, 0)
                ui.write(e.EV_ABS, e.ABS_MT_TRACKING_ID, -1)
                ui.write(e.EV_KEY, e.BTN_TOUCH, 0)
                ui.syn()
                down = False
                tracking_id = (tracking_id + 1) & 0xFFFF

            time.sleep(period)
    except KeyboardInterrupt:
        print("\nExiting.")
    finally:
        if down:
            ui.write(e.EV_ABS, e.ABS_MT_SLOT, 0)
            ui.write(e.EV_ABS, e.ABS_MT_TRACKING_ID, -1)
            ui.write(e.EV_KEY, e.BTN_TOUCH, 0)
            ui.syn()
        ui.close()
        touch.close()


if __name__ == "__main__":
    main()
