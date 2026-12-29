#!/usr/bin/env python3
"""Driverless flatbed scanning for the HP Photosmart B110 over USB (macOS/Linux).

No HP driver needed, only libusb. The printer exposes its scanner as the
"HP-SCAN" service on an IEEE 1284.4 (DOT4) multiplexed USB interface. The
scanner is driven with SCL escape sequences and returns the image as an
MFPDTF block stream of uncompressed pixels, which is saved as PNG.

    hpscan.py                     # full platen, 300 dpi colour -> scan-<timestamp>.png
    hpscan.py page.png --gray     # greyscale
    hpscan.py --crop              # auto-crop and straighten to the document on the glass
    hpscan.py --size 210x297      # scan area in mm (from the platen origin corner)
    hpscan.py --info              # show scanner limits, don't scan
"""

import argparse
import glob
import re
import struct
import sys
import time

import usb.backend.libusb1
import usb.core
import usb.util
from PIL import Image, ImageChops, ImageFilter

HP_VENDOR = 0x03F0

# DOT4 commands (command channel = socket 0)
INIT, OPEN, CLOSE, CREDIT, CREDIT_REQ, EXIT, GET_SOCKET, ERROR = 0, 1, 2, 3, 4, 8, 9, 0x7F
MAX_PACKET = 16384


class ScanError(Exception):
    pass


def _backend():
    be = usb.backend.libusb1.get_backend()
    if be:
        return be
    libs = glob.glob("/opt/homebrew/lib/libusb-1.0*.dylib") + glob.glob("/usr/local/lib/libusb-1.0*.dylib")
    if libs:
        return usb.backend.libusb1.get_backend(find_library=lambda _: libs[0])
    raise ScanError("libusb not found. Install it with: brew install libusb")


class Dot4:
    """Minimal IEEE 1284.4 host over a pair of USB bulk endpoints."""

    def __init__(self, debug=False):
        self.debug = debug
        dev = None
        for d in usb.core.find(find_all=True, idVendor=HP_VENDOR, backend=_backend()):
            for intf in d.get_active_configuration():
                if (intf.bInterfaceClass, intf.bInterfaceSubClass, intf.bInterfaceProtocol) == (0xFF, 0xD4, 0):
                    dev, self.intf = d, intf
                    break
            if dev:
                break
        if not dev:
            raise ScanError("No HP device with a DOT4 (ff/d4/00) interface found on USB. Is it on and plugged in?")
        self.dev = dev
        self.name = dev.product
        n = self.intf.bInterfaceNumber
        usb.util.claim_interface(dev, n)
        dev.set_interface_altsetting(n, self.intf.bAlternateSetting)
        bulk = [e for e in self.intf if usb.util.endpoint_type(e.bmAttributes) == usb.util.ENDPOINT_TYPE_BULK]
        self.ep_out = next(e for e in bulk if usb.util.endpoint_direction(e.bEndpointAddress) == usb.util.ENDPOINT_OUT)
        self.ep_in = next(e for e in bulk if usb.util.endpoint_direction(e.bEndpointAddress) == usb.util.ENDPOINT_IN)
        self.rx = bytearray()
        self.h2p = {}      # socket -> credits we may spend sending to the device
        self.p2h = {}      # socket -> credits we have granted the device
        self.data = {}     # socket -> queued payloads
        self._drain()
        r = self._cmd(struct.pack(">BB", INIT, 0x20))
        if r[1] != 0:
            raise ScanError("DOT4 init failed (result 0x%02x). Try power-cycling the printer." % r[1])

    # -- raw packets --------------------------------------------------------
    def _drain(self):
        try:
            for _ in range(64):
                if not len(self.ep_in.read(MAX_PACKET + 6, timeout=100)):
                    break   # idle device answers with empty packets rather than timing out
        except usb.core.USBError:
            pass

    def _send(self, psid, ssid, payload, credit=0):
        pkt = struct.pack(">BBHBB", psid, ssid, 6 + len(payload), credit, 0) + payload
        if self.debug:
            print("  >", pkt[:24].hex(), len(pkt), file=sys.stderr)
        self.ep_out.write(pkt, timeout=10000)

    def _recv(self, timeout):
        """Read one packet; returns (socket, payload)."""
        deadline = time.monotonic() + timeout
        while True:
            if len(self.rx) >= 6:
                length = struct.unpack_from(">H", self.rx, 2)[0]
                if len(self.rx) >= length >= 6:
                    psid, _ssid, _len, credit, _ctl = struct.unpack_from(">BBHBB", self.rx)
                    payload = bytes(self.rx[6:length])
                    del self.rx[:length]
                    if self.debug:
                        print("  <", psid, credit, payload[:18].hex(), len(payload), file=sys.stderr)
                    self.h2p[psid] = self.h2p.get(psid, 0) + credit
                    return psid, payload
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("timed out waiting for the scanner")
            try:
                chunk = self.ep_in.read(MAX_PACKET + 6, timeout=max(1, int(min(left, 1.0) * 1000)))
            except usb.core.USBTimeoutError:
                continue
            if len(chunk):
                self.rx += chunk
            else:
                time.sleep(0.005)   # empty packet = nothing to say yet

    def _pump(self, timeout):
        """Read one packet and dispatch it. Returns a command reply or None."""
        sock, payload = self._recv(timeout)
        if sock != 0:
            self.p2h[sock] = max(0, self.p2h.get(sock, 0) - 1)
            self.data.setdefault(sock, []).append(payload)
            return None
        cmd = payload[0]
        if cmd & 0x80:
            return payload
        if cmd == CREDIT:          # device grants us credit
            s, _, n = struct.unpack_from(">BBH", payload, 1)
            self.h2p[s] = self.h2p.get(s, 0) + n
            self._send(0, 0, struct.pack(">BBBB", CREDIT | 0x80, 0, s, s), credit=1)
        elif cmd == CREDIT_REQ:    # device asks for credit; we grant on demand in read()
            s = payload[1]
            self._send(0, 0, struct.pack(">BBBBH", CREDIT_REQ | 0x80, 0, s, s, 0), credit=1)
        elif cmd == ERROR:
            raise ScanError("DOT4 error from device: socket %d code 0x%02x" % (payload[1], payload[3]))
        return None

    def _cmd(self, body, timeout=5):
        self._send(0, 0, body, credit=1)
        deadline = time.monotonic() + timeout
        while True:
            r = self._pump(max(0.01, deadline - time.monotonic()))
            if r and r[0] == body[0] | 0x80:
                return r

    # -- channels -----------------------------------------------------------
    def open(self, service):
        r = self._cmd(struct.pack(">B", GET_SOCKET) + service.encode())
        if r[1] != 0:
            raise ScanError("Device has no '%s' service (result 0x%02x)" % (service, r[1]))
        s = r[2]
        r = self._cmd(struct.pack(">BBBHHH", OPEN, s, s, MAX_PACKET, MAX_PACKET, 0xFFFF))
        if r[1] != 0:
            raise ScanError("Could not open '%s' channel (result 0x%02x)" % (service, r[1]))
        self.h2p[s] = struct.unpack_from(">H", r, 10)[0]
        self.p2h[s] = 0
        self.data[s] = []
        return s

    def close_channel(self, s):
        try:
            self._cmd(struct.pack(">BBB", CLOSE, s, s))
        except (TimeoutError, usb.core.USBError):
            pass
        self.data.pop(s, None)

    def write(self, s, buf):
        for i in range(0, len(buf), MAX_PACKET - 6):
            if self.h2p.get(s, 0) <= 0:
                r = self._cmd(struct.pack(">BBBH", CREDIT_REQ, s, s, 0xFFFF))
                self.h2p[s] = self.h2p.get(s, 0) + struct.unpack_from(">H", r, 4)[0]
                deadline = time.monotonic() + 10
                while self.h2p.get(s, 0) <= 0:   # wait for an unsolicited Credit
                    self._pump(max(0.01, deadline - time.monotonic()))
            self.h2p[s] -= 1
            self._send(s, s, buf[i:i + MAX_PACKET - 6])

    def read(self, s, timeout=30):
        """Return the next data payload on channel s."""
        deadline = time.monotonic() + timeout
        while not self.data[s]:
            if self.p2h.get(s, 0) <= 0:
                self._cmd(struct.pack(">BBBH", CREDIT, s, s, 8))
                self.p2h[s] = self.p2h.get(s, 0) + 8
                continue
            self._pump(max(0.01, deadline - time.monotonic()))
        return self.data[s].pop(0)

    def close(self):
        try:
            self._cmd(struct.pack(">BB", EXIT, 0), timeout=2)
        except Exception:
            pass
        usb.util.dispose_resources(self.dev)


class Scl:
    """HP Scanner Control Language over the DOT4 'HP-SCAN' channel."""

    # inquiry ids (ESC*s<id>E) and the command ids used with min/max inquiries
    SESSION_ID, ERR_COUNT, ERR_CODE = 505, 257, 259
    PIXELS_PER_LINE, BYTES_PER_LINE, LINES, DEVICE_PPI = 1024, 1025, 1026, 1028
    X_RES, Y_RES, X_EXTENT, Y_EXTENT = 10323, 10324, 10481, 10482
    ERRORS = {0: "command format error", 1: "unrecognized command", 2: "parameter error", 3: "illegal scan window",
              7: "lamp error", 500: "out of memory", 501: "scan head locked", 502: "cancelled on the printer",
              503: "pen door open", 1025: "home position missing"}

    def __init__(self, dot4):
        self.dot4 = dot4
        self.ch = dot4.open("HP-SCAN")
        self.buf = bytearray()

    def read(self, n, timeout=30):
        while len(self.buf) < n:
            self.buf += self.dot4.read(self.ch, timeout)
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    def send(self, cmd):
        self.dot4.write(self.ch, b"\x1b" + cmd.encode())

    def inquire(self, param, kind="E"):
        """kind: E = device parameter, L = minimum, H = maximum, R = present value.
        Returns an int, bytes (binary reply) or None (not supported)."""
        self.send("*s%d%s" % (param, kind))
        reply = bytearray()
        while not reply or reply[-1:] not in b"VNW":
            reply += self.read(1)
        m = re.match(rb"\x1b\*s%d[a-z](-?\d*)([VNW])$" % param, bytes(reply))
        if not m:
            raise ScanError("unexpected SCL reply %r" % bytes(reply))
        if m.group(2) == b"N":
            return None
        value = int(m.group(1))
        return value if m.group(2) == b"V" else self.read(value)

    def check(self, what):
        if self.inquire(self.ERR_COUNT):
            code = self.inquire(self.ERR_CODE)
            self.send("*oE")
            raise ScanError("%s: scanner error %s (%s)" % (what, code, self.ERRORS.get(code, "unknown")))

    def lock(self):
        self.send("E")            # reset
        self.send("*f1H")         # device lock
        self.send("*f0I")         # no lock timeout
        for _ in range(5):
            sid = self.inquire(self.SESSION_ID)
            if isinstance(sid, bytes) and sid.strip(b"0"):
                return
            time.sleep(1)
        raise ScanError("scanner is busy (could not get the device lock)")

    def release(self):
        try:
            self.send("E")
            self.send("*f0H")
        except Exception:
            pass
        self.dot4.close_channel(self.ch)

    def read_image(self, expected, progress):
        """Read one page from the MFPDTF stream; returns the raw raster bytes."""
        data = bytearray()
        timeout = 90              # first block waits for lamp warm-up and head travel
        while True:
            try:
                block_len, header_len, dtype, flags = struct.unpack("<IHBB", self.read(8, timeout))
            except TimeoutError:
                if len(data) >= expected:
                    break
                raise
            timeout = 30
            if dtype != 2 or header_len < 8 or block_len < header_len:
                raise ScanError("bad MFPDTF block header (type %d, len %d/%d)" % (dtype, block_len, header_len))
            self.read(header_len - 8)
            left = block_len - header_len
            done = bool(flags & 0x0A)             # end of page / end of document
            while left > 0:
                rec = self.read(1)[0]
                if rec == 1:                      # raster data
                    n = struct.unpack("<xH", self.read(3))[0]
                    data += self.read(n)
                    left -= 4 + n
                    progress(len(data))
                elif rec == 0:                    # start of page
                    self.read(35)
                    left -= 36
                elif rec == 2:                    # end of page
                    self.read(11)
                    left -= 12
                    done = True
                else:
                    raise ScanError("unknown MFPDTF record %d" % rec)
            if done:
                break
        return bytes(data)


def autocrop(img, dpi, say=lambda m: None):
    """Crop to the document lying on the glass, straightening it if it is skewed.

    Anything that differs from the white scanner lid counts as document, so a
    white sheet is found by its content and edge shadows, not by the paper."""
    f = max(1, round(dpi / 75))                      # analyse at ~75 dpi
    small = img.reduce(f)
    mm = dpi / f / 25.4                              # analysis pixels per mm
    diff = None
    for band in small.split():
        hist = band.histogram()
        lid = max(range(200, 256), key=hist.__getitem__)      # lid = most common bright level
        d = band.point(lambda v, lid=lid: 255 if abs(v - lid) > 24 else 0)
        diff = d if diff is None else ImageChops.lighter(diff, d)
    # The platen edges cast a thin dark line; ignore a 2 mm frame while detecting.
    edge = max(2, round(2 * mm))
    mask = Image.new("L", small.size, 0)
    mask.paste(diff.crop((edge, edge, small.width - edge, small.height - edge)), (edge, edge))
    mask = mask.filter(ImageFilter.MinFilter(3)).filter(ImageFilter.MaxFilter(3))   # drop dust specks
    box = mask.getbbox()
    if not box:
        say("auto-crop: nothing found on the glass, keeping the full scan")
        return img

    def area(angle):
        b = mask.rotate(angle, expand=True).getbbox()
        return (b[2] - b[0]) * (b[3] - b[1])

    near = round(4 * mm)                             # "pushed against a platen edge" distance
    angle = min(range(-20, 21), key=area)
    angle = min((angle + t / 10 for t in range(-10, 11)), key=area)
    if abs(angle) < 0.3 or area(angle) > 0.97 * area(0):
        angle = 0.0                                  # already straight (or not a rectangle)
    if angle:
        say("auto-crop: straightening by %.1f degrees" % angle)
        fill = 255 if img.mode == "L" else (255, 255, 255)
        img = img.rotate(angle, resample=Image.BICUBIC, expand=True, fillcolor=fill)
        mask = mask.rotate(angle, expand=True).resize((-(-img.width // f), -(-img.height // f)))
        box = mask.getbbox()
    else:                                            # give back the ignored frame at platen edges
        box = (0 if box[0] <= near else box[0], 0 if box[1] <= near else box[1],
               small.width if box[2] >= small.width - near else box[2],
               small.height if box[3] >= small.height - near else box[3])
    box = (box[0] * f, box[1] * f, min(img.width, box[2] * f), min(img.height, box[3] * f))
    if (box[2] - box[0]) * (box[3] - box[1]) > 0.97 * img.width * img.height:
        return img
    return img.crop(box)


def main():
    ap = argparse.ArgumentParser(description="Scan from an HP Photosmart B110 flatbed to PNG over USB.")
    ap.add_argument("output", nargs="?", help="output PNG (default: scan-YYYYmmdd-HHMMSS.png)")
    ap.add_argument("--dpi", type=int, default=300, help="resolution (default 300)")
    ap.add_argument("--gray", action="store_true", help="greyscale instead of colour")
    ap.add_argument("--size", metavar="WxH", help="scan area in mm from the platen origin (default: full platen)")
    ap.add_argument("--crop", action="store_true", help="auto-crop (and straighten) to the document on the glass")
    ap.add_argument("--info", action="store_true", help="print scanner limits and exit")
    ap.add_argument("--debug", action="store_true", help="trace DOT4 packets")
    a = ap.parse_args()

    def say(msg, end="\n"):
        print(msg, end=end, file=sys.stderr, flush=True)

    dot4 = scl = None
    try:
        dot4 = Dot4(debug=a.debug)
        scl = Scl(dot4)
        scl.lock()
        scl.send("*oE")
        ppi = scl.inquire(scl.DEVICE_PPI) or 300          # unit of position/extent
        max_w, max_h = scl.inquire(scl.X_EXTENT, "H"), scl.inquire(scl.Y_EXTENT, "H")
        min_dpi = max(scl.inquire(scl.X_RES, "L") or 0, scl.inquire(scl.Y_RES, "L") or 0)
        max_dpi = min(scl.inquire(scl.X_RES, "H") or 9999, scl.inquire(scl.Y_RES, "H") or 9999)
        if a.info:
            print("%s\n  platen: %.1f x %.1f mm\n  resolution: %d-%d dpi" % (
                dot4.name, max_w / ppi * 25.4, max_h / ppi * 25.4, min_dpi, max_dpi))
            return 0
        if not min_dpi <= a.dpi <= max_dpi:
            raise ScanError("--dpi must be between %d and %d" % (min_dpi, max_dpi))
        width, height = max_w, max_h
        if a.size:
            w_mm, h_mm = (float(x) for x in a.size.lower().split("x"))
            width = min(max_w, round(w_mm / 25.4 * ppi))
            height = min(max_h, round(h_mm / 25.4 * ppi))

        for cmd in ("*a%dT" % (4 if a.gray else 5),        # output data type: gray / colour
                    "*a%dG" % (8 if a.gray else 24),       # bits per pixel
                    "*m2S",                                # MFPDTF framing on
                    "*a0C",                                # no compression
                    "*a%dR" % a.dpi, "*a%dS" % a.dpi,
                    "*f0X", "*f0Y", "*f%dP" % width, "*f%dQ" % height):
            scl.send(cmd)
        scl.check("setting up the scan")
        px, row_bytes, rows = (scl.inquire(i) for i in (scl.PIXELS_PER_LINE, scl.BYTES_PER_LINE, scl.LINES))
        say("%s: scanning %.0f x %.0f mm at %d dpi %s (%d x %d px)" % (
            dot4.name, width / ppi * 25.4, height / ppi * 25.4, a.dpi, "gray" if a.gray else "colour", px, rows))

        scl.send("*oE")
        scl.send("*f0S")                                   # scan window
        total = row_bytes * rows
        raw = scl.read_image(total, lambda n: say("\r  %3d%%" % min(100, n * 100 // total), end=""))
        say("")
        got_rows = len(raw) // row_bytes
        if got_rows == 0:
            scl.check("scanning")
            raise ScanError("scanner returned no image data")
        if got_rows < rows:
            say("warning: scan ended early (%d of %d lines)" % (got_rows, rows))
        img = Image.frombuffer("L" if a.gray else "RGB", (px, got_rows), raw[:got_rows * row_bytes],
                               "raw", "L" if a.gray else "RGB", row_bytes, 1)
        if a.crop:
            img = autocrop(img, a.dpi, say)
            say("auto-crop: %.0f x %.0f mm" % (img.width / a.dpi * 25.4, img.height / a.dpi * 25.4))
        out = a.output or time.strftime("scan-%Y%m%d-%H%M%S.png")
        img.save(out, "PNG", dpi=(a.dpi, a.dpi))
        say("Saved %s" % out)
        return 0
    except (ScanError, TimeoutError, usb.core.USBError) as e:
        say("\nerror: %s" % e)
        return 1
    except KeyboardInterrupt:
        say("\ncancelled")
        return 130
    finally:
        if scl:
            scl.release()
        if dot4:
            dot4.close()


if __name__ == "__main__":
    sys.exit(main())
