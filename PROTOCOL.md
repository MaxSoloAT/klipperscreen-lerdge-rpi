# SPI Frame Protocol — Raspberry Pi → STM32 Display

This document specifies the SPI protocol the Raspberry Pi uses to send 480×320
images to an STM32, which reassembles them and blits them to its display. It is
the contract between `rpi_spi.py` (sender, klipperscreen-lerdge-rpi) and `Core/Src/main.c`
(receiver, klipperscreen-lerdge-stm32). Both sides **must** agree on every
constant and byte order below.

The Pi is the SPI **master**; the STM32 is the SPI **slave**.

---

## 1. Physical layer

| Setting        | Value                          | Notes                                        |
|----------------|--------------------------------|----------------------------------------------|
| Bus            | SPI0                           | `/dev/spidev0.1`                             |
| Chip select    | CE1 (BCM **GPIO7**, NSS)       | CE0/GPIO8 is the XPT2046 touch controller    |
| SPI mode       | **0** (CPOL=0, CPHA=0)         | Clock idles low; data sampled on rising edge |
| Bit order      | **MSB-first**                  | spidev default                               |
| Word size      | 8 bits                         |                                              |
| Clock speed    | up to 10 MHz (default)         | Measured: 12 MHz is marginal, 16 MHz fails   |
| Signals        | SCLK, MOSI, MISO, NSS, GND     | MISO optional (Pi never reads); common GND required |

The STM32 must be configured as a **hardware-NSS SPI slave**, Motorola frame
format, 8-bit, CPOL=0/CPHA=0, MSB-first, matching the table above.

---

## 2. Endianness — read this twice

There are **two different byte orders** in this protocol. Mixing them up is the
most common bring-up bug.

- **Packet headers** (frame-start, chunk, frame-end) are **little-endian**
  16-bit fields.
- **Pixel data** is **big-endian** RGB-565 (high byte first).

---

## 3. Pixel format — RGB-565, big-endian

Each pixel is 2 bytes. Colour is packed as 5 bits red, 6 bits green, 5 bits blue:

```
 bit 15                              bit 0
 ┌───────────┬─────────────┬───────────┐
 │ R4 … R0   │ G5 … G0     │ B4 … B0   │
 │ (5 bits)  │ (6 bits)    │ (5 bits)  │
 └───────────┴─────────────┴───────────┘
   bits 15-11   bits 10-5     bits 4-0
```

Conversion from 8-bit RGB: `value = ((R>>3)<<11) | ((G>>2)<<5) | (B>>3)`.

The 16-bit value is transmitted **high byte first** (big-endian), as is common for SPI
displays. The firmware recombines the bytes for its 16-bit parallel LCD bus:

| Colour (R,G,B)   | 565 value | Byte 0 | Byte 1 |
|------------------|-----------|--------|--------|
| White (255,255,255) | `0xFFFF` | `FF` | `FF` |
| Black (0,0,0)       | `0x0000` | `00` | `00` |
| Red   (255,0,0)     | `0xF800` | `F8` | `00` |
| Green (0,255,0)     | `0x07E0` | `07` | `E0` |
| Blue  (0,0,255)     | `0x001F` | `00` | `1F` |

---

## 4. Frame structure

A full uncompressed frame is **307,344 bytes**, sent as **18 packets**:

```
┌─────────────────┐
│ FRAME_START     │  8 B
├─────────────────┤
│ CHUNK 0  header │  8 B   ─┐
│ CHUNK 0  pixels │ 19200 B │  lines 0–19
├─────────────────┤         │
│ CHUNK 1  header │  8 B    │
│ CHUNK 1  pixels │ 19200 B │  lines 20–39
├─────────────────┤         ├─ 16 chunks × 19,208 B = 307,328 B
│      …          │         │
├─────────────────┤         │
│ CHUNK 15 header │  8 B    │
│ CHUNK 15 pixels │ 19200 B │  lines 300–319
├─────────────────┤        ─┘
│ FRAME_END       │  8 B
└─────────────────┘
```

- Image is 480 wide × 320 tall.
- Each chunk carries **20 full scanlines** → `480 × 20 × 2 B = 19,200 B`.
- `16 chunks × 20 lines = 320 lines` = the whole frame.
- Chunk `n` covers rows `[n×20, n×20+19]`, sent top-to-bottom, and within each
  row left-to-right (row-major). Concatenating chunks 0…15 in order yields the
  full top-to-bottom framebuffer.

### 4.1 Full vs partial (diff) frames

A frame may carry **any subset** of the 16 chunks, not always all of them:

- **Full frame** — all 16 chunks (ids 0–15). Replaces the whole screen.
- **Partial / diff frame** — only the chunks whose pixels changed since the last
  frame (diff streaming, `stream_screen.py --diff`). Unsent rows keep their
  previous contents.

The framing is identical either way — `FRAME_START`, then one CHUNK packet per
included id (each carrying its true `chunk_id`), then `FRAME_END`. Nothing in the
headers flags "partial"; the receiver simply updates whichever chunk ids arrive.
The receiver therefore needs a persistent framebuffer (this firmware uses the
display controller's own memory) and must **not** assume that chunks arrive
sequentially or that all 16 are present.

---

## 5. Packet formats

All three header types are **8 bytes = four little-endian `uint16` fields**:
`magic`, then two type-specific fields, then a reserved word (always `0x0000`).

### 5.1 FRAME_START (8 B)

| Offset | Field      | Type    | Value      | Wire bytes (LE) |
|--------|------------|---------|------------|-----------------|
| 0      | magic      | uint16  | `0xA55A`   | `5A A5`         |
| 2      | frame_id   | uint16  | 0–65535    | id (LE)         |
| 4      | command    | uint16  | `0x0001`   | `01 00`         |
| 6      | reserved   | uint16  | `0x0000`   | `00 00`         |

Marks the start of a new frame and carries the `frame_id` all subsequent packets
in this frame will repeat.

### 5.2 CHUNK header (8 B) + pixel payload (19,200 B)

| Offset | Field      | Type    | Value      | Wire bytes (LE) |
|--------|------------|---------|------------|-----------------|
| 0      | magic      | uint16  | `0x55AA`   | `AA 55`         |
| 2      | frame_id   | uint16  | matches FRAME_START | id (LE) |
| 4      | chunk_id   | uint16  | 0–15       | chunk_id (LE)   |
| 6      | reserved   | uint16  | `0x0000`   | `00 00`         |

Immediately followed by exactly **19,200 bytes** of big-endian RGB-565 pixels
for the 20 scanlines this chunk represents (see §3, §4).

### 5.3 FRAME_END (8 B)

| Offset | Field      | Type    | Value      | Wire bytes (LE) |
|--------|------------|---------|------------|-----------------|
| 0      | magic      | uint16  | `0xAA55`   | `55 AA`         |
| 2      | frame_id   | uint16  | matches FRAME_START | id (LE) |
| 4      | command    | uint16  | `0x0002`   | `02 00`         |
| 6      | reserved   | uint16  | `0x0000`   | `00 00`         |

Signals the frame is complete. This firmware has already drawn every chunk by then
and only returns to waiting for the next FRAME_START.

### 5.4 RLE CHUNK header (8 B) + compressed payload (optional)

Same as §5.2 except for the magic and the last field:

| Offset | Field      | Type    | Value      | Wire bytes (LE) |
|--------|------------|---------|------------|-----------------|
| 0      | magic      | uint16  | `0x55AC`   | `AC 55`         |
| 2      | frame_id   | uint16  | matches FRAME_START | id (LE) |
| 4      | chunk_id   | uint16  | 0–15       | chunk_id (LE)   |
| 6      | length     | uint16  | payload bytes, multiple of 3, < 19200 | length (LE) |

The payload is a list of 3-byte runs: `count` (uint8, 1–255), then the colour as
big-endian RGB-565. Runs go row-major and may cross scanlines; the counts add up
to 9,600 pixels. The sender picks raw (§5.2) or RLE per chunk, whichever is
smaller, so both kinds can appear in one frame. Firmware without RLE support
treats this magic as a desync: flash the STM32 before enabling `--rle`.

**Gap after every chunk (raw or RLE).** Switching the LCD bus injects false SCK
edges, so the firmware draws only while NSS is high. The sender leaves an idle gap
long enough to draw the chunk (`rpi_spi.py`: `RLE_RUN_S`, `PIXEL_S`, `RAW_CHUNK_S`).

---

## 6. Transaction model, CS behaviour & flow control

**Each packet is a separate SPI transaction.** The master asserts NSS
(CS low), clocks the packet, then de-asserts NSS (CS high). So NSS pulses
**18 times per full frame** — once around FRAME_START, once around each
header+payload chunk, once around FRAME_END.

Implications for the STM32:

- Treat **each CS falling edge as the start of a packet**. With CPHA=0 the first
  bit is sampled on the first rising clock edge after CS falls.
- The chunk header (8 B) and its 19,200 B payload arrive **within the same CS
  assertion** — i.e. one 19,208-byte transaction. The firmware receives into a
  32 KB circular DMA buffer, which holds a whole chunk plus some reserve.
- Because every packet self-identifies via its magic number, the receiver can
  **resync at any packet boundary** if it gets lost (see §7).

**Flow control.** The sender leaves an idle gap after every chunk, long enough for
the firmware to draw it (§5.4). No extra wire is needed. If frames look torn,
lower the clock first (`SPI_SPEED` in `lcd.conf`, or `send_image.py --speed 8000000`);
`--chunk-delay <ms>` adds a further fixed pause before each packet.

### 6.1 READY/BUSY handshake (optional, sender side only)

`rpi_spi.send_frame()` can also wait for a GPIO line driven by the receiver.
**The current firmware does not drive such a line**; this is for firmware that does.

- The STM32 asserts **BUSY** when it starts receiving a chunk and releases the line
  to **READY** when it can accept the next packet. It must be READY before
  `FRAME_START`.
- Default polarity: BUSY = HIGH, READY = LOW (`--busy-active high`).
- The Pi sends `FRAME_START` at once, then waits for READY before every chunk and
  before `FRAME_END`. It raises `TimeoutError` after `--ready-timeout` (default 1 s).
- For a push-pull output use `--ready-pull none`, for open-drain the matching pull.
  Pick a free GPIO: 7–11 (SPI) and 22 (touch IRQ) are taken.

```bash
python3 send_image.py --pattern --ready-pin 25 --busy-active high
```

---

## 7. Receiver state machine

The panel memory is persistent across frames (§4.1): a chunk updates only its own
20 rows. The firmware draws each chunk as soon as it is complete, so nothing is
left to draw at `FRAME_END`.

```
IDLE
  └─ scan byte by byte until FRAME_START (0xA55A): store frame_id → RECEIVING

RECEIVING
  ├─ CHUNK (0x55AA) or RLE CHUNK (0x55AC), frame_id matches, chunk_id 0–15:
  │     wait for the whole payload, then for NSS high; draw at row chunk_id × 20
  ├─ FRAME_END (0xAA55), frame_id matches: → IDLE
  └─ anything else: → IDLE   (resync)
```

Resync rules:
- An **unknown magic**, a **frame_id mismatch**, a **chunk_id outside 0–15** or an
  invalid RLE length abandons the current frame. Chunks already drawn stay.
- Chunk ids need not be contiguous, in order, or all present.
- `reserved` is ignored.

---

## 8. Constants reference

| Name                | Value      | Meaning                              |
|---------------------|------------|--------------------------------------|
| `WIDTH`             | 480        | pixels per row                       |
| `HEIGHT`            | 320        | rows per frame                       |
| `BPP`               | 2          | bytes per pixel (RGB-565)            |
| `LINES_PER_CHUNK`   | 20         | scanlines carried per chunk          |
| `CHUNK_SIZE`        | 19,200     | pixel bytes per chunk (480×20×2)     |
| `CHUNKS_PER_FRAME`  | 16         | chunks per frame (320÷20)            |
| header size         | 8          | bytes, every packet                  |
| frame size          | 307,344    | bytes total per frame                |
| `MAGIC_FRAME_START` | `0xA55A`   | frame-start packet                   |
| `MAGIC_CHUNK`       | `0x55AA`   | chunk packet                         |
| `MAGIC_CHUNK_RLE`   | `0x55AC`   | compressed chunk packet              |
| `MAGIC_FRAME_END`   | `0xAA55`   | frame-end packet                     |
| `CMD_FRAME_START`   | `0x0001`   | command in frame-start header        |
| `CMD_FRAME_END`     | `0x0002`   | command in frame-end header          |

If any of these change, update **both** `rpi_spi.py` and the STM32 firmware.

---

## 9. Worked example — first bytes on the wire

Sending `frame_id = 1`, the very first transaction (FRAME_START) is:

```
5A A5 01 00 01 00 00 00
└mag┘ └id┘ └cmd┘ └rsv┘
```

The next transaction (CHUNK 0) begins:

```
AA 55 01 00 00 00 00 00   <- 8-byte header (magic, id=1, chunk=0, rsv)
FF FF FF FF … (19,200 B)  <- pixels for rows 0–19, big-endian 565
```

…chunks 1–15 follow with `chunk_id` 1…15, then the final transaction:

```
55 AA 01 00 02 00 00 00   <- FRAME_END (magic, id=1, cmd=2, rsv)
```
