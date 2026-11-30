#!/usr/bin/env python3
"""
radiovis2odr -- RadioVIS (ETSI TS 101 499) to ODR-PadEnc bridge.

Looks up a service on RadioDNS (ETSI TS 103 270) from its bearer details
(ECC/GCC, EId, SId, SCIdS for DAB; or PI and frequency for FM), connects to the
broadcaster's RadioVIS STOMP broker, and writes what it receives to the files
ODR-PadEnc reads:

  * RadioVIS image  ("SHOW <url>")  ->  the MOT slideshow slide (e.g. slide.jpg)
  * RadioVIS text   ("TEXT <text>") ->  the DLS text file      (e.g. INFO.dls)

Point ODR-PadEnc at them as usual, e.g.
    odr-padenc -d /root/dab/mot/P01/slide -t /root/dab/mot/P01/INFO.dls -o ...

Only the Python 3 standard library is needed. If Pillow is installed, slides are
converted to baseline JPEG, scaled to fit 320x240 and kept under the size limit
(otherwise the image is written exactly as downloaded).

Usage:
    ./radiovis2odr.py                     # use the SERVICES list below
    ./radiovis2odr.py --bearer dab --ecc ce1 --eid CE15 --sid C221 --scids 0 \\
        --slide /root/dab/mot/P01/slide/slide.jpg --dls /root/dab/mot/P01/INFO.dls
    ./radiovis2odr.py --lookup-only ...   # just show what RadioDNS returns
"""

# =============================================================================
#  SETTINGS -- edit these
# =============================================================================

# One entry per service. Each runs on its own thread with its own connection.
#
#   bearer   "dab" or "fm"
#   ecc      either the 3-hex-digit GCC as RadioDNS uses it (e.g. "ce1"), or just
#            the 2-hex-digit ECC (e.g. "e1"), in which case the country nibble is
#            taken from the first digit of the SId (DAB) or PI (FM).
#   DAB:     eid, sid, scids  (scids is usually 0)
#   FM:      pi, freq (MHz, e.g. 97.4)
#   slide    where the current slide is written (its folder is ODR-PadEnc's -d)
#   dls      where the current text is written (ODR-PadEnc's -t)
#   Optional per service:
#   stomp_host / stomp_port   skip the RadioDNS SRV lookup and use this broker
#   name                      label used in the log
SERVICES = [
    {
        "name": "R na Gaidheal",
        "bearer": "dab",
        "ecc": "ce1",
        "eid": "CE15",
        "sid": "C221",
        "scids": "0",
        "slide": "/root/dab/mot/P01/slide/slide.jpg",
        "dls": "/root/dab/mot/P01/INFO.dls",
    },
    # {
    #     "name": "Some FM station",
    #     "bearer": "fm",
    #     "ecc": "e1",
    #     "pi": "C201",
    #     "freq": 97.4,
    #     "slide": "/root/dab/mot/P02/slide/slide.jpg",
    #     "dls": "/root/dab/mot/P02/INFO.dls",
    # },
]

# Slides
CONVERT_SLIDES = True           # re-encode to JPEG with Pillow, if it is installed
SLIDE_MAX_SIZE = (320, 240)     # DAB slideshow "simple profile" size
SLIDE_MAX_BYTES = 50 * 1024     # ODR-PadEnc / receivers prefer <= 50 kB
DOWNLOAD_TIMEOUT = 15           # seconds
DOWNLOAD_MAX_BYTES = 5 * 1024 * 1024

# DLS text
DLS_MAX_CHARS = 128             # DLS limit; longer text is cut at a word boundary
DLS_STRIP_PREFIXES = []         # e.g. ["Now playing: "] to drop a fixed lead-in

# DNS: servers for CNAME/SRV lookups (empty = read /etc/resolv.conf).
DNS_SERVERS = []
DNS_FALLBACK_SERVERS = ["8.8.8.8", "1.1.1.1"]
DNS_OVER_HTTPS = "https://dns.google/resolve"   # used if UDP DNS fails; "" to disable

# STOMP connection
STOMP_HEARTBEAT_MS = 10000
STOMP_IDLE_TIMEOUT = 120        # reconnect if nothing at all arrives for this long
RECONNECT_MIN = 5               # seconds; doubles up to RECONNECT_MAX on failure
RECONNECT_MAX = 300

HTTP_USER_AGENT = "radiovis2odr/1.0"
LOG_LEVEL = "INFO"              # DEBUG shows every STOMP frame

# =============================================================================

import argparse
import datetime as _dt
import io
import json
import logging
import os
import random
import re
import socket
import struct
import sys
import threading
import time
import urllib.parse
import urllib.request

try:
    from PIL import Image  # optional
except Exception:  # pragma: no cover - depends on the host
    Image = None

log = logging.getLogger("radiovis2odr")

HEX = re.compile(r"^[0-9a-f]+$")


# -----------------------------------------------------------------------------
#  Service identifiers -> RadioDNS FQDN and RadioVIS topic
# -----------------------------------------------------------------------------

class ConfigError(ValueError):
    pass


def _hex(value, digits, what):
    s = str(value).strip().lower()
    if s.startswith("0x"):
        s = s[2:]
    if not s or not HEX.match(s) or len(s) > digits:
        raise ConfigError(f"{what} must be up to {digits} hex digits, got {value!r}")
    return s


class Service:
    """Bearer parameters for one service, normalised to RadioDNS form."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.bearer = str(cfg.get("bearer", "dab")).lower()
        ecc = str(cfg.get("ecc", "")).strip().lower()
        if ecc.startswith("0x"):
            ecc = ecc[2:]

        if self.bearer == "dab":
            self.sid = _hex(cfg.get("sid", ""), 8, "sid")
            self.eid = _hex(cfg.get("eid", ""), 4, "eid").zfill(4)
            self.scids = _hex(cfg.get("scids", "0"), 1, "scids")
            if len(self.sid) not in (4, 8):
                raise ConfigError("sid must be 4 (audio) or 8 (data) hex digits")
            country = self.sid[0] if len(self.sid) == 4 else self.sid[2]
            self.gcc = self._gcc(ecc, country)
            parts = [self.scids, self.sid, self.eid, self.gcc]
            self.fqdn = ".".join(parts) + ".dab.radiodns.org"
            self.topic = f"/topic/dab/{self.gcc}/{self.eid}/{self.sid}/{self.scids}"
            self.label = f"dab:{self.gcc}.{self.eid}.{self.sid}.{self.scids}"
        elif self.bearer == "fm":
            self.pi = _hex(cfg.get("pi", ""), 4, "pi").zfill(4)
            try:
                freq = float(cfg.get("freq"))
            except (TypeError, ValueError):
                raise ConfigError("fm needs freq in MHz, e.g. 97.4")
            self.freq5 = f"{round(freq * 100):05d}"
            self.gcc = self._gcc(ecc, self.pi[0])
            self.fqdn = f"{self.freq5}.{self.pi}.{self.gcc}.fm.radiodns.org"
            self.topic = f"/topic/fm/{self.gcc}/{self.pi}/{self.freq5}"
            self.label = f"fm:{self.gcc}.{self.pi}.{self.freq5}"
        else:
            raise ConfigError(f"bearer must be 'dab' or 'fm', got {self.bearer!r}")

        self.name = cfg.get("name") or self.label
        self.slide = cfg.get("slide")
        self.dls = cfg.get("dls")
        if not self.slide and not self.dls:
            raise ConfigError(f"{self.name}: set at least one of slide / dls")

    @staticmethod
    def _gcc(ecc, country_nibble):
        if not ecc or not HEX.match(ecc):
            raise ConfigError("ecc must be the GCC (e.g. 'ce1') or the ECC (e.g. 'e1')")
        if len(ecc) == 3:
            return ecc
        if len(ecc) == 2:
            return country_nibble + ecc
        raise ConfigError(f"ecc must be 2 (ECC) or 3 (GCC) hex digits, got {ecc!r}")


# -----------------------------------------------------------------------------
#  Minimal DNS client (CNAME + SRV), standard library only
# -----------------------------------------------------------------------------

T_CNAME, T_SRV = 5, 33


def _system_nameservers():
    servers = []
    try:
        with open("/etc/resolv.conf") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2 and parts[0] == "nameserver":
                    servers.append(parts[1])
    except OSError:
        pass
    return servers


def _encode_name(name):
    out = b""
    for label in name.rstrip(".").split("."):
        raw = label.encode("idna") if label else b""
        out += bytes([len(raw)]) + raw
    return out + b"\0"


def _read_name(msg, off):
    labels, jumped, end = [], False, off
    for _ in range(128):
        length = msg[off]
        if length & 0xC0 == 0xC0:
            ptr = ((length & 0x3F) << 8) | msg[off + 1]
            if not jumped:
                end = off + 2
            off, jumped = ptr, True
            continue
        if length == 0:
            if not jumped:
                end = off + 1
            return ".".join(labels), end
        labels.append(msg[off + 1:off + 1 + length].decode("ascii", "replace"))
        off += 1 + length
    raise ValueError("DNS name too long / pointer loop")


def _udp_query(server, name, qtype, timeout=3.0):
    qid = random.randint(0, 0xFFFF)
    packet = struct.pack(">HHHHHH", qid, 0x0100, 1, 0, 0, 0) + _encode_name(name) + struct.pack(">HH", qtype, 1)
    family = socket.AF_INET6 if ":" in server else socket.AF_INET
    with socket.socket(family, socket.SOCK_DGRAM) as s:
        s.settimeout(timeout)
        s.sendto(packet, (server, 53))
        while True:
            msg, _ = s.recvfrom(4096)
            if len(msg) >= 12 and struct.unpack(">H", msg[:2])[0] == qid:
                break
    rid, flags, qd, an, _ns, _ar = struct.unpack(">HHHHHH", msg[:12])
    rcode = flags & 0xF
    if rcode == 3:
        return []          # NXDOMAIN
    if rcode != 0:
        raise OSError(f"DNS rcode {rcode}")
    off = 12
    for _ in range(qd):
        _, off = _read_name(msg, off)
        off += 4
    answers = []
    for _ in range(an):
        rname, off = _read_name(msg, off)
        rtype, _cls, _ttl, rdlen = struct.unpack(">HHIH", msg[off:off + 10])
        off += 10
        rdata_off = off
        off += rdlen
        if rtype == T_CNAME:
            answers.append((T_CNAME, _read_name(msg, rdata_off)[0]))
        elif rtype == T_SRV:
            prio, weight, port = struct.unpack(">HHH", msg[rdata_off:rdata_off + 6])
            target = _read_name(msg, rdata_off + 6)[0]
            answers.append((T_SRV, (prio, weight, port, target)))
    return answers


def _doh_query(name, qtype):
    url = DNS_OVER_HTTPS + "?" + urllib.parse.urlencode({"name": name, "type": qtype})
    req = urllib.request.Request(url, headers={"accept": "application/dns-json", "User-Agent": HTTP_USER_AGENT})
    with urllib.request.urlopen(req, timeout=8) as r:
        data = json.load(r)
    answers = []
    for a in data.get("Answer", []) or []:
        if a.get("type") == T_CNAME:
            answers.append((T_CNAME, a["data"].rstrip(".")))
        elif a.get("type") == T_SRV:
            p, w, port, target = a["data"].split()
            answers.append((T_SRV, (int(p), int(w), int(port), target.rstrip("."))))
    return answers


def dns_query(name, qtype):
    servers = DNS_SERVERS or _system_nameservers()
    servers = servers + [s for s in DNS_FALLBACK_SERVERS if s not in servers]
    last = None
    answered = False
    for server in servers:
        try:
            answers = _udp_query(server, name, qtype)
            answered = True
            if answers:
                return answers
            break   # empty answer: confirm over DoH below (some filtering
                    # resolvers only answer A/AAAA and return nothing else)
        except (OSError, ValueError, struct.error) as e:
            last = e
            log.debug("DNS %s via %s failed: %s", name, server, e)
    if DNS_OVER_HTTPS:
        try:
            return _doh_query(name, qtype)
        except Exception as e:  # noqa: BLE001 - any failure means "no answer"
            last = e
            log.debug("DoH %s failed: %s", name, e)
    if answered:
        return []
    raise OSError(f"DNS lookup of {name} failed: {last}")


def resolve_cname_chain(fqdn):
    current = fqdn
    for _ in range(8):
        cnames = [v for t, v in dns_query(current, T_CNAME) if t == T_CNAME]
        if not cnames:
            break
        current = cnames[0].rstrip(".")
    return current


def resolve_srv(service, domain):
    records = [v for t, v in dns_query(f"_{service}._tcp.{domain}", T_SRV) if t == T_SRV]
    if not records:
        return None
    records.sort(key=lambda r: (r[0], -r[1]))
    prio, weight, port, target = records[0]
    return target.rstrip("."), port


def lookup(service):
    """Return (authoritative_fqdn, (stomp_host, stomp_port)) for a Service."""
    host = service.cfg.get("stomp_host")
    if host:
        return None, (host, int(service.cfg.get("stomp_port", 61613)))
    auth = resolve_cname_chain(service.fqdn)
    if auth == service.fqdn:
        raise LookupError(f"{service.fqdn} has no CNAME: this service is not on RadioDNS")
    srv = resolve_srv("radiovis", auth)
    if not srv:
        raise LookupError(f"{auth} does not advertise RadioVIS (_radiovis._tcp SRV)")
    return auth, srv


# -----------------------------------------------------------------------------
#  Output writers
# -----------------------------------------------------------------------------

def atomic_write(path, data):
    """Write via a dot-file in the same folder, then rename over the target.

    ODR-PadEnc skips dot-files when it scans the slide folder, and the rename is
    atomic, so it never reads a half-written slide or DLS file.
    """
    folder = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(folder, exist_ok=True)
    tmp = os.path.join(folder, f".{os.path.basename(path)}.{os.getpid()}.tmp")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def http_get(url):
    req = urllib.request.Request(url, headers={"User-Agent": HTTP_USER_AGENT})
    with urllib.request.urlopen(req, timeout=DOWNLOAD_TIMEOUT) as r:
        data = r.read(DOWNLOAD_MAX_BYTES + 1)
    if len(data) > DOWNLOAD_MAX_BYTES:
        raise ValueError("image larger than DOWNLOAD_MAX_BYTES")
    return data


def to_slide(data, path):
    """Convert image bytes to what the slide file should hold."""
    want_jpeg = path.lower().endswith((".jpg", ".jpeg"))
    want_png = path.lower().endswith(".png")
    if not (CONVERT_SLIDES and Image is not None and (want_jpeg or want_png)):
        return data
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except Exception as e:  # noqa: BLE001
        log.warning("could not decode image (%s); writing it as downloaded", e)
        return data
    if img.size[0] > SLIDE_MAX_SIZE[0] or img.size[1] > SLIDE_MAX_SIZE[1]:
        img.thumbnail(SLIDE_MAX_SIZE, Image.LANCZOS)
    if want_png:
        out = io.BytesIO()
        img.save(out, "PNG", optimize=True)
        return out.getvalue()
    if img.mode not in ("RGB", "L"):
        # flatten transparency onto black, the usual slideshow background
        rgba = img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (0, 0, 0))
        bg.paste(rgba, mask=rgba.split()[3])
        img = bg
    best = None
    for quality in (90, 85, 80, 75, 70, 60, 50, 40, 30):
        out = io.BytesIO()
        img.save(out, "JPEG", quality=quality, optimize=True)
        best = out.getvalue()
        if len(best) <= SLIDE_MAX_BYTES:
            break
    return best


def clean_dls(text):
    text = re.sub(r"\s+", " ", text or "").strip()
    for prefix in DLS_STRIP_PREFIXES:
        if text.lower().startswith(prefix.lower()):
            text = text[len(prefix):].lstrip()
    if len(text) > DLS_MAX_CHARS:
        cut = text[:DLS_MAX_CHARS - 1]
        if " " in cut[DLS_MAX_CHARS // 2:]:
            cut = cut[:cut.rfind(" ")]
        text = cut.rstrip(" ,;:-") + "…"
    return text


# -----------------------------------------------------------------------------
#  RadioVIS message bodies
# -----------------------------------------------------------------------------

_XML_ENTITIES = {"&lt;": "<", "&gt;": ">", "&quot;": '"', "&apos;": "'", "&amp;": "&"}


def _unxml(s):
    s = re.sub(r"&#x([0-9a-f]+);", lambda m: chr(int(m.group(1), 16)), s, flags=re.I)
    s = re.sub(r"&#(\d+);", lambda m: chr(int(m.group(1))), s)
    for k, v in _XML_ENTITIES.items():
        s = s.replace(k, v)
    return s


def parse_body(destination, body):
    """Return ("text", str) / ("image", url, link) / None."""
    body = (body or "").strip()
    m = re.match(r"^(TEXT|SHOW)\s+(.*)$", body, re.S | re.I)
    keyword = m.group(1).upper() if m else None
    rest = m.group(2).strip() if m else body
    if destination.endswith("/text") or keyword == "TEXT":
        xm = re.search(r"<text[^>]*>(.*?)</text>", rest, re.S | re.I)
        text = _unxml(re.sub(r"<[^>]*>", "", xm.group(1) if xm else rest))
        return ("text", text)
    if destination.endswith("/image") or keyword == "SHOW":
        urls = re.findall(r"https?://\S+", rest)
        if not urls:
            return None
        return ("image", urls[0], urls[1] if len(urls) > 1 else None)
    return None


def parse_trigger_time(value):
    """RadioVIS trigger-time: 'NOW' or an ISO 8601 UTC timestamp. Returns epoch or None."""
    if not value or value.strip().upper() == "NOW":
        return None
    v = value.strip().replace("Z", "+00:00")
    try:
        t = _dt.datetime.fromisoformat(v)
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=_dt.timezone.utc)
    return t.timestamp()


# -----------------------------------------------------------------------------
#  STOMP client
# -----------------------------------------------------------------------------

def stomp_frame(command, headers, body=""):
    lines = [command] + [f"{k}:{v}" for k, v in headers.items()]
    return ("\n".join(lines) + "\n\n" + body).encode("utf-8") + b"\0"


class StompReader:
    """Splits a byte stream into STOMP frames, honouring content-length."""

    def __init__(self):
        self.buf = b""

    def feed(self, data):
        self.buf += data
        frames = []
        while True:
            # heart-beats are bare EOLs between frames
            stripped = self.buf.lstrip(b"\r\n")
            self.buf = stripped
            sep = self.buf.find(b"\n\n")
            sep_crlf = self.buf.find(b"\r\n\r\n")
            if sep_crlf != -1 and (sep == -1 or sep_crlf < sep):
                head_end, body_start = sep_crlf, sep_crlf + 4
            elif sep != -1:
                head_end, body_start = sep, sep + 2
            else:
                break
            head = self.buf[:head_end].decode("utf-8", "replace").replace("\r\n", "\n").split("\n")
            headers = {}
            for line in head[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers.setdefault(k.strip(), v)
            length = headers.get("content-length")
            if length and length.strip().isdigit():
                end = body_start + int(length)
                if len(self.buf) < end + 1:
                    break
                body = self.buf[body_start:end]
                nul = self.buf.find(b"\0", end)
                if nul == -1:
                    break
            else:
                nul = self.buf.find(b"\0", body_start)
                if nul == -1:
                    break
                body = self.buf[body_start:nul]
            self.buf = self.buf[nul + 1:]
            frames.append((head[0].strip(), headers, body.decode("utf-8", "replace")))
        return frames


class Bridge(threading.Thread):
    def __init__(self, service, stop_event):
        super().__init__(name=service.name, daemon=True)
        self.svc = service
        self.stop = stop_event
        self.log = logging.getLogger(f"radiovis2odr.{service.name}")
        self.last_text = None
        self.last_image = None
        self.pending = []  # timers for future trigger-times

    # ---- outputs ----
    def handle_text(self, text):
        if not self.svc.dls:
            return
        text = clean_dls(text)
        if text == self.last_text:
            return
        atomic_write(self.svc.dls, text.encode("utf-8"))
        self.last_text = text
        self.log.info("DLS  -> %s", text)

    def handle_image(self, url, link):
        if not self.svc.slide or url == self.last_image:
            return
        try:
            data = to_slide(http_get(url), self.svc.slide)
        except Exception as e:  # noqa: BLE001
            self.log.warning("slide download failed (%s): %s", url, e)
            return
        atomic_write(self.svc.slide, data)
        self.last_image = url
        self.log.info("SLS  -> %s (%d bytes)%s", url, len(data), f" link {link}" if link else "")

    def dispatch(self, destination, headers, body):
        parsed = parse_body(destination, body)
        if not parsed:
            self.log.debug("ignored message on %s: %r", destination, body[:200])
            return
        if parsed[0] == "text":
            action = lambda: self.handle_text(parsed[1])  # noqa: E731
        else:
            link = parsed[2] or headers.get("link")
            action = lambda: self.handle_image(parsed[1], link)  # noqa: E731
        at = parse_trigger_time(headers.get("trigger-time"))
        delay = (at - time.time()) if at else 0
        if delay > 0.5:
            self.log.debug("scheduling %s in %.1fs", parsed[0], delay)
            t = threading.Timer(delay, self._safe, (action,))
            t.daemon = True
            t.start()
            self.pending = [p for p in self.pending if p.is_alive()] + [t]
        else:
            self._safe(action)

    def _safe(self, fn):
        try:
            fn()
        except Exception:  # noqa: BLE001
            self.log.exception("failed to write output")

    # ---- connection ----
    def session(self, host, port):
        topics = []
        if self.svc.slide:
            topics.append(self.svc.topic + "/image")
        if self.svc.dls:
            topics.append(self.svc.topic + "/text")

        sock = socket.create_connection((host, port), timeout=20)
        try:
            sock.settimeout(1.0)
            sock.sendall(stomp_frame("CONNECT", {
                "accept-version": "1.0,1.1,1.2",
                "host": host,
                "heart-beat": f"{STOMP_HEARTBEAT_MS},{STOMP_HEARTBEAT_MS}",
            }))
            reader = StompReader()
            last_rx = last_tx = time.time()
            send_every = None
            connected = False
            while not self.stop.is_set():
                now = time.time()
                try:
                    data = sock.recv(65536)
                    if not data:
                        raise ConnectionError("broker closed the connection")
                    last_rx = now
                except socket.timeout:
                    data = b""
                if send_every and now - last_tx >= send_every:
                    sock.sendall(b"\n")
                    last_tx = now
                if now - last_rx > STOMP_IDLE_TIMEOUT:
                    raise ConnectionError(f"nothing received for {STOMP_IDLE_TIMEOUT}s")
                for command, headers, body in reader.feed(data):
                    self.log.debug("<- %s %s %r", command, headers, body[:200])
                    if command == "CONNECTED":
                        connected = True
                        hb = headers.get("heart-beat", "")
                        try:
                            _sx, sy = (int(x) for x in hb.split(","))
                        except ValueError:
                            sy = STOMP_HEARTBEAT_MS
                        if sy:
                            send_every = max(sy, STOMP_HEARTBEAT_MS) / 1000.0 * 0.8
                        for i, topic in enumerate(topics):
                            sock.sendall(stomp_frame("SUBSCRIBE", {"id": str(i), "destination": topic, "ack": "auto"}))
                        self.log.info("connected to %s:%s, subscribed to %s", host, port, ", ".join(topics))
                        self.backoff = RECONNECT_MIN
                    elif command == "MESSAGE":
                        self.dispatch(headers.get("destination", ""), headers, body)
                    elif command == "ERROR":
                        raise ConnectionError(f"broker ERROR: {headers.get('message', '')} {body.strip()}")
            if connected:
                try:
                    sock.sendall(stomp_frame("DISCONNECT", {}))
                except OSError:
                    pass
        finally:
            sock.close()

    def run(self):
        self.backoff = RECONNECT_MIN
        self.log.info("%s (%s)", self.svc.label, self.svc.fqdn)
        while not self.stop.is_set():
            try:
                auth, (host, port) = lookup(self.svc)
                if auth:
                    self.log.info("RadioDNS: %s -> %s, RadioVIS at %s:%s", self.svc.fqdn, auth, host, port)
                self.session(host, port)
            except (OSError, LookupError, ConnectionError, ValueError) as e:
                self.log.warning("%s; retrying in %ss", e, self.backoff)
            if self.stop.wait(self.backoff):
                break
            self.backoff = min(self.backoff * 2, RECONNECT_MAX)
        for t in self.pending:
            t.cancel()


# -----------------------------------------------------------------------------
#  Main
# -----------------------------------------------------------------------------

def parse_args(argv):
    p = argparse.ArgumentParser(description="RadioVIS -> ODR-PadEnc (slide + DLS) bridge")
    p.add_argument("--bearer", choices=["dab", "fm"], help="define one service on the command line instead of SERVICES")
    p.add_argument("--ecc", help="GCC (e.g. ce1) or ECC (e.g. e1)")
    p.add_argument("--eid")
    p.add_argument("--sid")
    p.add_argument("--scids", default="0")
    p.add_argument("--pi")
    p.add_argument("--freq", type=float)
    p.add_argument("--slide", help="slide output path, e.g. /root/dab/mot/P01/slide/slide.jpg")
    p.add_argument("--dls", help="DLS output path, e.g. /root/dab/mot/P01/INFO.dls")
    p.add_argument("--stomp", metavar="HOST[:PORT]", help="use this broker instead of the RadioDNS SRV lookup")
    p.add_argument("--name")
    p.add_argument("--lookup-only", action="store_true", help="resolve RadioDNS, print the result and exit")
    p.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    return p.parse_args(argv)


def build_services(args):
    if args.bearer:
        cfg = {k: getattr(args, k) for k in ("bearer", "ecc", "eid", "sid", "scids", "pi", "freq", "slide", "dls", "name")}
        if args.stomp:
            host, _, port = args.stomp.partition(":")
            cfg["stomp_host"], cfg["stomp_port"] = host, int(port or 61613)
        if args.lookup_only and not (cfg["slide"] or cfg["dls"]):
            cfg["dls"] = "-"
        return [Service(cfg)]
    return [Service(c) for c in SERVICES]


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else getattr(logging, LOG_LEVEL.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    try:
        services = build_services(args)
    except ConfigError as e:
        log.error("config: %s", e)
        return 2
    if not services:
        log.error("no services configured (edit SERVICES or use --bearer ...)")
        return 2

    if args.lookup_only:
        ok = True
        for s in services:
            print(f"{s.name}\n  bearer : {s.label}\n  fqdn   : {s.fqdn}\n  topic  : {s.topic}/{{image,text}}")
            try:
                auth, (host, port) = lookup(s)
                print(f"  auth   : {auth}\n  stomp  : {host}:{port}")
            except Exception as e:  # noqa: BLE001
                print(f"  error  : {e}")
                ok = False
        return 0 if ok else 1

    if CONVERT_SLIDES and Image is None and any(s.slide for s in services):
        log.info("Pillow not installed: slides are written exactly as downloaded "
                 "(pip install pillow to convert them to 320x240 JPEG)")

    stop = threading.Event()
    try:
        import signal
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
    except (ImportError, ValueError):
        pass
    threads = [Bridge(s, stop) for s in services]
    for t in threads:
        t.start()
    try:
        while any(t.is_alive() for t in threads) and not stop.is_set():
            stop.wait(1)
    except KeyboardInterrupt:
        pass
    stop.set()
    for t in threads:
        t.join(timeout=3)
    return 0


if __name__ == "__main__":
    sys.exit(main())
