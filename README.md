# EMAX Servo Programmer (Unofficial)

A Windows 11–compatible replacement for the official EMAX USB servo
programmer software, built by reverse-engineering the original
application's USB traffic with Wireshark + USBPcap.

The official software was last updated around 2013, ships with a 2007-era
Silicon Labs USBXpress DLL, and does not work reliably (or at all) on
modern Windows. This project talks to the programmer hardware directly
via [pyusb](https://github.com/pyusb/pyusb) and a WinUSB driver, with no
dependency on the original DLL.

## Hardware

- Programmer: EMAX USB Servo Programmer (yinyanmodel.com)
- USB chip: Silicon Labs CP210x in USBXpress mode
- `VID=0x10C4`, `PID=0xEA61`
- Tested against `ds-v2` servo type (`0x29`)

## ⚠️ Compatibility note

This has only been **confirmed to send/receive protocol-level bytes
correctly** — it has not been validated against a servo that successfully
completes a Read/Write Config cycle. My own EMAX ES9052MD (a small nano
servo) never responded to Read Config with either the original software
or this replacement, and EMAX's own product pages don't list the
ES9052MD as programmable. The programmer hardware and this software both
appear to work correctly at the USB level — the servo simply never replies.

If you have one of the larger EMAX digital servos explicitly listed as
programmable (e.g. ES3054, ES3154, ES9258 series) and can get a
successful Read Config, **please open an issue** with the results — that
would let the unverified parts of the protocol (Drive Frequency divisor
encoding, bytes 10–12) finally get confirmed or corrected.

## Setup

1. Install Python 3.8+ from [python.org](https://python.org)
2. `pip install pyusb`
3. Install the WinUSB driver via [Zadig](https://zadig.akeo.ie):
   - Plug in the programmer
   - Options → List All Devices
   - Select **USBXpress Device** (`VID_10C4` / `PID_EA61`)
   - Select **WinUSB** → Replace Driver
   - Reboot (recommended)
4. If you get a `No backend available` error, you also need a libusb
   binary. Either:
   - `pip install libusb-package`, or
   - download `libusb-1.0.dll` from the
     [libusb releases page](https://github.com/libusb/libusb/releases)
     and place it in the same folder as the script
5. Run it:
   ```
   python emax_servo_programmer.py
   ```

To revert to the original Silicon Labs driver later, open Zadig again,
select the device, and replace the driver back.

## Protocol

Fully documented in the docstring at the top of
`emax_servo_programmer.py`. Summary:

**Read Config**
```
OUT EP2: 02 00 29      (read command + servo type)
IN  EP2: 00 29         (ACK)
IN  EP2: [32 bytes]    (config block)
```

**Write Config**
```
OUT EP2: 01 00 29      (write command + servo type)
IN  EP2: 00 29         (ACK)
OUT EP2: [32 bytes]    (config block)
```

The 32-byte config block layout (confirmed via diffing dozens of
captures against the original software) is documented byte-by-byte in
the script.

## Known limitations / unverified pieces

- **Drive Frequency**: only the high/low flag bit (byte[9] bit7) is
  confirmed. The specific frequency divisor (stored somewhere in bytes
  10–12) is an educated guess based on the `19531 / n` pattern observed
  in the official software's dropdown, and has not been confirmed
  against a real Read Config.
- **Internal OSC**: confirmed bit location (byte[8] bit7) but kept
  read-only in the UI per the original manual's warning against
  changing it.
- Bytes 10, 11, 15, and 27–29 are preserved from whatever was last read
  (or factory defaults) but their meaning is unknown.

## Disclaimer

Built through USB traffic analysis, not from any official
specification. Use at your own risk — incorrect servo parameters can
cause malfunction or damage per EMAX's own manual warnings.
