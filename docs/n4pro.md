# The VSDinside N4 Pro (USB 5548:1023), as measured

Everything here was measured on the device on 2026-12-04 under WSL2, unless the line says otherwise. What the vendor
SDK and mirajazz claim and we have not checked is labelled "not measured" and stays that way. Nothing in this file is
about `ctx dock`; it is the hardware and its wire only.

The face is 10 LCD keys in two rows of five, four rotary knobs (each one pushes), and a touch strip under the knobs.
The whole thing speaks one CRT protocol over hidraw. It is the same protocol the Ajazz AKP05E and the other Mirabox
docks speak, so the byte tables below are shared with them; the layout is this dock's.

Sources, in the order they were checked:

| source | what it is | used for |
|---|---|---|
| the device, 2026-12-04 | hidraw captures and test scripts | every line marked measured |
| MiraboxSpace/StreamDock-Device-SDK, `StreamDockN4Pro.py` (MIT, but the transport is a closed `libtransport.so`) | the vendor's Python | the code meanings the SDK names, the image formats, the config order |
| 4ndv/mirajazz, `src/device.rs` + `state.rs` (MPL-2.0, open) | Rust | LED frames, vibration frame, JPEG instead of PNG |
| dvortsis/ajazz-companion-bridge, `devices.js` | JS | strip geometry (800×112, four zones), the 5–14 slot map |

## 1. What it is

| | |
|---|---|
| USB | `5548:1023`, iManufacturer `HOTSPOTEKUSB`, iProduct `HOTSPOTEKUSB HID DEMO`, bcdDevice `0.02` (measured) |
| interfaces | two: HID with vendor usage page `0xFFA0` (the dock), and an HID keyboard (report id 1) + consumer control (report id 2) (measured) |
| nodes | `/dev/hidraw0` = the vendor interface; `/dev/hidraw1` = the keyboard interface. Which index each one lands on depends on probe order — the rule below matches on the interface, not the index (not measured which way round it comes up on a fresh boot) |

**Ours is `/dev/hidraw0`** — the one with vendor usage page `0xFFA0`: no report IDs, 512-byte IN reports on endpoint
`0x82`, 1024-byte OUT reports on endpoint `0x03`. That is where every CRT write goes and every input report arrives.
`/dev/hidraw1` is the keyboard interface, 64-byte IN on endpoint `0x81`; it stayed silent through the whole capture
(measured).

How to tell them apart without a datasheet:

```
ls -l /sys/class/hidraw/*/device      # each node's interface; read the sibling's uevent for the usage page
cat /sys/class/hidraw/hidraw0/device/uevent    # HID_ID=000300A0… is the 0xFFA0 one
```

Or the way it was told apart here: open each node, write `DIS` and `LIG` to it, and watch which one starts reporting
keys when you press one. Only the vendor interface ever spoke (measured).

## 2. Setting it up on Linux / WSL

**The udev rule.** Two lines in `/etc/udev/rules.d/71-streamdock.rules`, so this user may open both nodes without
root (measured — this is the file that was in place):

```
SUBSYSTEM=="usb", ATTRS{idVendor}=="5548", MODE="0666"
SUBSYSTEM=="hidraw", ATTRS{idVendor}=="5548", MODE="0666"
```

Then `sudo udevadm control --reload-rules && sudo udevadm trigger`. **The hidraw rule needs a re-trigger to take
effect**: reloading the rules alone leaves the nodes as they were until the device is replugged. `sudo udevadm trigger
--subsystem-match=hidraw` is what made `0666` show up without a replug (measured).

**On WSL** the dock lives on the Windows side of the USB stack. From an elevated Windows shell:

```
usbipd bind --busid 14-4
usbipd attach --wsl --busid 14-4
```

and from WSL again after every replug. The busid is the one this machine reports; `usbipd list` says it.

**It drops off USB when you stop talking to it.** Once woken, the dock resets itself about 50 s after the host's
heartbeat stops. Two drops were seen before the heartbeat was understood (20:53:34 and 20:55:07), each 8–40 s after
the last writer closed the node (measured): `dmesg` shows `vhci_hcd: connection closed` then `usb 1-2: USB
disconnect`, and usbipd puts the dock back at `Shared` and does not reattach. The keep-alive test settled it —
`CONNECT` every 5 s from 21:00:00 to 21:09:06, no drop for ten minutes; the drop came at 21:09:59, about 53 s after
the last `CONNECT` (measured). So:

- heartbeat while attached: `CONNECT` every 5 s. The vendor SDK runs a heartbeat thread and mirajazz sends the same
  `CONNECT` as `keep_alive` (both agree; not measured against the vendor's closed transport).
- expect it to fall off WSL about a minute after you stop. Reattach by hand with `usbipd attach --wsl --busid 14-4`
  — the udev rule then applies by itself, no replug needed (measured).
- or let Windows do it: `usbipd attach --wsl --busid 14-4 --auto-attach`. This is the fallback the measurements point
  at; whether `--auto-attach` behaves is not measured here. The Elgato setup in the README skips it on purpose — it
  locks up for some owners — but that is a different device's story, not this one's.

**It is silent until woken.** Before `DIS` and `LIG` are sent, neither interface says anything at all, however much
you press (measured). Every session therefore opens the same way: `DIS`, then `LIG 0 0 <pct>`, then whatever else.
`HAN` is the command that puts it back to sleep, but it was never sent here (not measured).

## 3. Wire protocol

Every write is a 1025-byte HID report: report id `0x00`, then the payload, padded with `0x00` to 1024 bytes.

```
byte 0      report id, always 0x00
bytes 1..5  "CRT" 00 00                  (43 52 54 00 00)
byte 6..    the command
…           padded with 0x00 to byte 1023
```

Commands, as sent (measured = we sent it and saw the result; vendor/mirajazz = their source, not measured here):

| command | bytes after the `CRT\0\0` header | does | status |
|---|---|---|---|
| `DIS` | `44 49 53` | wake the display | measured |
| `LIG` | `4c 49 47 00 00 <pct>` | key backlight, `pct` 0–100 | measured at 60 (the keys lit); other values not swept |
| `BAT` | `42 41 54 00 00 <len_hi> <len_lo> <slot+1>` then the image bytes | start one image for a slot | measured |
| `STP` | `53 54 50` | flush: everything sent since the last `STP` goes on screen | measured |
| `CLE` | `43 4c 45 00 00 00 <slot+1>`, or `… 00 FF` for all | clear one slot's image, or all of them | from mirajazz, not measured |
| `HAN` | `48 41 4e` | sleep | from the vendor SDK / mirajazz, not measured |
| `CONNECT` | `43 4f 4e 4e 45 43 54` | keep-alive | measured |
| `LBLIG` | `4c 42 4c 49 47 <pct>` | dial LED brightness, 0–100 | measured |
| `SETLB` | `53 45 54 4c 42` then 4 × `r g b` | the four dial LED colours | measured |
| `QUCMD` | `51 55 43 4d 44 1f 11 00 <vib> 00 11` | vibration, and the other device config | frame sent, meaning unconfirmed — see *Vibration* below |
| `MOD` | `4d 4f 44 00 00 30+mode` | mode | from mirajazz, not measured |

mirajazz also has a shutdown — `CLE 00 44 43`, then `HAN` — which was never sent here.

Two details worth keeping: `BAT`'s slot byte is **slot + 1** (slot 11 is sent as 12), and the length is two bytes,
big-endian, of the image data only — not of the report.

### Image upload

One image per `BAT`, in chunks that are each a whole 1024-byte report:

```
write  report id 0 + "CRT\0\0" + "BAT" 00 00 len_hi len_lo (slot+1)   padded to 1024
write  report id 0 + image bytes 0..1023                              padded to 1024
write  report id 0 + image bytes 1024..end                            padded to 1024
…
write  report id 0 + "CRT\0\0" + "STP"                                padded to 1024
```

A 112×112 JPEG at quality 90 comes to a few kilobytes, so a key is three or four reports. The length in `BAT` is the
whole image; the chunks are cut at 1024 with no header of their own (measured). The images did not appear on the dock
until `STP` was sent (measured).

### Image geometry

| zone | size | rotated | format | status |
|---|---|---|---|---|
| a key | 112×112 | 180° | JPEG works; the vendor says PNG, mirajazz sends JPEG | measured for JPEG 112×112 |
| a strip zone | 176×112 | 180° | JPEG | measured that 176×112 fits, full border visible |
| the whole strip | 800×112 | 180° | — | from ajazz-companion-bridge and the vendor's `touchscreen_image_format`, not measured |
| a boot logo | 800×480 | 180° | JPEG | from the vendor SDK, not measured |

The vendor's own `key_image_format` says size `(112, 112)`, format `PNG`, rotation 180 — not measured as PNG; JPEG is
what was sent and what showed. **Rotate 180° before encoding**: sent unrotated, the keys came up upside down
(measured). The strip is the same: rotated 180°, a 176×112 image sits upright with its whole border on screen
(measured).

### Slot map

Measured by painting every slot with its own number and an arrow, then looking at the dock. Input code `c` is the
code from §4.

| slot | what is on it | input code |
|---|---|---|
| 1–4 | strip zones, left to right | taps `0x40`–`0x43` |
| 5 | nothing measured | — |
| 6–10 | bottom row, left to right | `0x06`–`0x0a` |
| 11–15 | top row, left to right | `0x01`–`0x05` |

So for a key code `c`: slot `c + 10` when `c ≤ 5` (top row), slot `c` when `c ≥ 6` (bottom row). Slot 5 was never
painted or tapped and what it is for is not known (not measured). The bridge draws its main keys to slots 5–14 — top
row 10–14, bottom 5–9 — one lower than the slots measured here; its own map has not been checked against the hardware
(not measured). The vendor SDK numbers keys "bottom-left first" and gives the secondary-screen zones 176×112 each
(`_2rdScreenWidth`) — the same shape as what was measured, not measured as such.

### LEDs

Four RGB LEDs, one per dial. `LBLIG <pct>` sets their brightness and `SETLB r g b r g b r g b` sets the four colours,
left dial first (measured: 20:59, `ff0000 00ff00 0000ff ffffff` came up red, green, blue, white on dials K1→K4).
Brightness 100 → 50 → 25 dimmed visibly by eye; 0 was not tested (measured). 10 % is livable and 25 % and up are too
bright (the operator, by eye). mirajazz has a `transport_reset_led_color` that resets them to default — not measured.

### Vibration

`CRT\0\0QUCMD 1f 11 00 <vib> 00 11`, `vib` `0x11` for on and `0xFF` for off. mirajazz's `set_vibration` says it
"matches Mirabox's official app". The frame was sent "off" on 2026-12-04 20:55 and the result was never written down —
**TO CONFIRM**, see §5.

The vendor's own reading of that frame does not fit. Its N4 Pro config is six values in `N4ProConfigEnumerate` order —
`LedFollowKeyLight`, `KeyLightOnDisconnect`, `CheckUsbPower`, `EnableVibration`, `ResetUsbReport`,
`EnableBootVideo` — with `0x11` on/default and `0xFF` off. Under that reading the frame's six bytes are
`LedFollowKeyLight=0x1f`, `KeyLightOnDisconnect=0x11`, `CheckUsbPower=0x00`, `EnableVibration=0x11`,
`ResetUsbReport=0x00`, `EnableBootVideo=0x11` — which puts `0x1f`, a value neither source defines, in the first slot,
and says vibration is on whenever mirajazz sends "off". The two readings cannot both be right (not measured).

## 4. Input reports

512-byte reports on the vendor interface, no report id. Two kinds share the same node:

```
byte 0..2   "ACK"                       (41 43 4b)
byte 3..4   00 00                       event packet
byte 5..7   "OK"                        (4f 4b)  — event packets only
byte 8      the code                    see the table
byte 9      the state                  0 release, 1 press; 2 seen on touch packets
byte 10..   the rest zero

byte 0..2   "ACK"
byte 3..7   "ARX\0\0\0"                touch-point packet (41 52 58 00 00 00)
byte 8       00
byte 9       the state
bytes 10..11 x, big-endian
bytes 12..13 y, big-endian
```

Measured: every key sends a press **and** a release; knob presses and turns send no release; strip taps send state 0
only; a swipe is one report at the end of a run of touch-point packets. The vendor's `decode_input_event` agrees with
every code below. It also drops a report whose state is neither 0 nor 1, so a state-2 touch packet decodes to nothing
on the vendor side either (vendor source; the state-2 packets themselves are measured).

| code | what | state | release? |
|---|---|---|---|
| `0x01`–`0x05` | top row keys, left to right | 1 then 0 | yes |
| `0x06`–`0x0a` | bottom row keys, left to right | 1 then 0 | yes |
| `0x40`–`0x43` | strip zones, left to right | 0 only | no release |
| `0x37` `0x35` `0x33` `0x36` | knob press K1 K2 K3 K4 | 1 only | **no release** |
| `0xa0` / `0xa1` | K1 turn left / right | 0 only | n/a |
| `0x50` / `0x51` | K2 turn left / right | 0 only | n/a |
| `0x90` / `0x91` | K3 turn left / right | 0 only | n/a |
| `0x70` / `0x71` | K4 turn left / right | 0 only | n/a |
| `0x38` | swipe (vendor: left) | 0 only | n/a |
| `0x39` | swipe (vendor: right) | 0 only | n/a |
| `0x00` | the code a touch-point packet carries; the `ARX` ones also hold x/y | 0, 1 and 2 seen | n/a |

Layout, as measured: top row left to right is `0x01`…`0x05`, bottom row left to right `0x06`…`0x0a`, knobs left to
right K1…K4. The vendor's names for the same codes are `KEY_11`…`KEY_15` on the top row and `KEY_6`…`KEY_10` below,
with `0x40`–`0x43` as `KEY_1`…`KEY_4`: the vendor numbers the strip 1–4 and the keys from 6 up, which leaves slot 5
with nothing mapped to it — the same gap measured above.

**Which events have no release:** knob presses (`0x33`/`0x35`/`0x36`/`0x37`, state 1 and nothing after), strip taps
(`0x40`–`0x43`, state 0 and nothing after), swipes (`0x38`/`0x39`, one report). Only the ten LCD keys send both edges.
A driver that wants a click out of a knob press has to take the press as the whole event.

Knob turns come one report per detent and repeat while the dial keeps turning (measured: four to seven reports in a
row, all the same code). One tap on the strip is a run of packets (measured): an `OK` packet with code `0x00` and
state 1 — the touch down, its x/y the first point — then three `ARX` packets repeating that point with state 0, 1 and
2, then a packet with the tap code `0x40`–`0x43`, state 0, and the last point.

The strip is about 800 px wide: taps landed at x ≈ 57, 233, 456, 633 (and 796), y ≈ 66–94 (measured). Four zones of
176 across 800 px is ajazz-companion-bridge's geometry, which the tap positions are consistent with — the 800 itself
is not measured.

Swipes: measured that `0x38` and `0x39` arrive as one report, state 0, at the end of a stream of touch-point packets.
Which direction each one means is the vendor's (`0x38` left, `0x39` right) and was **not** confirmed by hand.

## 5. Open questions

Everything here is still open. "Measured" above means measured on 2026-12-04; these were not, or were tried and the
result not written down.

| what | status |
|---|---|
| vibration on/off | the `QUCMD` frame was sent "off" at 20:55 and the result is TO CONFIRM. Whether it survives a power cycle is unknown; sending it on every connect makes that not matter |
| the other `QUCMD` bytes | `1f 11 00 … 00 11` — what `0x1f` is, and which of the six config slots is which, is unconfirmed (see §3) |
| swipe direction | `0x38` left / `0x39` right comes from the vendor SDK; not confirmed by hand |
| `LIG 0` | LED brightness 0 was not tested; only 100, 50 and 25 were seen to dim |
| `HAN` (sleep) | never sent; whether the dock really sleeps and what wakes it is untested |
| `CONNECT` necessity for the display | the drop test shows the dock falls off USB without a heartbeat; whether `DIS`/`CONNECT` is needed for anything else is not measured |
| key image format | PNG is what the vendor says, JPEG is what was measured. PNG untested |
| slot 5 | painted or tapped? unknown |
| the strip as one 800×112 image | from the bridge and the vendor SDK (`touchscreen_image_format` says 800×480 JPEG); not measured on this dock |
| the boot logo | `set_touchscreen_image` / `_set_boot_logo`, 800×480; not measured |
| a native full-screen background | the vendor's `transport_set_background_image_stream` — its bytes are in the closed transport, so unknown. Not needed |
| `MOD`, `CLE`, mirajazz's shutdown | never sent |
| which hidraw index the vendor interface gets | depends on probe order; the rule matches on the interface, not the index |
| the panel's offset | the strip sits slightly off-centre in its window, more margin at the top and right. Physical, ignored |
| dial LED brightness | 10 % is livable, 25 % and up too bright (the operator). Whether the dials follow the key brightness or have their own setting is the operator's call, undecided |