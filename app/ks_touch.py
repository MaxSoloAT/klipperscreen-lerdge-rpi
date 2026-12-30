#!/usr/bin/env python3
"""
ks_touch.py - run KlipperScreen with sliders that work on a touchscreen.

GTK3's scrolled lists claim every touch the moment it lands (to scroll), so a slider
inside a list never sees the finger. While a finger is on a slider, switch that
list's touch scrolling off. KlipperScreen's own files stay untouched.

    python ks_touch.py            # runs KS_SCREEN or /home/pi/KlipperScreen/screen.py
"""
import os
import sys

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, Gtk  # noqa: E402

E = Gdk.EventType
PRESS = (E.TOUCH_BEGIN, E.BUTTON_PRESS)
RELEASE = (E.TOUCH_END, E.TOUCH_CANCEL, E.BUTTON_RELEASE)
paused = []                                  # lists whose touch scrolling is off right now


def on_event(event, *_):
    kind = event.type
    if kind in PRESS:
        widget = Gtk.get_event_widget(event)
        area = widget.get_ancestor(Gtk.ScrolledWindow) if isinstance(widget, Gtk.Scale) else None
        if area and area.get_kinetic_scrolling():
            area.set_kinetic_scrolling(False)
            paused.append(area)
    Gtk.main_do_event(event)
    if kind in RELEASE:
        while paused:
            paused.pop().set_kinetic_scrolling(True)


def install():
    Gdk.event_handler_set(on_event)


if __name__ == "__main__":
    screen = os.environ.get("KS_SCREEN", "/home/pi/KlipperScreen/screen.py")
    sys.path.insert(0, os.path.dirname(screen))
    install()
    # not runpy: it changes sys.argv[0], and KlipperScreen restarts itself with sys.argv
    with open(screen, "rb") as f:
        exec(compile(f.read(), screen, "exec"), {"__name__": "__main__", "__file__": screen})
