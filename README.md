# klipperscreen-lerdge-rpi

Run KlipperScreen on a Lerdge 480×320 touchscreen from a Raspberry Pi over SPI.

The picture goes to an STM32 adapter board, which draws it on the display; touches come back to KlipperScreen. It runs as a systemd service: it starts with the Raspberry Pi and restarts after a failure.

This is one half of the project. The other half is [klipperscreen-lerdge-stm32](https://github.com/MaxSoloAT/klipperscreen-lerdge-stm32), the firmware for the adapter board. Use matching versions of both: older firmware does not understand the compressed data.

```
KlipperScreen → sway (virtual 480×320 screen) → stream_screen.py → SPI → STM32 → display
KlipperScreen ← sway ← touch_mouse.py ← SPI ← XPT2046 touchscreen
```

![Boot image on the Lerdge LCD V2.0](docs/boot-screen.jpg)

*The boot image stays on the display until KlipperScreen starts.*

## Features

- Sends only the parts of the screen that changed, compressed. Small changes take 5–15 ms to send.
- Up to 30 frames per second (configurable).
- Native Linux touchscreen: taps, scrolling and sliders.
- One setting mirrors the picture and touch together.
- One script installs, updates and removes everything.

## Requirements

- Raspberry Pi with **Raspberry Pi OS based on Debian 13 (Trixie)** or newer. Touch would hang on older versions, so the installer refuses them. Developed on a Raspberry Pi 4.
- **KlipperScreen** already installed (`~/KlipperScreen` and `~/.KlipperScreen-env`, where KIAUH puts it).
- The STM32 board flashed with the klipperscreen-lerdge-stm32 firmware.

## Wiring

| Signal | Raspberry Pi | Connects to |
|---|---|---|
| SCLK | GPIO11 (pin 23) | STM32 PA5 **and** touch T_CLK |
| MOSI | GPIO10 (pin 19) | STM32 PA7 **and** touch T_DIN |
| MISO | GPIO9 (pin 21) | touch T_DO (PA6 on the STM32, not needed for the picture) |
| CE1 | GPIO7 (pin 26) | STM32 PA4 |
| CE0 | GPIO8 (pin 24) | touch T_CS |
| IRQ | GPIO22 (pin 15) | touch T_IRQ |
| GND | GND | board GND, **required** |

## Installation

1. Copy this repository to the Pi: either `git clone` it there, or copy the folder from your computer (use your own folder, user name and address):

   ```bash
   scp -r klipperscreen-lerdge-rpi pi@192.168.1.50:~
   ```

2. On the Pi, run the installer from that folder **without sudo**:

   ```bash
   cd ~/klipperscreen-lerdge-rpi
   bash install.sh
   ```

3. If it asks for a reboot, run `sudo reboot`.

The installer:

- installs `sway`, `grim` and the Python libraries;
- enables SPI and gives your user access to SPI and touch;
- copies the program to `~/klipper-lcd`;
- disables the standard `KlipperScreen` service, so that two copies do not run;
- creates and starts the `klipper-lcd` service.

Run it again to update: your `lcd.conf` is kept.

## Configuration

The file is `~/klipper-lcd/lcd.conf`:

```bash
nano ~/klipper-lcd/lcd.conf
sudo systemctl restart klipper-lcd
```

| Setting | Default | What it does |
|---|---|---|
| `MIRROR` | `none` | mirrors the picture **together with touch**: `h` left↔right, `v` top↔bottom, `hv` 180° turn |
| `TOUCH_MIRROR` | `none` | additionally mirrors touch only, if the picture is right but touches are not |
| `TOUCH` | `yes` | `no` turns touch off |
| `SPI_SPEED` | `10000000` | SPI clock, Hz |
| `FPS` | `30` | maximum frame rate |
| `REFRESH` | `2` | seconds in which the whole screen is renewed, even a static one |
| `KS_PYTHON`, `KS_SCREEN` | standard paths | where KlipperScreen is installed |

The boot image shown before KlipperScreen starts is stored in the STM32 and does not depend on `MIRROR`. The firmware README explains how to mirror it.

## Managing the service

| Action | Command |
|---|---|
| Status | `systemctl status klipper-lcd` |
| Restart | `sudo systemctl restart klipper-lcd` |
| Stop | `sudo systemctl stop klipper-lcd` |
| Log | `journalctl -u klipper-lcd -n 50` |
| Uninstall | `bash ~/klipper-lcd/install.sh --uninstall` |

Uninstalling removes the service and turns the standard `KlipperScreen` service back on if it was enabled before. The packages and the `~/klipper-lcd` folder stay.

## Touch calibration

Needed only if touches are offset (for mirrored ones use `MIRROR` and `TOUCH_MIRROR`):

```bash
sudo systemctl stop klipper-lcd
python3 ~/klipper-lcd/app/touch.py        # touch the corners, Ctrl+C to quit
```

The program prints `raw=(X, Y)`. Put the extreme values into `CAL_X_MIN`, `CAL_X_MAX`, `CAL_Y_MIN` and `CAL_Y_MAX` in `~/klipper-lcd/app/touch.py`. The axes are swapped here: `CAL_X` is the **second** number (`Y`), `CAL_Y` is the **first** (`X`). Then start the service again. Reinstalling replaces `touch.py`, so keep a copy of your numbers.

## Troubleshooting

| What you see | What to do |
|---|---|
| Only the boot image | check `systemctl status klipper-lcd` and the log; check GND and CE1 |
| Noise, shifted strips | set `SPI_SPEED=8000000`; use a shorter cable |
| Wrong colours or a broken picture, including the boot image | bad contact between the STM32 and the display, see the firmware README |
| No touch | check T_CS, T_IRQ, T_DO; `/boot/firmware/config.txt` must not contain `dtoverlay=ads7846` |
| The service stopped with code 2 | mistake in `lcd.conf`, the log says which |

To test the display without KlipperScreen (colour bars):

```bash
sudo systemctl stop klipper-lcd
python3 ~/klipper-lcd/app/send_image.py --pattern
```

## Files

| File | Purpose |
|---|---|
| `install.sh` | install, update, uninstall |
| `lcd.conf` | settings |
| `klipper-lcd.service` | service template |
| `app/start.sh` | starts all parts; if one stops, the service restarts them all |
| `app/stream_screen.py` | captures the screen and sends the changed strips |
| `app/rpi_spi.py` | SPI protocol |
| `app/touch.py`, `app/touch_mouse.py` | XPT2046 driver and virtual Linux touchscreen |
| `app/ks_touch.py` | runs KlipperScreen so that sliders respond to touch |
| `app/send_image.py` | sends a single picture, for testing |
| `docs/` | photo for this README |
| `PROTOCOL.md` | [protocol description](PROTOCOL.md) |

## Disclaimer

Unofficial project, not affiliated with KlipperScreen or Lerdge.

## License

[MIT](LICENSE).
