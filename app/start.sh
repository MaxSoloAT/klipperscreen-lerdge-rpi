#!/usr/bin/env bash
# Started by klipper-lcd.service: headless sway + KlipperScreen + touch + SPI stream.
# If any of them exits, this script exits too and systemd restarts everything.
set -uo pipefail
APP="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"

if [ "${1:-}" = klipperscreen ]; then       # called by sway, see sway.conf below
    "$KS_PYTHON" "$APP/ks_touch.py"
    swaymsg exit
    exit
fi

CONF="${LCD_CONF:-$APP/../lcd.conf}"
[ -r "$CONF" ] || { echo "cannot read $CONF" >&2; exit 2; }
MIRROR=none TOUCH_MIRROR=none TOUCH=yes SPI_SPEED=10000000 FPS=30 REFRESH=2
KS_PYTHON="$HOME/.KlipperScreen-env/bin/python" KS_SCREEN="$HOME/KlipperScreen/screen.py"
. <(tr -d "\r" < "$CONF") || exit 2       # survives editing on Windows
export KS_PYTHON KS_SCREEN

mirror() {      # combine mirrorings: "h h" -> none, "h v" -> hv
    local n=0 f
    for f in "$@"; do
        case "$f" in
            none) ;; h) n=$((n ^ 1));; v) n=$((n ^ 2));; hv|vh) n=$((n ^ 3));;
            *) echo "lcd.conf: MIRROR / TOUCH_MIRROR must be none, h, v or hv, not '$f'" >&2; return 1;;
        esac
    done
    local names=(none h v hv); echo "${names[n]}"
}
# This panel shows the picture mirrored left-right, hence the constant "h".
DISPLAY_FLIP=$(mirror h "$MIRROR") && TOUCH_FLIP=$(mirror "$MIRROR" "$TOUCH_MIRROR") || exit 2

export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
export WLR_BACKENDS=headless,libinput WLR_RENDERER=pixman
export LIBSEAT_BACKEND=noop WLR_LIBINPUT_NO_DEVICES=1     # input without anybody logged in
trap 'kill $(jobs -p) 2>/dev/null' EXIT

# No fullscreen: when a KlipperScreen dialog opens over a fullscreen window, sway gives it
# the touches but keeps showing the old window. Borderless windows fill the screen anyway.
cat > "$XDG_RUNTIME_DIR/klipper-lcd-sway.conf" <<EOF
output HEADLESS-1 resolution 480x320 position 0 0
input type:touch map_to_output HEADLESS-1
default_border none
default_floating_border none
for_window [title=".*"] fullscreen disable
exec $APP/start.sh klipperscreen
EOF
# grim triggers one harmless "DRM FD" error per second; keep it out of the journal
sway -c "$XDG_RUNTIME_DIR/klipper-lcd-sway.conf" 2> >(grep -v --line-buffered "backend DRM FD" >&2) &

echo "waiting for sway"
export WAYLAND_DISPLAY=
for _ in $(seq 150); do
    for sock in "$XDG_RUNTIME_DIR"/wayland-*; do
        [ -S "$sock" ] || [ -n "${LCD_TEST:-}" ] || continue
        case "$sock" in *.lock) continue;; esac
        if WAYLAND_DISPLAY="${sock##*/}" grim -t ppm -o HEADLESS-1 - >/dev/null 2>&1; then
            WAYLAND_DISPLAY="${sock##*/}"; break 2
        fi
    done
    sleep 0.1
done
[ -n "$WAYLAND_DISPLAY" ] || { echo "sway did not start" >&2; exit 1; }

echo "display mirror=$DISPLAY_FLIP touch=$TOUCH mirror=$TOUCH_FLIP speed=$SPI_SPEED fps=$FPS"
if [ "$TOUCH" = yes ]; then
    python3 -u "$APP/touch_mouse.py" --flip "$TOUCH_FLIP" &
fi
python3 -u "$APP/stream_screen.py" --method grim --output HEADLESS-1 --diff --rle \
    --refresh "$REFRESH" --speed "$SPI_SPEED" --fps "$FPS" --flip "$DISPLAY_FLIP" &

wait -n
echo "a component stopped, restarting everything" >&2
exit 1
