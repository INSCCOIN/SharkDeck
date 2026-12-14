#!/usr/bin/env python3
"""sWarD — multi-adapter passive Wi-Fi wardriver for SharkDeck. Stdlib only.

  sudo python3 sWarD.py [--out DIR] [--dwell SEC] [--gps DEV] [--include IFACE] [--exclude IFACE]
  sudo python3 sWarD.py --list          show detected adapters and exit

Every USB Wi-Fi adapter is put into monitor mode and the 2.4/5 GHz channels
are shared out between them. Adapters can be plugged in or pulled while it
runs. Onboard (non-USB) Wi-Fi is left alone unless named with --include.
Adapters are put back into managed mode on exit.

Output (per session, in --out, default ~/.sharkdeck/sward):
  sward-YYYYmmdd-HHMMSS.wigle.csv   WiGLE CSV (coords blank without GPS)
  sward-YYYYmmdd-HHMMSS.pcap        radiotap management frames
  sward.db                          SQLite, deduplicated across sessions

GPS is optional: gpsd on localhost:2947, or raw NMEA from --gps DEV, or the
first /dev/ttyACM* / /dev/ttyUSB* that speaks NMEA. Found automatically.

  sudo python3 sWarD.py --doctor        explain why an adapter isn't working

Keys: Tab view (Networks/Devices/Searches)  S sort  / filter  C clear filter
      A hide/show antennas  Up/Down/PgUp/PgDn move  Q quit
"""

import argparse
import curses
import glob
import json
import os
import shutil
import signal
import socket
import sqlite3
import struct
import subprocess
import sys
import termios
import threading
import time
from datetime import datetime

NAME = "sWarD"
VERSION = "1.0"
ETH_P_ALL = 0x0003
DWELL = 0.35
PRIORITY_24 = [1, 6, 11]
LOCK = threading.Lock()
STOP = threading.Event()


# ------------------------------------------------------------------ helpers

def sh(args, timeout=10):
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout + r.stderr
    except Exception as e:  # noqa: BLE001
        return 1, str(e)


def now():
    return time.time()


def ts(t):
    return datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M:%S")


def mac(b):
    return ":".join("%02x" % x for x in b)


def freq_to_chan(f):
    if f == 2484:
        return 14
    if 2412 <= f <= 2472:
        return (f - 2407) // 5
    if 5000 <= f <= 5895:
        return (f - 5000) // 5
    if 5955 <= f <= 7115:
        return (f - 5950) // 5
    return 0


def chan_band(ch):
    return "2.4" if ch <= 14 else "5"


def read(path, default=""):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


# ------------------------------------------------------------------ parsing

# radiotap field: bit -> (align, size)
RT_FIELDS = {0: (8, 8), 1: (1, 1), 2: (1, 1), 3: (2, 4), 4: (1, 2), 5: (1, 1),
             6: (1, 1), 7: (2, 2), 8: (2, 2), 9: (2, 2), 10: (1, 1), 11: (1, 1),
             12: (1, 1), 13: (1, 1), 14: (2, 2)}


def parse_radiotap(pkt):
    """Return (header_len, rssi_dbm or None, freq or 0, has_fcs)."""
    if len(pkt) < 8 or pkt[0] != 0:
        return None
    rlen = struct.unpack_from("<H", pkt, 2)[0]
    if rlen > len(pkt):
        return None
    present = struct.unpack_from("<I", pkt, 4)[0]
    off = 8
    p = present
    while p & 0x80000000 and off + 4 <= rlen:
        p = struct.unpack_from("<I", pkt, off)[0]
        off += 4
    rssi, freq, fcs = None, 0, False
    for bit in range(15):
        if not present & (1 << bit):
            continue
        align, size = RT_FIELDS[bit]
        off = (off + align - 1) & ~(align - 1)
        if off + size > rlen:
            break
        if bit == 1:
            fcs = bool(pkt[off] & 0x10)
        elif bit == 3:
            freq = struct.unpack_from("<H", pkt, off)[0]
        elif bit == 5:
            rssi = struct.unpack_from("b", pkt, off)[0]
        off += size
    return rlen, rssi, freq, fcs


def parse_ies(body):
    ies = {}
    i = 0
    while i + 2 <= len(body):
        eid, ln = body[i], body[i + 1]
        val = body[i + 2:i + 2 + ln]
        if len(val) < ln:
            break
        if eid == 221:
            ies.setdefault(221, []).append(val)
        elif eid not in ies:
            ies[eid] = val
        i += 2 + ln
    return ies


def _suites(data, off):
    """Read a count + list of 4-byte suites. Returns (list of last-byte types, new off)."""
    if off + 2 > len(data):
        return [], off
    n = struct.unpack_from("<H", data, off)[0]
    off += 2
    out = []
    for _ in range(n):
        if off + 4 > len(data):
            break
        out.append(data[off + 3])
        off += 4
    return out, off


CIPHER = {1: "WEP40", 2: "TKIP", 4: "CCMP", 5: "WEP104", 8: "GCMP", 9: "GCMP256", 10: "CCMP256"}
AKM = {1: "EAP", 2: "PSK", 6: "PSK", 8: "SAE", 12: "EAP", 18: "OWE", 24: "SAE"}


def _rsn_like(data, off, label):
    """Parse RSN/WPA body from the group-cipher offset; return '[LABEL-AKM-CIPHER]' tags."""
    if off + 4 > len(data):
        return ["[%s]" % label]
    off += 4  # group cipher
    pairwise, off = _suites(data, off)
    akms, off = _suites(data, off)
    ciph = "+".join(CIPHER.get(c, "?") for c in pairwise) or "?"
    tags = []
    for a in akms or [0]:
        name = AKM.get(a, "?")
        lab = label
        if label == "WPA2" and name in ("SAE", "OWE"):
            lab = "WPA3" if name == "SAE" else "OWE"
        tags.append("[%s-%s-%s]" % (lab, name, ciph))
    return tags


def auth_mode(cap, ies):
    tags = []
    if 221 in ies:
        for v in ies[221]:
            if v[:4] == b"\x00\x50\xf2\x01":
                tags += _rsn_like(v, 6, "WPA")
    if 48 in ies:
        tags += _rsn_like(ies[48], 2, "WPA2")
    if not tags and cap & 0x10:
        tags.append("[WEP]")
    tags.append("[ESS]" if cap & 0x01 else "[IBSS]")
    return "".join(tags)


def short_enc(auth):
    if "WPA3" in auth:
        return "WPA3" + ("/2" if "WPA2" in auth else "")
    if "OWE" in auth:
        return "OWE"
    if "WPA2" in auth:
        return "WPA2-EAP" if "EAP" in auth else "WPA2"
    if "WPA-" in auth:
        return "WPA"
    if "WEP" in auth:
        return "WEP"
    return "OPEN"


def decode_ssid(raw):
    if raw is None:
        return ""
    if not raw.strip(b"\x00"):
        return ""
    return raw.decode("utf-8", "replace").replace("\n", " ").replace(",", "_")


def parse_frame(pkt):
    """Return a dict describing an interesting frame, or None."""
    rt = parse_radiotap(pkt)
    if not rt:
        return None
    rlen, rssi, freq, fcs = rt
    f = pkt[rlen:len(pkt) - 4] if fcs else pkt[rlen:]
    if len(f) < 24:
        return None
    fc = f[0]
    ftype = (fc >> 2) & 3
    sub = (fc >> 4) & 0xF
    flags = f[1]
    a1, a2, a3 = f[4:10], f[10:16], f[16:22]
    base = {"rssi": rssi, "freq": freq}
    if ftype == 0:
        if sub in (8, 5):  # beacon / probe response
            if len(f) < 36:
                return None
            cap = struct.unpack_from("<H", f, 34)[0]
            ies = parse_ies(f[36:])
            ch = ies[3][0] if 3 in ies and ies[3] else freq_to_chan(freq)
            if freq and 3 not in ies:
                ch = freq_to_chan(freq)
            base.update(kind="ap", bssid=mac(a3), ssid=decode_ssid(ies.get(0)),
                        auth=auth_mode(cap, ies), chan=ch, beacon=(sub == 8))
            return base
        if sub == 4:  # probe request
            ies = parse_ies(f[24:])
            base.update(kind="probe", client=mac(a2), ssid=decode_ssid(ies.get(0)))
            return base
        return None
    if ftype == 2:
        ds = flags & 3
        if ds == 1:
            bssid, client = a1, a2
        elif ds == 2:
            bssid, client = a2, a1
        else:
            return None
        if client[0] & 1 or bssid[0] & 1:
            return None
        base.update(kind="data", bssid=mac(bssid), client=mac(client))
        return base
    return None


# ------------------------------------------------------------------ adapters

def iface_type(iface):
    rc, out = sh(["iw", "dev", iface, "info"])
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("type "):
            return line.split()[1]
    if shutil.which("iwconfig"):  # wireless-extensions-only drivers
        _, out = sh(["iwconfig", iface])
        if "Mode:Monitor" in out:
            return "monitor"
    # ARPHRD_IEEE80211_RADIOTAP = 803
    if read("/sys/class/net/%s/type" % iface) == "803":
        return "monitor"
    return "managed"


DEFAULT_CHANS = list(range(1, 14)) + [36, 40, 44, 48, 52, 56, 60, 64, 100, 104, 108, 112,
                                      116, 120, 124, 128, 132, 136, 140, 149, 153, 157, 161, 165]


def wext_channels(iface):
    """Channel list from 'iwlist IFACE channel' for drivers without nl80211."""
    if not shutil.which("iwlist"):
        return []
    _, out = sh(["iwlist", iface, "channel"])
    chans = []
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("Channel ") and ":" in line:
            try:
                ch = int(line.split()[1])
            except (ValueError, IndexError):
                continue
            if ch and ch not in chans:
                chans.append(ch)
    return chans


def phy_channels(phy):
    _, out = sh(["iw", "phy", phy, "info"])
    chans = []
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("* ") and "MHz" in line and "[" in line:
            if "disabled" in line:
                continue
            try:
                fr = int(float(line[2:].split()[0]))
            except ValueError:
                continue
            if 2400 < fr < 5900:
                ch = freq_to_chan(fr)
                if ch and ch not in chans:
                    chans.append(ch)
    return chans


def wireless_ifaces():
    """Wireless interfaces: nl80211 ones (phy80211) and wireless-extensions-only ones."""
    out = {}
    for d in glob.glob("/sys/class/net/*"):
        iface = os.path.basename(d)
        has_phy = os.path.exists(d + "/phy80211")
        if not (has_phy or os.path.isdir(d + "/wireless")):
            continue
        dev = os.path.realpath(d + "/device")
        drv = os.path.basename(os.path.realpath(d + "/device/driver"))
        if not drv and os.path.exists(d + "/device/../driver"):
            drv = os.path.basename(os.path.realpath(d + "/device/../driver"))
        out[iface] = {"usb": "/usb" in dev, "driver": drv or "?",
                      "phy": read(d + "/phy80211/name") if has_phy else ""}
    return out


def iface_channels(iface, phy):
    chans = phy_channels(phy) if phy else []
    if not chans:
        chans = wext_channels(iface)
    if not chans:
        chans = list(DEFAULT_CHANS)
    return chans


class Adapter:
    def __init__(self, iface, info, state):
        self.iface = iface
        self.driver = info["driver"]
        self.phy = info["phy"]
        self.state = state
        self.chans_all = iface_channels(iface, self.phy)
        self.has5 = any(c > 14 for c in self.chans_all)
        self.assigned = []
        self.cur = 0
        self.pkts = 0
        self.rate = 0.0
        self._last_cnt = (now(), 0)
        self.status = "init"
        self.orig_type = iface_type(iface)
        self.nm = False
        self.thread = None
        self.dead = False
        self.lock = threading.Lock()
        self.cap_iface = iface
        self.made_vif = None
        self.error = ""
        self.bad_chans = set()

    # -- mode
    def _try(self, *cmds):
        out = ""
        for c in cmds:
            rc, o = sh(c)
            if rc != 0:
                out = o.strip().splitlines()[-1] if o.strip() else "rc=%d" % rc
                return False, out
        return True, ""

    def to_monitor(self):
        """Try every known way to get a monitor-mode interface on this adapter."""
        i = self.iface
        if shutil.which("rfkill"):
            sh(["rfkill", "unblock", "wifi"])
        if shutil.which("nmcli"):
            rc, _ = sh(["nmcli", "dev", "set", i, "managed", "no"])
            self.nm = rc == 0
        # stop any wpa_supplicant bound to just this iface (others untouched)
        if shutil.which("wpa_cli"):
            sh(["wpa_cli", "-i", i, "terminate"], timeout=3)
        sh(["iw", "dev", i, "disconnect"], timeout=3)
        errs = []
        # 1) standard nl80211
        ok, e = self._try(["ip", "link", "set", i, "down"],
                          ["iw", "dev", i, "set", "type", "monitor"],
                          ["ip", "link", "set", i, "up"])
        if ok and iface_type(i) == "monitor":
            self.cap_iface = i
            return True
        errs.append("iw: " + e)
        # 2) wireless-extensions (some Realtek out-of-tree drivers)
        if shutil.which("iwconfig"):
            ok, e = self._try(["ip", "link", "set", i, "down"],
                              ["iwconfig", i, "mode", "monitor"],
                              ["ip", "link", "set", i, "up"])
            if ok and iface_type(i) == "monitor":
                self.cap_iface = i
                return True
            errs.append("iwconfig: " + e)
        else:
            errs.append("iwconfig not installed (sudo apt install wireless-tools)")
        # 3) extra monitor vif on the same phy (ath9k_htc, mt76, rt2800usb)
        if not self.phy:
            self.status = "FAILED"
            self.error = " | ".join(errs) + " | driver has no nl80211 phy (rebuild with CONFIG_IOCTL_CFG80211=y)"
            return False
        mon = (i + "mon")[:15]
        sh(["iw", "dev", mon, "del"])
        ok, e = self._try(["iw", "phy", self.phy, "interface", "add", mon, "type", "monitor"],
                          ["ip", "link", "set", i, "down"],
                          ["ip", "link", "set", mon, "up"])
        if ok:
            self.cap_iface = mon
            self.made_vif = mon
            return True
        sh(["iw", "dev", mon, "del"])
        sh(["ip", "link", "set", i, "up"])
        errs.append("vif: " + e)
        self.status = "FAILED"
        self.error = " | ".join(errs)
        return False

    def restore(self):
        if self.made_vif:
            sh(["iw", "dev", self.made_vif, "del"])
        if not os.path.exists("/sys/class/net/%s" % self.iface):
            return
        if not self.made_vif:
            sh(["ip", "link", "set", self.iface, "down"])
            sh(["iw", "dev", self.iface, "set", "type",
                self.orig_type if self.orig_type != "monitor" else "managed"])
        sh(["ip", "link", "set", self.iface, "up"])
        if self.nm:
            sh(["nmcli", "dev", "set", self.iface, "managed", "yes"])

    def set_chan(self, ch):
        rc, out = sh(["iw", "dev", self.cap_iface, "set", "channel", str(ch)], timeout=3)
        if rc != 0 and shutil.which("iwconfig"):
            rc, out = sh(["iwconfig", self.cap_iface, "channel", str(ch)], timeout=3)
        if rc == 0:
            self.cur = ch
        else:
            self.bad_chans.add(ch)
        return rc == 0

    # -- capture
    def start(self):
        if not self.chans_all:
            self.status = "FAILED"
            self.error = "driver reports no usable channels (check: iw phy %s info)" % self.phy
            self.dead = True
            return
        if not self.to_monitor():
            self.dead = True
            return
        self.status = "capturing"
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        try:
            s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_ALL))
            s.bind((self.cap_iface, 0))
            s.settimeout(0.1)
        except OSError as e:
            self.status = "FAILED"
            self.error = "socket: %s" % e.strerror
            self.dead = True
            return
        idx, next_hop, last_set = 0, 0.0, None
        while not STOP.is_set() and not self.dead:
            t = now()
            with self.lock:
                chans = [c for c in self.assigned if c not in self.bad_chans] or list(self.assigned)
            if chans and t >= next_hop:
                idx %= len(chans)
                ch = chans[idx]
                if len(chans) > 1 or ch != last_set:
                    self.set_chan(ch)
                    last_set = ch
                idx += 1
                next_hop = t + self.state.dwell
            try:
                pkt = s.recv(8192)
            except socket.timeout:
                continue
            except OSError:
                self.status = "gone"
                self.dead = True
                break
            self.pkts += 1
            try:
                fr = parse_frame(pkt)
            except (struct.error, IndexError):
                fr = None
            if fr:
                self.state.ingest(fr, pkt, self.iface)
        s.close()

    def tick_rate(self):
        t, c = self._last_cnt
        dt = now() - t
        if dt >= 1:
            self.rate = (self.pkts - c) / dt
            self._last_cnt = (now(), self.pkts)


def assign_channels(adapters):
    """Balance channels over adapters. 2.4 GHz prefers adapters without 5 GHz."""
    live = [a for a in adapters if not a.dead]
    if not live:
        return
    load = {a.iface: [] for a in live}
    all_ch = sorted({c for a in live for c in a.chans_all})
    order = [c for c in PRIORITY_24 if c in all_ch] + [c for c in all_ch if c not in PRIORITY_24]
    for ch in order:
        cands = [a for a in live if ch in a.chans_all]
        if not cands:
            continue
        def key(a):
            return ((a.has5 and ch <= 14 and any(not b.has5 for b in cands)), len(load[a.iface]))
        best = min(cands, key=key)
        load[best.iface].append(ch)
    for a in live:
        with a.lock:
            a.assigned = sorted(load[a.iface], key=lambda c: (c not in PRIORITY_24, c))


# ------------------------------------------------------------------ GPS

class GPS:
    def __init__(self, dev=None):
        self.dev = dev
        self.fix = None  # (lat, lon, alt, acc)
        self.source = "none"
        self.t = 0.0

    def get(self):
        if self.fix and now() - self.t < 10:
            return self.fix
        return None

    def run(self):
        while not STOP.is_set():
            if not self._gpsd():
                devs = [self.dev] if self.dev else sorted(glob.glob("/dev/ttyACM*") + glob.glob("/dev/ttyUSB*"))
                for d in devs:
                    if STOP.is_set():
                        break
                    self._nmea(d)
            STOP.wait(10)

    def _gpsd(self):
        try:
            s = socket.create_connection(("127.0.0.1", 2947), timeout=2)
        except OSError:
            return False
        self.source = "gpsd"
        s.sendall(b'?WATCH={"enable":true,"json":true}\n')
        s.settimeout(5)
        buf = b""
        try:
            while not STOP.is_set():
                d = s.recv(4096)
                if not d:
                    break
                buf += d
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    try:
                        m = json.loads(line)
                    except ValueError:
                        continue
                    if m.get("class") == "TPV" and m.get("mode", 0) >= 2 and "lat" in m:
                        self.fix = (m["lat"], m["lon"], m.get("alt", 0.0), m.get("eph", m.get("epx", 0.0)) or 0.0)
                        self.t = now()
        except OSError:
            pass
        s.close()
        self.source = "none"
        return True

    def _nmea(self, dev):
        try:
            fd = os.open(dev, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
        except OSError:
            return
        try:
            a = termios.tcgetattr(fd)
            a[4] = a[5] = termios.B9600
            a[3] &= ~(termios.ICANON | termios.ECHO)
            termios.tcsetattr(fd, termios.TCSANOW, a)
        except termios.error:
            pass
        buf, seen, start = b"", False, now()
        try:
            while not STOP.is_set():
                try:
                    d = os.read(fd, 1024)
                except BlockingIOError:
                    d = b""
                except OSError:
                    break
                if not d:
                    if not seen and now() - start > 5:
                        break
                    time.sleep(0.2)
                    continue
                buf += d
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    line = line.strip().decode("ascii", "ignore")
                    if line.startswith("$") and line[3:6] in ("GGA", "RMC"):
                        seen = True
                        self.source = "nmea " + os.path.basename(dev)
                        self._sentence(line)
                if len(buf) > 4096:
                    buf = b""
        finally:
            os.close(fd)
            self.source = "none"

    def _sentence(self, line):
        p = line.split("*")[0].split(",")

        def coord(v, h):
            if not v:
                return None
            dot = v.index(".")
            deg = float(v[:dot - 2]) + float(v[dot - 2:]) / 60
            return -deg if h in ("S", "W") else deg
        try:
            if p[0][3:] == "GGA" and len(p) > 9 and p[6] not in ("", "0"):
                lat, lon = coord(p[2], p[3]), coord(p[4], p[5])
                hdop = float(p[8] or 0)
                self.fix = (lat, lon, float(p[9] or 0), hdop * 5)
                self.t = now()
            elif p[0][3:] == "RMC" and len(p) > 6 and p[2] == "A":
                lat, lon = coord(p[3], p[4]), coord(p[5], p[6])
                alt, acc = (self.fix[2], self.fix[3]) if self.fix else (0.0, 0.0)
                self.fix = (lat, lon, alt, acc)
                self.t = now()
        except (ValueError, IndexError):
            pass


# ------------------------------------------------------------------ state / output

class State:
    def __init__(self, outdir, gps, dwell):
        self.gps = gps
        self.dwell = dwell
        self.aps = {}      # bssid -> dict
        self.clients = {}  # mac -> dict
        self.probes = {}   # (mac, ssid) -> dict
        self.dirty_aps, self.dirty_cl, self.dirty_pr = set(), set(), set()
        self.wigle_done = {}  # bssid -> had_fix
        self.pcap_seen = set()
        self.frames = 0
        self.start = now()
        os.makedirs(outdir, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        base = os.path.join(outdir, "sward-" + stamp)
        self.csv_path, self.pcap_path = base + ".wigle.csv", base + ".pcap"
        self.db_path = os.path.join(outdir, "sward.db")
        self.csv = open(self.csv_path, "w", buffering=1)
        self.csv.write("WigleWifi-1.4,appRelease=%s-%s,model=SharkDeck,release=1,device=SharkDeck,"
                       "display=curses,board=H618,brand=SharkDeck\n" % (NAME, VERSION))
        self.csv.write("MAC,SSID,AuthMode,FirstSeen,Channel,RSSI,CurrentLatitude,CurrentLongitude,"
                       "AltitudeMeters,AccuracyMeters,Type\n")
        self.pcap = open(self.pcap_path, "wb")
        self.pcap.write(struct.pack("<IHHiIII", 0xA1B2C3D4, 2, 4, 0, 0, 65535, 127))
        self.db = sqlite3.connect(self.db_path, check_same_thread=False)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS aps(bssid TEXT PRIMARY KEY, ssid TEXT, auth TEXT, chan INT,
                best_rssi INT, lat REAL, lon REAL, first_seen REAL, last_seen REAL, sightings INT);
            CREATE TABLE IF NOT EXISTS clients(mac TEXT PRIMARY KEY, bssid TEXT, best_rssi INT,
                first_seen REAL, last_seen REAL);
            CREATE TABLE IF NOT EXISTS probes(mac TEXT, ssid TEXT, first_seen REAL, last_seen REAL,
                count INT, PRIMARY KEY(mac, ssid));
        """)
        self.db.commit()

    def _pcap_write(self, pkt):
        t = now()
        self.pcap.write(struct.pack("<IIII", int(t), int((t % 1) * 1e6), len(pkt), len(pkt)))
        self.pcap.write(pkt)

    def ingest(self, fr, pkt, iface):
        t = now()
        rssi = fr["rssi"] if fr["rssi"] is not None else -100
        with LOCK:
            self.frames += 1
            k = fr["kind"]
            if k == "ap":
                b = fr["bssid"]
                ap = self.aps.get(b)
                if ap is None:
                    ap = self.aps[b] = {"bssid": b, "ssid": fr["ssid"], "auth": fr["auth"],
                                        "enc": short_enc(fr["auth"]), "chan": fr["chan"],
                                        "rssi": rssi, "best": rssi, "first": t, "last": t,
                                        "n": 0, "iface": iface, "clients": 0, "lat": None, "lon": None}
                if fr["ssid"] and not ap["ssid"]:
                    ap["ssid"] = fr["ssid"]
                ap.update(rssi=rssi, last=t, iface=iface, n=ap["n"] + 1)
                if fr["chan"]:
                    ap["chan"] = fr["chan"]
                fix = self.gps.get()
                if rssi >= ap["best"] or (fix and ap["lat"] is None):
                    ap["best"] = max(rssi, ap["best"])
                    if fix:
                        ap["lat"], ap["lon"] = fix[0], fix[1]
                self.dirty_aps.add(b)
                had = self.wigle_done.get(b)
                if had is None or (fix and not had):
                    self.wigle_done[b] = bool(fix)
                    self._wigle_row(ap, fix)
                key = (b, fr["ssid"])
                if key not in self.pcap_seen:
                    self.pcap_seen.add(key)
                    self._pcap_write(pkt)
            elif k == "probe":
                c = fr["client"]
                self._client(c, None, rssi, t)
                if fr["ssid"]:
                    pk = (c, fr["ssid"])
                    p = self.probes.get(pk)
                    if p is None:
                        p = self.probes[pk] = {"mac": c, "ssid": fr["ssid"], "first": t, "n": 0}
                        self._pcap_write(pkt)
                    p["last"] = t
                    p["n"] += 1
                    self.dirty_pr.add(pk)
            elif k == "data":
                self._client(fr["client"], fr["bssid"], rssi, t)

    def _client(self, c, bssid, rssi, t):
        if c in self.aps:
            return
        cl = self.clients.get(c)
        if cl is None:
            cl = self.clients[c] = {"mac": c, "bssid": None, "rssi": rssi, "best": rssi,
                                    "first": t, "last": t}
        if bssid and cl["bssid"] != bssid:
            if cl["bssid"] in self.aps:
                self.aps[cl["bssid"]]["clients"] -= 1
            cl["bssid"] = bssid
            if bssid in self.aps:
                self.aps[bssid]["clients"] += 1
        cl.update(rssi=rssi, last=t, best=max(cl["best"], rssi))
        self.dirty_cl.add(c)

    def _wigle_row(self, ap, fix):
        lat, lon, alt, acc = fix if fix else ("", "", "", "")
        ssid = ap["ssid"].replace('"', "'")
        self.csv.write('%s,"%s",%s,%s,%d,%d,%s,%s,%s,%s,WIFI\n' % (
            ap["bssid"], ssid, ap["auth"], ts(ap["first"]), ap["chan"], ap["rssi"], lat, lon, alt, acc))

    def flush(self):
        with LOCK:
            aps = [self.aps[b] for b in self.dirty_aps]
            cls = [self.clients[c] for c in self.dirty_cl]
            prs = [self.probes[p] for p in self.dirty_pr]
            self.dirty_aps.clear()
            self.dirty_cl.clear()
            self.dirty_pr.clear()
            self.pcap.flush()
        cur = self.db.cursor()
        cur.executemany("""INSERT INTO aps VALUES(?,?,?,?,?,?,?,?,?,1)
            ON CONFLICT(bssid) DO UPDATE SET
              ssid=CASE WHEN excluded.ssid<>'' THEN excluded.ssid ELSE ssid END,
              auth=excluded.auth, chan=excluded.chan,
              lat=CASE WHEN excluded.best_rssi>=best_rssi AND excluded.lat IS NOT NULL THEN excluded.lat ELSE lat END,
              lon=CASE WHEN excluded.best_rssi>=best_rssi AND excluded.lon IS NOT NULL THEN excluded.lon ELSE lon END,
              best_rssi=max(best_rssi, excluded.best_rssi), last_seen=excluded.last_seen,
              sightings=sightings+1""",
                        [(a["bssid"], a["ssid"], a["auth"], a["chan"], a["best"], a["lat"], a["lon"],
                          a["first"], a["last"]) for a in aps])
        cur.executemany("""INSERT INTO clients VALUES(?,?,?,?,?)
            ON CONFLICT(mac) DO UPDATE SET bssid=coalesce(excluded.bssid, bssid),
              best_rssi=max(best_rssi, excluded.best_rssi), last_seen=excluded.last_seen""",
                        [(c["mac"], c["bssid"], c["best"], c["first"], c["last"]) for c in cls])
        cur.executemany("""INSERT INTO probes VALUES(?,?,?,?,?)
            ON CONFLICT(mac, ssid) DO UPDATE SET last_seen=excluded.last_seen, count=count+excluded.count""",
                        [(p["mac"], p["ssid"], p["first"], p["last"], p["n"]) for p in prs])
        self.db.commit()
        with LOCK:
            for p in prs:
                p["n"] = 0

    def close(self):
        try:
            self.flush()
        except sqlite3.Error:
            pass
        for f in (self.csv, self.pcap):
            try:
                f.close()
            except OSError:
                pass
        self.db.close()


# ------------------------------------------------------------------ USB / doctor

# Known USB Wi-Fi IDs -> (chip, kernel driver, how to get it)
USB_WIFI = {
    "0cf3:9271": ("Atheros AR9271", "ath9k_htc", "sudo apt install firmware-atheros"),
    "0cf3:7015": ("Atheros AR7010", "ath9k_htc", "sudo apt install firmware-atheros"),
    "148f:3070": ("Ralink RT3070", "rt2800usb", "sudo apt install firmware-misc-nonfree"),
    "148f:3072": ("Ralink RT3072", "rt2800usb", "sudo apt install firmware-misc-nonfree"),
    "148f:5370": ("Ralink RT5370", "rt2800usb", "sudo apt install firmware-misc-nonfree"),
    "148f:5372": ("Ralink RT5372", "rt2800usb", "sudo apt install firmware-misc-nonfree"),
    "148f:7601": ("MediaTek MT7601U", "mt7601u", "sudo apt install firmware-misc-nonfree"),
    "0e8d:7610": ("MediaTek MT7610U", "mt76x0u", "sudo apt install firmware-misc-nonfree"),
    "0e8d:7612": ("MediaTek MT7612U", "mt76x2u", "sudo apt install firmware-misc-nonfree"),
    "0e8d:7961": ("MediaTek MT7921AU", "mt7921u", "needs kernel 5.18+ and firmware-misc-nonfree"),
    "0bda:8812": ("Realtek RTL8812AU", "88XXau", "build https://github.com/aircrack-ng/rtl8812au"),
    "0bda:881a": ("Realtek RTL8812AU", "88XXau", "build https://github.com/aircrack-ng/rtl8812au"),
    "0bda:8813": ("Realtek RTL8814AU", "8814au", "build https://github.com/morrownr/8814au"),
    "0bda:a811": ("Realtek RTL8811AU", "88XXau", "build https://github.com/aircrack-ng/rtl8812au"),
    "0bda:0811": ("Realtek RTL8811AU", "88XXau", "build https://github.com/aircrack-ng/rtl8812au"),
    "2357:0101": ("TP-Link T4U (RTL8812AU)", "88XXau", "build https://github.com/aircrack-ng/rtl8812au"),
    "2357:0103": ("TP-Link T4UH (RTL8812AU)", "88XXau", "build https://github.com/aircrack-ng/rtl8812au"),
    "2357:010d": ("TP-Link T4U v3 (RTL8812AU)", "88XXau", "build https://github.com/aircrack-ng/rtl8812au"),
    "0bda:8179": ("Realtek RTL8188EUS", "r8188eu/rtl8xxxu", "in-kernel; monitor mode is weak on this chip"),
    "0bda:8176": ("Realtek RTL8188CUS", "rtl8xxxu", "in-kernel"),
    "0bda:8178": ("Realtek RTL8192CU", "rtl8xxxu", "in-kernel"),
    "0bda:c811": ("Realtek RTL8821CU", "8821cu", "build https://github.com/morrownr/8821cu-20210916"),
    "0bda:b812": ("Realtek RTL88x2BU", "88x2bu", "build https://github.com/morrownr/88x2bu-20210702"),
}


def usb_wifi_devices():
    """List (id, chip, bound_driver or None, has_netdev, hint) for known USB Wi-Fi sticks."""
    out = []
    for d in glob.glob("/sys/bus/usb/devices/*"):
        vid, pid = read(d + "/idVendor"), read(d + "/idProduct")
        if not vid:
            continue
        uid = "%s:%s" % (vid.lower(), pid.lower())
        if uid not in USB_WIFI:
            continue
        chip, drv, hint = USB_WIFI[uid]
        bound, net = None, False
        for intf in glob.glob(d + "/" + os.path.basename(d) + ":*"):
            if os.path.exists(intf + "/driver"):
                bound = os.path.basename(os.path.realpath(intf + "/driver"))
            if glob.glob(intf + "/net/*") or glob.glob(intf + "/ieee80211/*"):
                net = True
        out.append((uid, chip, bound, net, drv, hint))
    return out


def no_driver_lines():
    lines = []
    for uid, chip, bound, net, drv, hint in usb_wifi_devices():
        if not net:
            lines.append("%s (%s) is plugged in but has %s — %s" % (
                chip, uid, "no driver loaded" if not bound else "no Wi-Fi interface (firmware?)", hint))
    return lines


def doctor():
    print("sWarD doctor\n============\n")
    for tool in ("iw", "ip", "iwconfig", "nmcli", "rfkill", "lsusb"):
        print("  %-9s %s" % (tool, shutil.which(tool) or "missing"))
    print("\nUSB Wi-Fi sticks:")
    devs = usb_wifi_devices()
    if not devs:
        print("  none recognised. All USB devices:")
        rc, out = sh(["lsusb"]) if shutil.which("lsusb") else (1, "")
        print("  " + (out.strip().replace("\n", "\n  ") if rc == 0 else "(install usbutils for lsusb)"))
    for uid, chip, bound, net, drv, hint in devs:
        ok = net
        print("  [%s] %-26s %s  driver=%s  interface=%s" % ("OK" if ok else "!!", chip, uid,
                                                           bound or "NONE", "yes" if net else "NO"))
        if not ok:
            print("        fix: " + hint)
    print("\nWireless interfaces:")
    for iface, info in sorted(wireless_ifaces().items()):
        chans = iface_channels(iface, info["phy"])
        print("  %-10s %-6s %-14s %-4s type=%-8s up=%s  channels=%d" % (
            iface, info["phy"], info["driver"], "USB" if info["usb"] else "int", iface_type(iface),
            read("/sys/class/net/%s/operstate" % iface), len(chans)))
        if not info["phy"]:
            print("             API: wireless-extensions only (no nl80211); sWarD will use iwconfig")
            continue
        rc, out = sh(["iw", "phy", info["phy"], "info"])
        modes = out.split("Supported interface modes:")[1].split("\n\t\tBand")[0] if "Supported interface modes:" in out else ""
        print("             monitor mode supported: %s" % ("yes" if "monitor" in modes else
                                                         "NOT reported by driver" if modes else "unknown"))
    if shutil.which("rfkill"):
        _, out = sh(["rfkill", "list"])
        if "blocked: yes" in out:
            print("\n!! A radio is blocked:  sudo rfkill unblock all\n" + out)
    rc, out = sh(["dmesg"])
    if rc == 0:
        hits = [l for l in out.splitlines() if any(k in l.lower() for k in
                ("firmware", "ath9k", "rt2800", "mt76", "rtl8", "88xxau", "usb disconnect", "over-current"))]
        if hits:
            print("\nRecent kernel messages (look for 'failed' / 'firmware'):")
            for l in hits[-15:]:
                print("  " + l)
    print("\nTips:\n  * Four adapters can draw more power than the board's USB ports give. If sticks\n"
          "    disconnect or show 'over-current', use a powered USB hub.\n"
          "  * After installing firmware or a driver: unplug and replug the stick.\n"
          "  * Paste this whole output to get help.")


# ------------------------------------------------------------------ manager

class Manager:
    def __init__(self, args, state):
        self.args = args
        self.state = state
        self.adapters = {}
        self.skipped = {}
        self.no_driver = []

    def eligible(self, iface, info):
        if iface in self.args.exclude:
            return False, "excluded"
        if iface in self.args.include:
            return True, ""
        if not info["usb"]:
            return False, "onboard (kept)"
        return True, ""

    def scan(self):
        found = wireless_ifaces()
        changed = False
        ours = {a.made_vif for a in self.adapters.values() if a.made_vif}
        for iface, info in found.items():
            if iface in self.adapters or iface in ours:
                continue
            ok, why = self.eligible(iface, info)
            if not ok:
                self.skipped[iface] = "%s %s" % (info["driver"], why)
                continue
            a = Adapter(iface, info, self.state)
            self.adapters[iface] = a
            a.start()
            changed = True
        for iface, a in list(self.adapters.items()):
            if iface not in found:
                a.dead = True
                a.status = "unplugged"
                del self.adapters[iface]
                changed = True
            elif a.dead and a.status == "gone":
                changed = True
        self.no_driver = no_driver_lines()
        if changed:
            assign_channels(self.adapters.values())

    def restore_all(self):
        STOP.set()
        for a in self.adapters.values():
            if a.thread:
                a.thread.join(timeout=1)
        for a in self.adapters.values():
            if a.cap_iface != a.iface or a.status != "FAILED":
                a.restore()


# ------------------------------------------------------------------ UI

VIEWS = ["Networks", "Devices", "Searches"]
SORTS = {"Networks": ["signal", "last", "name", "chan", "devices"],
         "Devices": ["signal", "last", "mac"],
         "Searches": ["last", "name", "count"]}
SORT_KEY = {"signal": "rssi", "last": "last", "name": "ssid", "chan": "chan",
            "devices": "clients", "mac": "mac", "count": "count"}
FRIENDLY = {"ath9k_htc": "Atheros AR9271", "rt2800usb": "Ralink RT3070/5370",
            "mt76x2u": "MediaTek MT7612U", "mt76x0u": "MediaTek MT7610U",
            "mt7601u": "MediaTek MT7601U", "mt7921u": "MediaTek MT7921U",
            "rtl88XXau": "Realtek 88xxAU", "88XXau": "Realtek 88xxAU",
            "rtl8812au": "Realtek RTL8812AU", "8812au": "Realtek RTL8812AU",
            "rtl8814au": "Realtek RTL8814AU", "8814au": "Realtek RTL8814AU",
            "rtl8xxxu": "Realtek RTL8xxxU", "r8188eu": "Realtek RTL8188EU",
            "rtl8188eu": "Realtek RTL8188EU", "rtl8821cu": "Realtek RTL8821CU",
            "rtw88_8822bu": "Realtek RTL8822BU", "rtw88_8821cu": "Realtek RTL8821CU",
            "rtw88_8812au": "Realtek RTL8812AU", "rtw88_8814au": "Realtek RTL8814AU",
            "rtl88x2bu": "Realtek RTL88x2BU", "88x2bu": "Realtek RTL88x2BU",
            "rtw88_8822bu": "Realtek RTL88x2BU", "rtw_8822bu": "Realtek RTL88x2BU"}

C_TITLE, C_GOOD, C_MID, C_BAD, C_PURPLE, C_DIM, C_SEL, C_KEY = range(1, 9)


def bars(r):
    if r >= -55:
        return "████"
    if r >= -67:
        return "███░"
    if r >= -75:
        return "██░░"
    if r >= -85:
        return "█░░░"
    return "░░░░"


class UI:
    def __init__(self, scr, mgr, state):
        self.scr, self.mgr, self.state = scr, mgr, state
        self.view = 0
        self.sort = {v: 0 for v in VIEWS}
        self.filter = ""
        self.top = 0
        self.sel = 0
        self.show_adapters = True
        curses.curs_set(0)
        scr.nodelay(True)
        scr.keypad(True)
        curses.start_color()
        try:
            curses.use_default_colors()
            bg = -1
        except curses.error:
            bg = curses.COLOR_BLACK
        pairs = {C_TITLE: (curses.COLOR_BLACK, curses.COLOR_CYAN),
                 C_GOOD: (curses.COLOR_GREEN, bg), C_MID: (curses.COLOR_YELLOW, bg),
                 C_BAD: (curses.COLOR_RED, bg), C_PURPLE: (curses.COLOR_MAGENTA, bg),
                 C_DIM: (curses.COLOR_WHITE, bg), C_SEL: (curses.COLOR_BLACK, curses.COLOR_WHITE),
                 C_KEY: (curses.COLOR_BLACK, curses.COLOR_YELLOW)}
        for k, (fg, b) in pairs.items():
            curses.init_pair(k, fg, b)

    def c(self, n, bold=True):
        return curses.color_pair(n) | (curses.A_BOLD if bold else 0)

    def sig_attr(self, r):
        return self.c(C_GOOD if r >= -67 else C_MID if r >= -80 else C_BAD)

    def enc_attr(self, e):
        if e == "OPEN":
            return self.c(C_BAD)
        if e == "WEP" or e == "WPA":
            return self.c(C_MID)
        if e.startswith("WPA3") or e == "OWE":
            return self.c(C_PURPLE)
        return self.c(C_GOOD)

    def put(self, y, x, s, attr=0):
        h, w = self.scr.getmaxyx()
        if 0 <= y < h and 0 <= x < w - 1:
            try:
                self.scr.addnstr(y, x, s, w - x - 1, attr)
            except curses.error:
                pass

    def fill(self, y, attr):
        _, w = self.scr.getmaxyx()
        self.put(y, 0, " " * (w - 1), attr)

    def rows(self):
        v = VIEWS[self.view]
        label = SORTS[v][self.sort[v]]
        key = SORT_KEY[label]
        f = self.filter.lower()
        with LOCK:
            if v == "Networks":
                items = [dict(a) for a in self.state.aps.values()]
            elif v == "Devices":
                items = [dict(c) for c in self.state.clients.values()]
                for c in items:
                    ap = self.state.aps.get(c["bssid"] or "")
                    c["ssid"] = ap["ssid"] if ap else ""
            else:
                items = [dict(p) for p in self.state.probes.values()]
                cnt = {}
                for p in items:
                    cnt[p["ssid"]] = cnt.get(p["ssid"], 0) + 1
                for p in items:
                    p["count"] = cnt[p["ssid"]]
        if f:
            items = [i for i in items if f in " ".join(str(i.get(k, "")) for k in
                                                       ("ssid", "bssid", "mac", "enc")).lower()]
        rev = key in ("rssi", "last", "clients", "count")
        items.sort(key=lambda i: (i.get(key) if i.get(key) is not None else ""), reverse=rev)
        return v, label, items

    def draw_header(self):
        st = self.state
        el = int(now() - st.start)
        with LOCK:
            na, nc, np_ = len(st.aps), len(st.clients), len(st.probes)
        self.fill(0, self.c(C_TITLE))
        self.put(0, 1, " %s " % NAME, self.c(C_TITLE) | curses.A_REVERSE)
        self.put(0, len(NAME) + 4, "Networks: %d   Devices: %d   Searches: %d   Time: %02d:%02d:%02d" % (
            na, nc, np_, el // 3600, el // 60 % 60, el % 60), self.c(C_TITLE))
        fix = st.gps.get()
        if fix:
            gps, ga = "GPS: %.5f, %.5f" % fix[:2], self.c(C_GOOD)
        elif st.gps.source != "none":
            gps, ga = "GPS: waiting for fix (%s)" % st.gps.source, self.c(C_MID)
        else:
            gps, ga = "GPS: not connected (optional)", self.c(C_DIM, False)
        self.put(1, 1, gps, ga)
        return 3

    def draw_adapters(self, y):
        ads = list(self.mgr.adapters.values())
        self.put(y, 1, "ANTENNAS", curses.A_BOLD | curses.A_UNDERLINE)
        y += 1
        if not ads:
            self.put(y, 3, "No USB Wi-Fi adapter found yet. Plug one in, or run:  sudo python3 sWarD.py --doctor",
                     self.c(C_MID))
            y += 1
        for a in ads:
            a.tick_rate()
            name = FRIENDLY.get(a.driver, a.driver)
            band = "2.4 + 5 GHz" if a.has5 else "2.4 GHz"
            if a.status == "capturing":
                dot, da = "●", self.c(C_GOOD)
                info = "listening on ch %-3s  %4.0f packets/s" % (a.cur or "-", a.rate)
                if a.rate == 0 and a.pkts == 0 and now() - self.state.start > 10:
                    dot, da = "●", self.c(C_MID)
                    info += "   (no packets yet)"
            else:
                dot, da = "●", self.c(C_BAD)
                info = a.status
            self.put(y, 3, dot, da)
            self.put(y, 5, "%-9s" % a.cap_iface, curses.A_BOLD)
            self.put(y, 15, "%-20s %-12s" % (name[:20], band))
            self.put(y, 49, info, da)
            y += 1
            if a.status == "FAILED" and a.error:
                self.put(y, 7, "why: " + a.error, self.c(C_BAD, False))
                y += 1
                self.put(y, 7, "fix: run  sudo python3 sWarD.py --doctor", self.c(C_MID, False))
                y += 1
        for iface, why in self.mgr.skipped.items():
            if iface not in self.mgr.adapters:
                self.put(y, 3, "○", self.c(C_DIM, False))
                self.put(y, 5, "%-9s %s" % (iface, why), self.c(C_DIM, False))
                y += 1
        for line in self.mgr.no_driver:
            self.put(y, 3, "!", self.c(C_BAD))
            self.put(y, 5, line, self.c(C_BAD, False))
            y += 1
        return y + 1

    def draw(self):
        s = self.scr
        s.erase()
        h, w = s.getmaxyx()
        y = self.draw_header()
        if self.show_adapters:
            y = self.draw_adapters(y)
        v, label, items = self.rows()
        # tabs
        x = 1
        for i, n in enumerate(VIEWS):
            t = " %s " % n
            self.put(y, x, t, self.c(C_SEL) if i == self.view else self.c(C_DIM, False))
            x += len(t) + 1
        self.put(y, x + 2, "sorted by %s%s" % (label, ("   filter: " + self.filter) if self.filter else ""),
                 self.c(C_MID, False))
        y += 2
        sw = max(12, min(32, w - 62))
        if v == "Networks":
            hdr = "%-*s  %-11s %3s  %-8s %3s  %-17s %s" % (sw, "NAME", "SIGNAL", "CH", "SECURITY", "DEV", "MAC (BSSID)", "SEEN")
        elif v == "Devices":
            hdr = "%-17s  %-11s  %-*s  %s" % ("DEVICE MAC", "SIGNAL", sw, "CONNECTED TO", "SEEN")
        else:
            hdr = "%-17s  %-*s  %8s  %s" % ("DEVICE MAC", sw, "LOOKING FOR NETWORK", "DEVICES", "SEEN")
        self.put(y, 1, hdr, curses.A_BOLD | curses.A_UNDERLINE)
        y += 1
        space = max(1, h - y - 2)
        n = len(items)
        self.sel = max(0, min(self.sel, n - 1))
        if self.sel < self.top:
            self.top = self.sel
        elif self.sel >= self.top + space:
            self.top = self.sel - space + 1
        if not items:
            self.put(y + 1, 3, "Nothing yet — listening..." if not self.filter else "No matches for filter.",
                     self.c(C_DIM, False))
        for idx in range(self.top, min(n, self.top + space)):
            it = items[idx]
            ago = int(now() - it["last"])
            seen = "now" if ago < 3 else ("%ds ago" % ago if ago < 60 else "%dm ago" % (ago // 60))
            selected = idx == self.sel
            if selected:
                self.fill(y, self.c(C_SEL))
            if v == "Networks":
                name = it["ssid"] or "(hidden)"
                self.put(y, 1, "%-*s" % (sw, name[:sw]),
                         self.c(C_SEL) if selected else (curses.A_BOLD if it["ssid"] else self.c(C_DIM, False)))
                x = sw + 3
                self.put(y, x, "%s %4d" % (bars(it["rssi"]), it["rssi"]),
                         self.c(C_SEL) if selected else self.sig_attr(it["rssi"]))
                self.put(y, x + 12, "%3s" % it["chan"], self.c(C_SEL) if selected else 0)
                self.put(y, x + 17, "%-8s" % it["enc"], self.c(C_SEL) if selected else self.enc_attr(it["enc"]))
                self.put(y, x + 26, "%3d  %-17s %s" % (it["clients"], it["bssid"], seen),
                         self.c(C_SEL) if selected else 0)
            elif v == "Devices":
                self.put(y, 1, "%-17s" % it["mac"], self.c(C_SEL) if selected else curses.A_BOLD)
                self.put(y, 20, "%s %4d" % (bars(it["rssi"]), it["rssi"]),
                         self.c(C_SEL) if selected else self.sig_attr(it["rssi"]))
                conn = it["ssid"] or (it["bssid"] or "not connected")
                self.put(y, 33, "%-*s  %s" % (sw, conn[:sw], seen), self.c(C_SEL) if selected else 0)
            else:
                self.put(y, 1, "%-17s" % it["mac"], self.c(C_SEL) if selected else 0)
                self.put(y, 20, "%-*s" % (sw, it["ssid"][:sw]), self.c(C_SEL) if selected else self.c(C_PURPLE))
                self.put(y, 22 + sw, "%8d  %s" % (it["count"], seen), self.c(C_SEL) if selected else 0)
            y += 1
        if n > space:
            self.put(h - 2, w - 22, "%d-%d of %d" % (self.top + 1, min(n, self.top + space), n),
                     self.c(C_DIM, False))
        # footer
        self.fill(h - 1, self.c(C_DIM, False))
        x = 0
        for k, d in (("Tab", "view"), ("S", "sort"), ("/", "filter"), ("C", "clear"),
                     ("A", "antennas"), ("↑↓", "move"), ("Q", "quit")):
            self.put(h - 1, x, " %s " % k, self.c(C_KEY))
            x += len(k) + 2
            self.put(h - 1, x, " %s  " % d)
            x += len(d) + 3
        s.refresh()

    def prompt(self, label):
        h, w = self.scr.getmaxyx()
        curses.echo()
        curses.curs_set(1)
        self.scr.nodelay(False)
        self.fill(h - 1, self.c(C_KEY))
        self.put(h - 1, 0, label, self.c(C_KEY))
        try:
            txt = self.scr.getstr(h - 1, len(label), 40).decode("utf-8", "ignore")
        except curses.error:
            txt = ""
        curses.noecho()
        curses.curs_set(0)
        self.scr.nodelay(True)
        return txt

    def key(self, k):
        h, _ = self.scr.getmaxyx()
        v = VIEWS[self.view]
        if k in (ord("q"), ord("Q")):
            return False
        if k == 9:
            self.view = (self.view + 1) % len(VIEWS)
            self.top = self.sel = 0
        elif k == curses.KEY_BTAB:
            self.view = (self.view - 1) % len(VIEWS)
            self.top = self.sel = 0
        elif k in (ord("s"), ord("S")):
            self.sort[v] = (self.sort[v] + 1) % len(SORTS[v])
        elif k == ord("/"):
            self.filter = self.prompt(" Filter (name, MAC or security): ")
            self.top = self.sel = 0
        elif k in (ord("c"), ord("C")):
            self.filter = ""
        elif k in (ord("a"), ord("A")):
            self.show_adapters = not self.show_adapters
        elif k in (curses.KEY_DOWN, ord("j")):
            self.sel += 1
        elif k in (curses.KEY_UP, ord("k")):
            self.sel = max(0, self.sel - 1)
        elif k == curses.KEY_NPAGE:
            self.sel += h // 2
        elif k == curses.KEY_PPAGE:
            self.sel = max(0, self.sel - h // 2)
        elif k == curses.KEY_HOME:
            self.sel = 0
        return True


def main_loop(scr, mgr, state):
    ui = UI(scr, mgr, state)
    last_scan = last_flush = 0.0
    while not STOP.is_set():
        t = now()
        if t - last_scan > 2:
            mgr.scan()
            last_scan = t
        if t - last_flush > 3:
            state.flush()
            last_flush = t
        ui.draw()
        k = scr.getch()
        while k != -1:
            if not ui.key(k):
                return
            k = scr.getch()
        time.sleep(0.25)


# ------------------------------------------------------------------ entry

def list_adapters():
    for iface, info in sorted(wireless_ifaces().items()):
        chans = iface_channels(iface, info["phy"])
        bands = "2.4/5" if any(c > 14 for c in chans) else "2.4"
        print("%-10s %-6s %-14s %-4s %-6s type=%s  ch=%s" % (
            iface, info["phy"], info["driver"], "USB" if info["usb"] else "int", bands,
            iface_type(iface), ",".join(map(str, chans))))


def main():
    ap = argparse.ArgumentParser(prog="sward", description="Multi-adapter passive Wi-Fi wardriver")
    ap.add_argument("--out", default=os.path.expanduser("~/.sharkdeck/sward"))
    ap.add_argument("--dwell", type=float, default=DWELL, help="seconds per channel (default %.2f)" % DWELL)
    ap.add_argument("--gps", help="NMEA serial device, e.g. /dev/ttyACM0")
    ap.add_argument("--include", action="append", default=[], help="also use this (onboard) iface")
    ap.add_argument("--exclude", action="append", default=[], help="never touch this iface")
    ap.add_argument("--list", action="store_true", help="list adapters and exit")
    ap.add_argument("--doctor", action="store_true", help="diagnose adapters/drivers and exit")
    args = ap.parse_args()

    if args.doctor:
        doctor()
        return
    if not shutil.which("iw"):
        sys.exit("sWarD needs the 'iw' tool:  sudo apt install iw")
    if args.list:
        list_adapters()
        return
    if os.geteuid() != 0:
        sys.exit("sWarD needs root for monitor mode:  sudo python3 %s" % sys.argv[0])

    gps = GPS(args.gps)
    state = State(args.out, gps, max(0.1, args.dwell))
    mgr = Manager(args, state)
    threading.Thread(target=gps.run, daemon=True).start()

    def on_signal(signum, _frame):
        raise SystemExit(128 + signum)
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGHUP, on_signal)
    try:
        curses.wrapper(main_loop, mgr, state)
    except KeyboardInterrupt:
        pass
    finally:
        mgr.restore_all()
        state.close()
        with LOCK:
            print("%s: %d APs, %d clients, %d probes" % (NAME, len(state.aps), len(state.clients),
                                                         len(state.probes)))
        print("  %s\n  %s\n  %s" % (state.csv_path, state.pcap_path, state.db_path))


if __name__ == "__main__":
    main()
