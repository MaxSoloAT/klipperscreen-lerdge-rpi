#!/usr/bin/env bash
# Installs the SPI LCD + touch service.  ./install.sh   |   ./install.sh --uninstall
set -euo pipefail
SRC="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
DIR="$HOME/klipper-lcd"
UNIT=/etc/systemd/system/klipper-lcd.service
RULES=/etc/udev/rules.d/99-klipper-lcd.rules
MODPROBE=/etc/modprobe.d/klipper-lcd.conf
MODULES=/etc/modules-load.d/klipper-lcd.conf
BOOTCFG=/boot/firmware/config.txt
say() { echo; echo "== $*"; }
die() { echo "ERROR: $*" >&2; exit 1; }

[ "$(id -u)" -ne 0 ] || die "run this without sudo, as the user KlipperScreen is installed for"
sudo true                       # ask for the password now, if one is needed

if [ "${1:-}" = --uninstall ]; then
    sudo systemctl disable --now klipper-lcd 2>/dev/null || true
    sudo rm -f "$UNIT" "$RULES" "$MODPROBE" "$MODULES"
    sudo systemctl daemon-reload
    if [ -e "$DIR/.klipperscreen_was_enabled" ]; then
        sudo systemctl enable --now KlipperScreen
        rm "$DIR/.klipperscreen_was_enabled"
    fi
    echo "Service removed. The folder $DIR was kept: delete it yourself if you do not need it."
    exit
fi
[ -z "${1:-}" ] || die "unknown option $1 (only --uninstall is supported)"

say "Checking KlipperScreen"
[ -f "$HOME/KlipperScreen/screen.py" ] && [ -x "$HOME/.KlipperScreen-env/bin/python" ] ||
    die "~/KlipperScreen or ~/.KlipperScreen-env not found. Install KlipperScreen first (for example with KIAUH)"
! grep -qE '^\s*dtoverlay=ads7846' "$BOOTCFG" 2>/dev/null ||
    die "$BOOTCFG contains dtoverlay=ads7846, which takes over the touch controller. Comment the line out, reboot and try again"

say "Installing packages"
sudo apt-get update -q
sudo apt-get install -y -q --no-install-recommends sway grim python3-numpy python3-pil python3-spidev python3-evdev
python3 -c 'import RPi.GPIO' 2>/dev/null || sudo apt-get install -y -q --no-install-recommends python3-rpi-lgpio
SEAT=$(dpkg-query -W -f '${Version}' libseat1)
dpkg --compare-versions "$SEAT" ge 0.8 ||
    die "libseat $SEAT is too old, touch would hang. Raspberry Pi OS based on Debian 13 (Trixie) or newer is required"

say "Copying to $DIR"
sudo systemctl stop klipper-lcd 2>/dev/null || true
mkdir -p "$DIR"
if [ "$SRC" != "$DIR" ]; then
    rm -rf "$DIR/app"
    cp -r "$SRC/app" "$SRC/install.sh" "$SRC/klipper-lcd.service" "$SRC/README.md" "$SRC/PROTOCOL.md" "$DIR/"
    [ -e "$DIR/lcd.conf" ] && echo "lcd.conf already exists, keeping your settings" || cp "$SRC/lcd.conf" "$DIR/"
fi
chmod +x "$DIR/install.sh" "$DIR/app/start.sh"
python3 "$DIR/app/stream_screen.py" --selftest

say "SPI, uinput and permissions"
sudo raspi-config nonint do_spi 0
echo 'options spidev bufsiz=65536' | sudo tee "$MODPROBE" >/dev/null
echo uinput | sudo tee "$MODULES" >/dev/null
echo 'KERNEL=="uinput", GROUP="input", MODE="0660", OPTIONS+="static_node=uinput"' | sudo tee "$RULES" >/dev/null
sudo usermod -aG input,spi,gpio "$USER"
sudo modprobe uinput
sudo udevadm control --reload-rules
sudo udevadm trigger --name-match=uinput

say "Service klipper-lcd"
if systemctl is-enabled --quiet KlipperScreen 2>/dev/null; then
    touch "$DIR/.klipperscreen_was_enabled"         # --uninstall turns it back on
    sudo systemctl disable --now KlipperScreen
fi
# a kiosk started by hand from an older version would fight for the display
pkill -u "$USER" -f 'start_spi_kiosk\.sh|sway-spi\.conf|/stream_screen\.py|/touch_mouse\.py' || true
sed "s#@USER@#$USER#; s#@DIR@#$DIR#" "$SRC/klipper-lcd.service" | sudo tee "$UNIT" >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable -q klipper-lcd

if [ ! -e /dev/spidev0.0 ] || [ ! -e /dev/spidev0.1 ] ||
   [ "$(cat /sys/module/spidev/parameters/bufsiz 2>/dev/null || echo 0)" -lt 19208 ]; then
    say "DONE. A reboot is required: sudo reboot"
    echo "KlipperScreen will then appear on the display by itself."
    exit
fi
sudo systemctl restart klipper-lcd
echo "starting, this takes 15 seconds..."
sleep 15
if systemctl is-active --quiet klipper-lcd && [ "$(systemctl show -p NRestarts --value klipper-lcd)" = 0 ] &&
   pgrep -u "$USER" -f "$DIR/app/stream_screen.py" >/dev/null; then
    say "DONE. The service is running and will start on every boot"
    echo "Settings: $DIR/lcd.conf"
else
    sudo journalctl -u klipper-lcd -n 40 --no-pager
    die "the service did not start, see the log above"
fi
