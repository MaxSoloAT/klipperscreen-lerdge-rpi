"""
touch.py — XPT2046 / ADS7843 / TSC2046 resistive touchscreen driver for Raspberry Pi (SPI).

Typical wiring (XPT2046 breakout / combo TFT board):
    XPT2046  →  Raspberry Pi (BCM)
    CLK      →  GPIO 11  (SPI0 SCLK)
    MISO     →  GPIO 9   (SPI0 MISO)
    MOSI     →  GPIO 10  (SPI0 MOSI)
    CS       →  GPIO 8   (CE0)  ← driven by the kernel; CE1 is the STM32
    IRQ      →  GPIO 22  (configurable)
    VCC      →  3.3 V
    GND      →  GND
"""

import time
from typing import Callable, Optional, Tuple

# ── Pin definitions ───────────────────────────────────────────────────────────

CS_PIN  = None    # BCM GPIO for chip-select (driven LOW during transfers).
               # Set to None to let spidev drive CS via the device number.
IRQ_PIN = 22   # BCM GPIO connected to the touchscreen INT/PENIRQ line.
               # The controller pulls this LOW whenever the panel is touched.

# ── SPI bus settings ─────────────────────────────────────────────────────────

SPI_BUS    = 0
SPI_DEVICE = 0        # CE0; CE1 is the STM32
SPI_SPEED  = 2_000_000   # XPT2046 maximum

# ── Screen dimensions (must match your display) ───────────────────────────────

SCREEN_W = 480
SCREEN_H = 320

# ── Calibration ───────────────────────────────────────────────────────────────
# This panel is mounted rotated 90° relative to the display: the controller's
# X axis tracks *vertical* screen movement and its Y axis tracks *horizontal*,
# so we SWAP_XY before scaling. Both axes also count backwards vs the screen,
# hence the inverts. Re-run the __main__ tool and touch the four corners if you
# swap panels.
#
# Measured corners (raw_x, raw_y):
#   bottom-left (0,319)  ≈ ( 585, 3745)     top-left  (0,0)    ≈ (3460, 3740)
#   bottom-right(479,319)≈ ( 422,  308)     top-right (479,0)  ≈ (3499,  265)

SWAP_XY  = True     # controller X↔Y are swapped relative to the screen
INVERT_X = True     # screen X decreases as the (post-swap) raw value increases
INVERT_Y = True     # screen Y decreases as the (post-swap) raw value increases

# Ranges below are in POST-SWAP coordinates:
#   raw "x" (= controller Y) spans the screen's horizontal axis
#   raw "y" (= controller X) spans the screen's vertical axis
CAL_X_MIN = 290     # raw at right  edge  (→ screen x = 479 after invert)
CAL_X_MAX = 3740    # raw at left   edge  (→ screen x = 0   after invert)
CAL_Y_MIN = 500     # raw at bottom edge  (→ screen y = 319 after invert)
CAL_Y_MAX = 3490    # raw at top    edge  (→ screen y = 0   after invert)

# ── XPT2046 command bytes ─────────────────────────────────────────────────────
# Byte format: Start(1) | A2 A1 A0 (channel) | MODE(0=12-bit) | SER/DFR(0=diff) | PD1 PD0
#
#  Channel    A2 A1 A0    CMD
#  X pos       1  0  1   0xD0
#  Y pos       0  0  1   0x90
#  Z1 (press)  0  1  1   0xB0
#  Z2 (press)  1  0  0   0xC0

_CMD_X  = 0xD0
_CMD_Y  = 0x90
_CMD_Z1 = 0xB0
_CMD_Z2 = 0xC0

_SAMPLES = 5    # readings to average per position; trims 1 outlier each side


# ── Driver class ─────────────────────────────────────────────────────────────

class XPT2046Touch:
    """Driver for XPT2046-compatible resistive touchscreen controllers.

    Example:
        touch = XPT2046Touch()
        touch.register_interrupt(lambda: print(touch.read_position()))
        # ... or poll:
        while True:
            if touch.is_pressed():
                x, y = touch.read_position()
    """

    def __init__(
        self,
        cs_pin:     Optional[int] = CS_PIN,
        irq_pin:    int           = IRQ_PIN,
        spi_bus:    int           = SPI_BUS,
        spi_device: int           = SPI_DEVICE,
        spi_speed:  int           = SPI_SPEED,
    ) -> None:
        import spidev
        import RPi.GPIO as GPIO     # type: ignore — RPi-only

        self._gpio     = GPIO
        self._cs_pin   = cs_pin
        self._irq_pin  = irq_pin

        # ── GPIO ────────────────────────────────────────────────────────────
        GPIO.setmode(GPIO.BCM)
        GPIO.setwarnings(False)
        GPIO.setup(irq_pin, GPIO.IN, pull_up_down=GPIO.PUD_UP)

        if cs_pin is not None:
            GPIO.setup(cs_pin, GPIO.OUT, initial=GPIO.HIGH)

        # ── SPI ─────────────────────────────────────────────────────────────
        self._spi = spidev.SpiDev()
        self._spi.open(spi_bus, spi_device)
        self._spi.max_speed_hz  = spi_speed
        self._spi.mode          = 0    # CPOL=0 CPHA=0
        self._spi.bits_per_word = 8

        # When we drive CS manually, tell the kernel not to assert its own CS line.
        # The kernel keeps this flag after the program that set it exits, so set it both ways.
        self._spi.no_cs = cs_pin is not None

        print(
            f"XPT2046 init  CS=GPIO{cs_pin}  IRQ=GPIO{irq_pin}  "
            f"SPI{spi_bus}/{spi_device}  {spi_speed // 1000} kHz"
        )

    # ── Internal SPI helpers ─────────────────────────────────────────────────

    def _cs_assert(self) -> None:
        if self._cs_pin is not None:
            self._gpio.output(self._cs_pin, self._gpio.LOW)

    def _cs_release(self) -> None:
        if self._cs_pin is not None:
            self._gpio.output(self._cs_pin, self._gpio.HIGH)

    def _read_adc(self, cmd: int) -> int:
        """Send one command byte, clock out 16 bits, return 12-bit result."""
        # 3-byte transfer: [cmd, 0x00, 0x00]
        # Result is in the upper 12 bits of bytes [1] and [2], shifted right by 3.
        data = self._spi.xfer2([cmd, 0x00, 0x00])
        return ((data[1] << 8) | data[2]) >> 3

    def _read_averaged(self, cmd: int) -> int:
        """Return an averaged, outlier-trimmed ADC reading (less noise)."""
        self._cs_assert()
        samples = sorted(self._read_adc(cmd) for _ in range(_SAMPLES))
        self._cs_release()
        trimmed = samples[1:-1] if len(samples) > 2 else samples
        return sum(trimmed) // len(trimmed)

    # ── Public API ───────────────────────────────────────────────────────────

    def is_pressed(self) -> bool:
        """True when the screen is being touched (IRQ pin LOW)."""
        return not self._gpio.input(self._irq_pin)

    def read_raw(self) -> Tuple[int, int]:
        """Raw (x, y) ADC values in range 0–4095.  Use this for calibration."""
        return self._read_averaged(_CMD_X), self._read_averaged(_CMD_Y)

    def read_position(self) -> Tuple[int, int]:
        """Calibrated (x, y) clamped to SCREEN_W × SCREEN_H, honouring SWAP/INVERT."""
        raw_x, raw_y = self.read_raw()
        if SWAP_XY:
            raw_x, raw_y = raw_y, raw_x

        x = (raw_x - CAL_X_MIN) * SCREEN_W // (CAL_X_MAX - CAL_X_MIN)
        y = (raw_y - CAL_Y_MIN) * SCREEN_H // (CAL_Y_MAX - CAL_Y_MIN)

        if INVERT_X:
            x = SCREEN_W - 1 - x
        if INVERT_Y:
            y = SCREEN_H - 1 - y

        return (
            max(0, min(SCREEN_W - 1, x)),
            max(0, min(SCREEN_H - 1, y)),
        )

    def read_pressure(self) -> float:
        """Normalised touch pressure 0.0 (none) → 1.0 (max).

        Uses the Z1/Z2 channels:  pressure ≈ Rx × (X/4096) × (Z2/Z1 − 1)
        Simplified here to a 0–1 range suitable for threshold checks.
        """
        z1 = self._read_averaged(_CMD_Z1)
        z2 = self._read_averaged(_CMD_Z2)
        if z1 == 0:
            return 0.0
        return max(0.0, min(1.0, (z2 / z1 - 1.0) / 10.0))

    def register_interrupt(self, callback: Callable[[], None]) -> None:
        """Fire callback (no args) on the falling edge of IRQ (touch-down event).

        The callback runs in a background GPIO thread — keep it short.
        Call unregister_interrupt() before close().
        """
        self._gpio.add_event_detect(
            self._irq_pin,
            self._gpio.FALLING,
            callback=lambda _ch: callback(),
            bouncetime=50,      # ms — ignore glitches shorter than this
        )

    def unregister_interrupt(self) -> None:
        """Remove the GPIO edge-detect callback."""
        try:
            self._gpio.remove_event_detect(self._irq_pin)
        except RuntimeError:
            pass

    def close(self) -> None:
        """Release SPI bus and GPIO resources."""
        self.unregister_interrupt()
        self._spi.close()
        self._gpio.cleanup()


# ── Standalone calibration / test tool ───────────────────────────────────────

if __name__ == "__main__":
    print("=" * 55)
    print(" XPT2046 touch test  —  Ctrl+C to exit")
    print(f" CS=GPIO{CS_PIN}   IRQ=GPIO{IRQ_PIN}")
    print(f" SPI{SPI_BUS}/{SPI_DEVICE}  speed={SPI_SPEED // 1000} kHz")
    print(f" Screen {SCREEN_W}×{SCREEN_H}")
    print("=" * 55)
    print(" Touch the panel to see raw + calibrated coordinates.")
    print(" Touch all four corners to find your CAL_* values.\n")

    touch = XPT2046Touch()
    try:
        while True:
            if touch.is_pressed():
                raw_x, raw_y = touch.read_raw()
                x, y         = touch.read_position()
                pressure     = touch.read_pressure()
                print(
                    f"  raw=({raw_x:4d}, {raw_y:4d})  "
                    f"screen=({x:3d}, {y:3d})  "
                    f"pressure={pressure:.2f}"
                )
                time.sleep(0.05)
            else:
                time.sleep(0.01)
    except KeyboardInterrupt:
        print("\nExiting.")
    finally:
        touch.close()
