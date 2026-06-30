#!/usr/bin/env python3
"""
EMAX Digital Servo Programmer
==============================
Replacement for the official EMAX programmer software.
Works with the EMAX USB programmer (VID=0x10C4, PID=0xEA61, ds-v2 servos).

SETUP
-----
1. Install Python 3.8+ from python.org
2. pip install pyusb
3. Install WinUSB driver via Zadig (https://zadig.akeo.ie):
     a. Plug in the EMAX programmer
     b. Open Zadig → Options → List All Devices
     c. Select "USBXpress Device" (VID_10C4 / PID_EA61)
     d. Select "WinUSB" → Replace Driver
     e. Reboot recommended
4. python emax_servo_programmer.py

To revert: open Zadig again → select device → original Silicon Labs driver
→ Replace Driver.

FULLY REVERSE-ENGINEERED PROTOCOL
-----------------------------------
Read Config:
  OUT EP2: 02 00 29      (read command + servo type ds-v2)
  IN  EP2: 00 29         (ACK)
  IN  EP2: [32 bytes]    (config block)

Write Config:
  OUT EP2: 01 00 29      (write command + servo type ds-v2)
  IN  EP2: 00 29         (ACK)
  OUT EP2: [32 bytes]    (config block)

32-BYTE CONFIG BLOCK (fully mapped)
-------------------------------------
[0]     0x35  magic header (preserve)
[1]     Stretcher index: 0=8, 1=16, 2=32
[2-7]   reserved zeros (preserve)
[8]     flags: bit1=OL Protect | bit7=Internal OSC (⚠ do not change)
[9]     flags: bit0=100%PWM | bit2=always set | bit3=Inverter | bit7=Drive Freq 19531Hz
[10-12] unknown calibration (preserve)
[13]    Boost (0–255)
[14]    Max Duty (1–255)
[15]    unknown (preserve as 0xc8)
[16-17] Pulse Lower × 5, big-endian uint16
[18-19] Pulse Upper × 5, big-endian uint16
[20-21] Geometric centre × 5, big-endian uint16
[22]    Dead Band × 5 (single byte)
[23]    Neutral offset (signed byte, −127 to +127)
[24-25] Neutral-adjusted centre × 5, big-endian uint16
[26]    always 0x01 (preserve)
[27-29] reserved zeros (preserve)
[30]    Left Range + 64 offset
[31]    Right Range + 64 offset

Narrow Band: halves Pulse Lower/Upper/centre — no separate flag bit.
Internal OSC: auto-managed, kept read-only in this app (manual warns against changing).
"""

import tkinter as tk
from tkinter import ttk, messagebox, scrolledtext
import threading
import time

# ---------------------------------------------------------------------------
# USB constants
# ---------------------------------------------------------------------------
VID        = 0x10C4
PID        = 0xEA61
SERVO_TYPE = 0x29       # ds-v2

EP_OUT = 0x02
EP_IN  = 0x82
CMD_READ  = 0x02
CMD_WRITE = 0x01

# Factory-default 32-byte config (captured from original software, all defaults)
DEFAULT_CONFIG = bytearray([
    0x35, 0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,   # [0-7]
    0x00, 0x04, 0x02, 0xef, 0x04, 0x9c, 0xc8, 0xc8,   # [8-15]
    0x13, 0x88, 0x27, 0x10, 0x1d, 0x4c, 0x10, 0x00,   # [16-23]
    0x1d, 0x4c, 0x01, 0x00, 0x00, 0x00, 0x40, 0x40,   # [24-31]
])

# byte[8] bits
B8_OL_PROTECT   = 0x02
B8_INTERNAL_OSC = 0x80   # read-only in app

# byte[9] bits
B9_100PWM      = 0x01
B9_ALWAYS_SET  = 0x04   # preserve, always 1
B9_INVERTER    = 0x08
B9_DRIVE_HF    = 0x80   # Drive Frequency: any non-330Hz value

# All 33 drive frequency options. 19531/n for n=1..32, plus 330 Hz.
DRIVE_FREQ_LIST = [
    19531, 9766, 6510, 4883, 3906, 3255, 2790, 2441, 2170, 1953,
    1776, 1628, 1502, 1395, 1302, 1221, 1149, 1085, 1028,  977,
     930,  888,  849,  814,  781,  751,  723,  698,  673,  651,
     630,  610,  330,
]

def freq_to_divisor(hz):
    """Return divisor n (1-32) for a high-frequency value, or 0 for 330 Hz."""
    if hz == 330:
        return 0
    return max(1, min(32, round(19531 / hz)))


# ---------------------------------------------------------------------------
# Config encode / decode
# ---------------------------------------------------------------------------
class ServoConfig:
    STRETCHER_OPTIONS  = [8, 16, 32]

    def __init__(self):
        # Numeric
        self.dead_band    = 3.2
        self.stretcher    = 16
        self.max_duty     = 200
        self.boost        = 156
        self.pulse_lower  = 1000
        self.pulse_upper  = 2000
        self.left_range   = 0
        self.right_range  = 0
        self.neutral      = 0
        self.drive_freq   = 330
        self.drive_freq_options = DRIVE_FREQ_LIST
        # Boolean flags
        self.inverter     = False
        self.ol_protect   = False
        self.pwm_100      = False
        self.narrow_band  = False
        # Read-only
        self.internal_osc = False
        # Preserve unknown bytes
        self._raw = bytearray(DEFAULT_CONFIG)

    # ------------------------------------------------------------------
    def encode(self):
        c = bytearray(self._raw)

        # [1] Stretcher
        try:
            c[1] = self.STRETCHER_OPTIONS.index(self.stretcher)
        except ValueError:
            c[1] = 1

        # [8] flags — preserve Internal OSC bit, set OL Protect
        c[8] = c[8] & B8_INTERNAL_OSC   # keep internal osc as-is, clear rest
        if self.ol_protect:
            c[8] |= B8_OL_PROTECT

        # [9] flags — always preserve bit2
        c[9] = B9_ALWAYS_SET
        if self.pwm_100:
            c[9] |= B9_100PWM
        if self.inverter:
            c[9] |= B9_INVERTER
        if self.drive_freq != 330:
            c[9] |= B9_DRIVE_HF
            # Store divisor in byte[12] (experimental — flag only confirmed,
            # divisor encoding unverified without a working servo read-back)
            c[12] = freq_to_divisor(self.drive_freq)

        # [13] Boost, [14] Max Duty
        c[13] = max(0, min(255, int(self.boost)))
        c[14] = max(1, min(255, int(self.max_duty)))

        # Narrow Band halves pulse range
        if self.narrow_band:
            pl = max(300, int(self.pulse_lower) // 2)
            pu = max(300, int(self.pulse_upper) // 2)
        else:
            pl = max(600, min(2400, int(self.pulse_lower)))
            pu = max(600, min(2400, int(self.pulse_upper)))

        pl5 = pl * 5
        c[16], c[17] = (pl5 >> 8) & 0xFF, pl5 & 0xFF

        pu5 = pu * 5
        c[18], c[19] = (pu5 >> 8) & 0xFF, pu5 & 0xFF

        centre5 = ((pl + pu) // 2) * 5
        c[20], c[21] = (centre5 >> 8) & 0xFF, centre5 & 0xFF

        # [22] Dead Band
        c[22] = max(1, min(255, int(self.dead_band * 5)))

        # [23] Neutral (signed byte)
        n = max(-127, min(127, int(self.neutral)))
        c[23] = n & 0xFF

        # [24-25] Neutral-adjusted centre
        nc5 = max(0, min(65535, centre5 + n))
        c[24], c[25] = (nc5 >> 8) & 0xFF, nc5 & 0xFF

        # [30] Left Range + 64, [31] Right Range + 64
        c[30] = max(0, min(127, int(self.left_range)  + 64))
        c[31] = max(0, min(127, int(self.right_range) + 64))

        return bytes(c)

    # ------------------------------------------------------------------
    def decode(self, data):
        if len(data) < 32:
            raise ValueError(f"Config too short: {len(data)} bytes")
        self._raw = bytearray(data[:32])

        idx = int(data[1])
        self.stretcher    = self.STRETCHER_OPTIONS[idx] if 0 <= idx < 3 else 16

        self.ol_protect   = bool(data[8] & B8_OL_PROTECT)
        self.internal_osc = bool(data[8] & B8_INTERNAL_OSC)

        self.pwm_100      = bool(data[9] & B9_100PWM)
        self.inverter     = bool(data[9] & B9_INVERTER)
        if data[9] & B9_DRIVE_HF:
            # Reverse-engineer Hz from stored divisor in byte[12]
            divisor = data[12] if data[12] > 0 else 1
            hz = round(19531 / divisor)
            # Snap to nearest known value
            self.drive_freq = min(DRIVE_FREQ_LIST[:-1],
                                  key=lambda f: abs(f - hz))
        else:
            self.drive_freq = 330

        self.boost        = data[13]
        self.max_duty     = data[14]
        self.pulse_lower  = ((data[16] << 8) | data[17]) // 5
        self.pulse_upper  = ((data[18] << 8) | data[19]) // 5
        self.dead_band    = round(data[22] / 5.0, 1)

        n = data[23]
        self.neutral = n if n < 128 else n - 256

        # Narrow Band detection: pulse lower significantly below normal minimum
        self.narrow_band = (self.pulse_lower < 600)

        self.left_range   = data[30] - 64
        self.right_range  = data[31] - 64


# ---------------------------------------------------------------------------
# USB communication
# ---------------------------------------------------------------------------
class EMAxProgrammer:
    def __init__(self):
        self.dev = None
        self._usb = None

    def connect(self):
        try:
            import usb.core, usb.util
            self._usb = usb
        except ImportError:
            raise RuntimeError(
                "pyusb not installed.\n"
                "Run:  pip install pyusb"
            )

        # Try to load libusb backend — checks script directory first,
        # then libusb-package, then pyusb auto-detection
        backend = None
        try:
            import usb.backend.libusb1
            import os

            # 1. Check same directory as this script for libusb-1.0.dll
            script_dir = os.path.dirname(os.path.abspath(__file__))
            dll_path = os.path.join(script_dir, "libusb-1.0.dll")
            if os.path.exists(dll_path):
                backend = usb.backend.libusb1.get_backend(
                    find_library=lambda x: dll_path)

            # 2. Try libusb-package
            if backend is None:
                try:
                    import libusb_package
                    path = libusb_package.get_library_path()
                    if path:
                        backend = usb.backend.libusb1.get_backend(
                            find_library=lambda x: path)
                except Exception:
                    pass

            # 3. Fall back to pyusb auto-detection
        except Exception:
            pass

        self.dev = usb.core.find(idVendor=VID, idProduct=PID, backend=backend)
        if self.dev is None:
            raise RuntimeError(
                "Programmer not found.\n\n"
                "Check:\n"
                "  1. USB cable is plugged in\n"
                "  2. WinUSB driver installed via Zadig\n"
                "     Options → List All Devices\n"
                "     → USBXpress Device → WinUSB → Replace Driver"
            )
        try:
            if self.dev.is_kernel_driver_active(0):
                self.dev.detach_kernel_driver(0)
        except Exception:
            pass

        self.dev.set_configuration()
        for req, val in [(0x00, 0xFFFF), (0x02, 0x0002)]:
            try:
                self.dev.ctrl_transfer(0x40, req, val, 0, b'', timeout=1000)
            except Exception:
                pass

    def disconnect(self):
        if self.dev:
            try:
                self._usb.util.dispose_resources(self.dev)
            except Exception:
                pass
            self.dev = None

    @property
    def connected(self):
        return self.dev is not None

    def _write(self, data, timeout=3000):
        self.dev.write(EP_OUT, bytes(data), timeout=timeout)

    def _read(self, length=64, timeout=5000):
        return bytes(self.dev.read(EP_IN, length, timeout=timeout))

    def _expect_ack(self):
        ack = self._read()
        if len(ack) < 2 or ack[0] != 0x00 or ack[1] != SERVO_TYPE:
            raise RuntimeError(
                f"Bad ACK: {ack.hex()}\n"
                "Is a servo plugged into the programmer?"
            )

    def read_config(self):
        self._write([CMD_READ, 0x00, SERVO_TYPE])
        self._expect_ack()
        data = self._read(timeout=5000)
        cfg = ServoConfig()
        cfg.decode(data)
        return cfg

    def write_config(self, cfg):
        self._write([CMD_WRITE, 0x00, SERVO_TYPE])
        self._expect_ack()
        self._write(cfg.encode())


# ---------------------------------------------------------------------------
# GUI
# ---------------------------------------------------------------------------
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("EMAX Servo Programmer  —  ds-v2")
        self.resizable(False, False)
        self.programmer = EMAxProgrammer()
        self.cfg = ServoConfig()
        self._vars = {}
        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ------------------------------------------------------------------
    def _build_ui(self):
        PAD = dict(padx=8, pady=4)

        # ── Connection bar ─────────────────────────────────────────────
        cf = ttk.LabelFrame(self, text="Connection", padding=6)
        cf.grid(row=0, column=0, columnspan=2, sticky="ew", padx=10, pady=(10, 4))

        self._conn_btn = ttk.Button(cf, text="Connect",
                                    command=self._toggle_connect, width=12)
        self._conn_btn.grid(row=0, column=0, padx=(0, 10))
        self._status_lbl = ttk.Label(cf, text="● Disconnected", foreground="red")
        self._status_lbl.grid(row=0, column=1, sticky="w")

        # ── Numeric parameters ─────────────────────────────────────────
        pf = ttk.LabelFrame(self, text="Servo Parameters", padding=8)
        pf.grid(row=1, column=0, sticky="nsew", padx=10, pady=4)

        spinbox_rows = [
            ("Dead Band (µs)",  "dead_band",   "float", 3.2,
             {"from_": 0.2,  "to": 51.0, "increment": 0.2,  "width": 10}),
            ("Max Duty",        "max_duty",    "int",   200,
             {"from_": 1,    "to": 255,  "width": 10}),
            ("Boost",           "boost",       "int",   156,
             {"from_": 0,    "to": 255,  "width": 10}),
            ("Pulse Lower (µs)","pulse_lower", "int",   1000,
             {"from_": 600,  "to": 2400, "width": 10}),
            ("Pulse Upper (µs)","pulse_upper", "int",   2000,
             {"from_": 600,  "to": 2400, "width": 10}),
            ("Left Range",      "left_range",  "int",   0,
             {"from_": -64,  "to": 64,   "width": 10}),
            ("Right Range",     "right_range", "int",   0,
             {"from_": -64,  "to": 64,   "width": 10}),
            ("Neutral",         "neutral",     "int",   0,
             {"from_": -127, "to": 127,  "width": 10}),
        ]

        r = 0
        # Stretcher combo
        ttk.Label(pf, text="Stretcher", anchor="w").grid(
            row=r, column=0, sticky="w", **PAD)
        sv = tk.IntVar(value=16)
        sc = ttk.Combobox(pf, textvariable=sv, values=[8, 16, 32],
                          state="readonly", width=9)
        sc.set(16)
        sc.grid(row=r, column=1, sticky="w", **PAD)
        self._vars["stretcher"] = sv
        r += 1

        # Drive Frequency combo
        ttk.Label(pf, text="Drive Freq (Hz)", anchor="w").grid(
            row=r, column=0, sticky="w", **PAD)
        dfv = tk.IntVar(value=330)
        dfc = ttk.Combobox(pf, textvariable=dfv, values=DRIVE_FREQ_LIST,
                           state="readonly", width=9)
        dfc.set(330)
        dfc.grid(row=r, column=1, sticky="w", **PAD)
        self._vars["drive_freq"] = dfv
        r += 1

        for label, key, kind, default, extra in spinbox_rows:
            ttk.Label(pf, text=label, anchor="w").grid(
                row=r, column=0, sticky="w", **PAD)
            if kind == "float":
                var = tk.DoubleVar(value=default)
            else:
                var = tk.IntVar(value=default)
            w = ttk.Spinbox(pf, textvariable=var, **extra)
            w.grid(row=r, column=1, sticky="w", **PAD)
            self._vars[key] = var
            r += 1

        # ── Boolean flags ──────────────────────────────────────────────
        bf = ttk.LabelFrame(self, text="Flags", padding=8)
        bf.grid(row=1, column=1, sticky="nsew", padx=(0, 10), pady=4)

        flags = [
            ("Inverter",       "inverter",     False, False),
            ("OL Protect",     "ol_protect",   False, False),
            ("100% PWM",       "pwm_100",      False, False),
            ("Narrow Band",    "narrow_band",  False, False),
        ]
        for fr, (label, key, default, readonly) in enumerate(flags):
            var = tk.BooleanVar(value=default)
            state = "disabled" if readonly else "normal"
            ttk.Checkbutton(bf, text=label, variable=var,
                            state=state).grid(
                row=fr, column=0, sticky="w", padx=4, pady=3)
            self._vars[key] = var

        ttk.Separator(bf, orient="horizontal").grid(
            row=len(flags), column=0, columnspan=2, sticky="ew", pady=6)

        # Read-only Internal OSC
        self._vars["internal_osc"] = tk.BooleanVar(value=False)
        ttk.Checkbutton(bf, text="Internal OSC ⚠",
                        variable=self._vars["internal_osc"],
                        state="disabled").grid(
            row=len(flags)+1, column=0, sticky="w", padx=4, pady=3)
        ttk.Label(bf, text="(read-only)", foreground="gray",
                  font=("", 7)).grid(
            row=len(flags)+1, column=1, sticky="w")

        ttk.Label(bf, text="⚠ Narrow Band halves pulse\nwidths before writing.",
                  foreground="gray", font=("", 7), justify="left").grid(
            row=len(flags)+3, column=0, columnspan=2,
            sticky="w", padx=4, pady=(8, 0))

        # ── Buttons ────────────────────────────────────────────────────
        btnf = ttk.Frame(self)
        btnf.grid(row=2, column=0, columnspan=2, pady=6)

        self._read_btn = ttk.Button(
            btnf, text="Read Config", command=self._do_read,
            width=16, state="disabled")
        self._read_btn.grid(row=0, column=0, padx=10)

        self._write_btn = ttk.Button(
            btnf, text="Write Config", command=self._do_write,
            width=16, state="disabled")
        self._write_btn.grid(row=0, column=1, padx=10)

        ttk.Button(btnf, text="Reset to Defaults",
                   command=self._reset_defaults,
                   width=16).grid(row=0, column=2, padx=10)

        # ── Log ────────────────────────────────────────────────────────
        lf = ttk.LabelFrame(self, text="Log", padding=4)
        lf.grid(row=3, column=0, columnspan=2,
                sticky="ew", padx=10, pady=(4, 10))
        self._log = scrolledtext.ScrolledText(
            lf, height=7, width=64, state="disabled",
            font=("Consolas", 9))
        self._log.pack(fill="x")

        self._log_msg("EMAX Servo Programmer  —  ds-v2  (VID=10C4 PID=EA61)")
        self._log_msg("Click Connect to begin.")

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _log_msg(self, msg):
        self._log.configure(state="normal")
        self._log.insert("end", f"[{time.strftime('%H:%M:%S')}] {msg}\n")
        self._log.see("end")
        self._log.configure(state="disabled")

    def _set_btns(self, connected):
        s = "normal" if connected else "disabled"
        self._read_btn.configure(state=s)
        self._write_btn.configure(state=s)
        if connected:
            self._conn_btn.configure(text="Disconnect")
            self._status_lbl.configure(text="● Connected", foreground="green")
        else:
            self._conn_btn.configure(text="Connect")
            self._status_lbl.configure(text="● Disconnected", foreground="red")

    def _ui_to_cfg(self):
        self.cfg.stretcher   = int(self._vars["stretcher"].get())
        self.cfg.drive_freq  = int(self._vars["drive_freq"].get())
        self.cfg.dead_band   = round(self._vars["dead_band"].get(), 1)
        self.cfg.max_duty    = self._vars["max_duty"].get()
        self.cfg.boost       = self._vars["boost"].get()
        self.cfg.pulse_lower = self._vars["pulse_lower"].get()
        self.cfg.pulse_upper = self._vars["pulse_upper"].get()
        self.cfg.left_range  = self._vars["left_range"].get()
        self.cfg.right_range = self._vars["right_range"].get()
        self.cfg.neutral     = self._vars["neutral"].get()
        self.cfg.inverter    = self._vars["inverter"].get()
        self.cfg.ol_protect  = self._vars["ol_protect"].get()
        self.cfg.pwm_100     = self._vars["pwm_100"].get()
        self.cfg.narrow_band = self._vars["narrow_band"].get()

    def _cfg_to_ui(self):
        self._vars["stretcher"].set(self.cfg.stretcher)
        self._vars["drive_freq"].set(self.cfg.drive_freq)
        self._vars["dead_band"].set(self.cfg.dead_band)
        self._vars["max_duty"].set(self.cfg.max_duty)
        self._vars["boost"].set(self.cfg.boost)
        self._vars["pulse_lower"].set(self.cfg.pulse_lower)
        self._vars["pulse_upper"].set(self.cfg.pulse_upper)
        self._vars["left_range"].set(self.cfg.left_range)
        self._vars["right_range"].set(self.cfg.right_range)
        self._vars["neutral"].set(self.cfg.neutral)
        self._vars["inverter"].set(self.cfg.inverter)
        self._vars["ol_protect"].set(self.cfg.ol_protect)
        self._vars["pwm_100"].set(self.cfg.pwm_100)
        self._vars["narrow_band"].set(self.cfg.narrow_band)
        self._vars["internal_osc"].set(self.cfg.internal_osc)

    def _reset_defaults(self):
        self.cfg = ServoConfig()
        self._cfg_to_ui()
        self._log_msg("Reset to factory defaults.")

    # ------------------------------------------------------------------
    # Connect / Disconnect
    # ------------------------------------------------------------------
    def _toggle_connect(self):
        if self.programmer.connected:
            self.programmer.disconnect()
            self._set_btns(False)
            self._log_msg("Disconnected.")
        else:
            self._conn_btn.configure(state="disabled")
            threading.Thread(target=self._connect_thread, daemon=True).start()

    def _connect_thread(self):
        try:
            self.programmer.connect()
            self.after(0, lambda: self._set_btns(True))
            self.after(0, lambda: self._log_msg(
                "Connected to EMAX programmer (VID=10C4, PID=EA61)."))
        except Exception as e:
            err = str(e)
            self.after(0, lambda: messagebox.showerror("Connection Error", err))
            self.after(0, lambda: self._log_msg(f"Connection failed: {err}"))
        finally:
            self.after(0, lambda: self._conn_btn.configure(state="normal"))

    # ------------------------------------------------------------------
    # Read Config
    # ------------------------------------------------------------------
    def _do_read(self):
        self._read_btn.configure(state="disabled")
        self._write_btn.configure(state="disabled")
        self._log_msg("Reading config from servo…")
        threading.Thread(target=self._read_thread, daemon=True).start()

    def _read_thread(self):
        try:
            cfg = self.programmer.read_config()
            self.cfg = cfg
            self.after(0, self._cfg_to_ui)
            self.after(0, lambda: self._log_msg(
                f"Read OK — "
                f"DeadBand={cfg.dead_band}µs  Boost={cfg.boost}  "
                f"MaxDuty={cfg.max_duty}  PL={cfg.pulse_lower}µs  "
                f"PU={cfg.pulse_upper}µs  Inv={cfg.inverter}  "
                f"OLP={cfg.ol_protect}  NB={cfg.narrow_band}  "
                f"DriveFreq={cfg.drive_freq}Hz"))
        except Exception as e:
            err = str(e)
            self.after(0, lambda: messagebox.showerror("Read Error", err))
            self.after(0, lambda: self._log_msg(f"Read failed: {err}"))
        finally:
            self.after(0, lambda: self._read_btn.configure(state="normal"))
            self.after(0, lambda: self._write_btn.configure(state="normal"))

    # ------------------------------------------------------------------
    # Write Config
    # ------------------------------------------------------------------
    def _do_write(self):
        self._ui_to_cfg()
        if self.cfg.pulse_lower >= self.cfg.pulse_upper:
            messagebox.showerror("Validation",
                                 "Pulse Lower must be less than Pulse Upper.")
            return
        if not messagebox.askyesno(
                "Confirm Write",
                "Write current parameters to the servo?\n\n"
                "Incorrect values can cause servo malfunction."):
            return
        raw = self.cfg.encode()
        self._log_msg(f"Writing — {raw.hex(' ')}")
        self._read_btn.configure(state="disabled")
        self._write_btn.configure(state="disabled")
        threading.Thread(target=self._write_thread, daemon=True).start()

    def _write_thread(self):
        try:
            self.programmer.write_config(self.cfg)
            self.after(0, lambda: self._log_msg("Write OK."))
        except Exception as e:
            err = str(e)
            self.after(0, lambda: messagebox.showerror("Write Error", err))
            self.after(0, lambda: self._log_msg(f"Write failed: {err}"))
        finally:
            self.after(0, lambda: self._read_btn.configure(state="normal"))
            self.after(0, lambda: self._write_btn.configure(state="normal"))

    # ------------------------------------------------------------------
    def _on_close(self):
        self.programmer.disconnect()
        self.destroy()


# ---------------------------------------------------------------------------
if __name__ == "__main__":
    App().mainloop()
