#!/usr/bin/env python3
"""
FER1001 -> MQTT + InfluxDB Adapter
Seriell: USB<->RS232 + optischer Lesekopf, 9600 8N1
MQTT/Influx: docker-ct | Influx-Org & Bucket: home-power

Start:
    python3 fer1001.py --config      # Konfiguration lesen, senden, dann lauschen
    python3 fer1001.py               # nur lauschen
    python3 fer1001.py --sniff       # nur auf stdout ausgeben, kein MQTT/Influx
"""
import argparse
import json
import os
import re
import signal
import sys
import threading
import time

import serial
import paho.mqtt.client as mqtt
from influxdb_client import InfluxDBClient, Point
from influxdb_client.client.write_api import WriteOptions

SERIAL_PORT   = os.getenv("FER_PORT", "/dev/ttyUSB0")
BAUD          = 9600
MQTT_HOST     = os.getenv("MQTT_HOST", "docker-ct")
MQTT_PORT     = int(os.getenv("MQTT_PORT", "1883"))
MQTT_USER     = os.getenv("MQTT_USER")
MQTT_PASS     = os.getenv("MQTT_PASS")
TOPIC         = "fer1001"
INFLUX_URL    = os.getenv("INFLUX_URL", "http://docker-ct:8086")
INFLUX_TOKEN  = os.getenv("INFLUX_TOKEN", "TReTrI20ejfI_JpDYXyn0FPDQtYJocTskG8lDLkvIb0egUkGWlFPf2Yikpx3-4rPH80xUkDZ98JuZOmkyEWMtw==")
INFLUX_ORG    = "home-power"
INFLUX_BUCKET = "home-power"
PASSWORD      = os.getenv("FER_PASSWORD", "1234")

RELAY_BYTE_INDEX = int(os.getenv("FER_RELAY_BYTE", "1"))
DEDUP_WINDOW     = 3.0

stop_event = threading.Event()


def _handle_signal(signum, _frame):
    print(f"Signal {signum} empfangen, beende sauber ...", file=sys.stderr)
    stop_event.set()


class FrameReader:
    def __init__(self):
        self.buf = bytearray()

    def feed(self, data: bytes):
        self.buf += data
        frames = []
        while True:
            i = self.buf.find(b"\x68")
            if i < 0:
                self.buf.clear()
                break
            if i:
                del self.buf[:i]
            if len(self.buf) < 4:
                break
            L = self.buf[1]
            if self.buf[2] != L or self.buf[3] != 0x68:
                del self.buf[0]
                continue
            total = L + 6
            if len(self.buf) < total:
                break
            frame = bytes(self.buf[:total])
            del self.buf[:total]
            if frame[-1] == 0x16:
                frames.append(frame)
        return frames


def checksum_ok(frame: bytes) -> bool:
    return (sum(frame[4:-2]) & 0xFF) == frame[-2]


def decode(frame: bytes, relay_idx: int):
    ctrl = frame[4]
    addr = frame[5] | (frame[6] << 8)
    body = frame[7:-2]
    relays = None
    if 0 <= relay_idx < len(body):
        b = body[relay_idx]
        relays = [(b >> i) & 1 for i in range(6)]
    return {
        "raw": frame.hex(" "),
        "len": frame[1],
        "ctrl": f"0x{ctrl:02X}",
        "addr_dec": addr,
        "addr_hex": f"{addr:04X}",
        "user_hex": body.hex(" "),
        "checksum_ok": checksum_ok(frame),
        "relays": relays,
        "ts": time.time(),
    }


CONFIG_PATTERNS = {
    "protokoll":          r"Protokoll:\s*(.+)",
    "anwenderadresse":    r"Anwenderadresse:\s*([0-9A-Fa-f]+)",
    "einzeladresse":      r"Einzeladresse:\s*(\S+)",
    "identnummer":        r"Identnummer:\s*(\S+)",
    "adressierung":       r"Adressierung:\s*(\S+)",
    "empfangsstoerungen": r"Zaehler Empfangsstoerungen:\s*(\d+)",
    "schaltbefehle":      r"Zaehler Schaltbefehle:\s*(\d+)",
    "schalthandlungen":   r"Zaehler Schalthandlungen:\s*(\d+)",
    "erstinbetriebnahme": r"Erstinbetriebnahme:\s*(.+)",
}


def _read_until(ser, needles, timeout=5.0):
    """Liest bis einer der Suchbegriffe auftaucht oder das Timeout greift."""
    buf = b""
    deadline = time.time() + timeout
    while time.time() < deadline:
        chunk = ser.read(256)
        if chunk:
            buf += chunk
            txt = buf.decode("latin-1", errors="replace").lower()
            if any(n.lower() in txt for n in needles):
                return buf, True
        else:
            time.sleep(0.02)
    return buf, False


def _drain(ser, quiet=0.8, maximum=6.0):
    """Sammelt Ausgabe, bis fuer `quiet` Sekunden nichts mehr kommt."""
    buf = b""
    deadline = time.time() + maximum
    last = time.time()
    while time.time() < deadline:
        chunk = ser.read(256)
        if chunk:
            buf += chunk
            last = time.time()
        elif time.time() - last > quiet:
            break
    return buf


def _write(ser, data: bytes):
    ser.write(data)
    ser.flush()


def _send_slow(ser, data: bytes, delay=0.03):
    """Sendet zeichenweise - der optische Kopf ist halbduplex."""
    for b in data:
        ser.write(bytes([b]))
        ser.flush()
        time.sleep(delay)


def ensure_debug(ser):
    """Prueft die Debug-Anzeige und schaltet sie bei Bedarf ein.
    Gibt den erkannten Status zurueck ('Ein', 'Aus' oder 'unbekannt')."""
    ser.reset_input_buffer()
    _send_slow(ser, b"3\r")
    buf, _ = _read_until(ser, ["status der anzeige"], 4.0)
    buf += _drain(ser, 0.4, 1.5)
    text = clean_text(buf.decode("latin-1", errors="replace"))

    m = re.search(r"Status der Anzeige:\s*(Ein|Aus)", text, re.IGNORECASE)
    status = m.group(1).capitalize() if m else "unbekannt"

    if status == "Aus":
        _send_slow(ser, b"A\r")
        time.sleep(0.5)
        _send_slow(ser, b"3\r")
        buf, _ = _read_until(ser, ["status der anzeige"], 3.0)
        buf += _drain(ser, 0.3, 1.0)
        text = clean_text(buf.decode("latin-1", errors="replace"))
        m = re.search(r"Status der Anzeige:\s*(Ein|Aus)", text, re.IGNORECASE)
        status = m.group(1).capitalize() if m else "unbekannt"

    _send_slow(ser, b"Z\r")
    time.sleep(0.4)
    print(f"Debug-Anzeige: {status}", file=sys.stderr)
    return status


ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def clean_text(text: str) -> str:
    """Entfernt ANSI-Sequenzen, Steuerzeichen und Leerzeilen."""
    text = ANSI_RE.sub("", text)
    text = text.replace("\x00", "").replace("\r", "\n")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return text


def _enter_menu(ser):
    """Bringt das Geraet ins Passwort-Prompt, egal in welchem Menue es steht."""
    buf = b""
    _write(ser, b"\r")
    time.sleep(0.4)
    buf += _drain(ser, 0.3, 1.0)

    for _ in range(4):
        _send_slow(ser, b"!")
        got, ok = _read_until(ser, ["passwort"], 2.0)
        buf += got
        if ok:
            return buf, True
        time.sleep(0.3)

    _write(ser, b"Z\r")
    time.sleep(0.5)
    buf += _drain(ser, 0.4, 1.5)

    for _ in range(4):
        _send_slow(ser, b"!")
        got, ok = _read_until(ser, ["passwort"], 2.0)
        buf += got
        if ok:
            return buf, True
        time.sleep(0.3)

    return buf, False


def read_config(port: str) -> dict:
    raw = b""
    with serial.Serial(port, BAUD, bytesize=8, parity="N",
                       stopbits=1, timeout=0.3) as ser:
        time.sleep(1.0)
        ser.reset_input_buffer()

        buf, ok = _enter_menu(ser)
        raw += buf
        if not ok:
            return {"error": "kein Passwort-Prompt", "raw_hex": raw.hex(" ")}

        # Ausgabe des Prompts abklingen lassen (Halbduplex-Kollision vermeiden)
        raw += _drain(ser, 0.3, 1.0)
        time.sleep(0.3)

        ok = False
        for attempt in range(2):
            _send_slow(ser, (PASSWORD + "\r").encode())
            buf, ok = _read_until(ser, ["hauptmen", "menue"], 4.0)
            raw += buf
            if ok:
                break
            time.sleep(0.8)
        if not ok:
            raw += _drain(ser, 0.5, 2.0)
            return {"error": "Hauptmenue nicht erreicht (Passwort?)",
                    "raw_hex": raw.hex(" ")}

        raw += _drain(ser, 0.3, 1.0)
        time.sleep(0.3)

        ok = False
        for _ in range(2):
            _send_slow(ser, b"1\r")
            buf, ok = _read_until(ser, ["anzeige verlassen"], 4.0)
            raw += buf
            if ok:
                break
            time.sleep(0.5)
        raw += _drain(ser, 0.8, 6.0)

        # zurueck ins Hauptmenue (ein Z verlaesst nur die Konfigurationsanzeige)
        _send_slow(ser, b"Z\r")
        time.sleep(0.5)
        raw += _drain(ser, 0.3, 1.0)

        ensure_debug(ser)

    text = clean_text(raw.decode("latin-1", errors="replace"))
    cfg = {}
    for key, pat in CONFIG_PATTERNS.items():
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            cfg[key] = m.group(1).strip()

    for i in range(1, 7):
        m = re.search(rf"DK Relais K{i}:\s*(\S+)", text)
        cfg[f"dk_relais_k{i}"] = m.group(1) if m else None

    m = re.search(r"Betriebsstundenzaehler:\s*(\d+)\s*Tage,\s*(\d+)h,\s*(\d+)min", text)
    if m:
        d, h, mi = map(int, m.groups())
        cfg["betriebsstunden_s"] = d * 86400 + h * 3600 + mi * 60

    for key in ("empfangsstoerungen", "schaltbefehle", "schalthandlungen"):
        if key in cfg:
            cfg[key] = int(cfg[key])

    cfg["raw_config"] = text.strip()
    if not cfg["raw_config"]:
        cfg["error"] = "keine Antwort vom Geraet"
        cfg["raw_hex"] = raw.hex(" ")
    return cfg


class Sinks:
    def __init__(self):
        try:
            from paho.mqtt.enums import CallbackAPIVersion
            self.mqtt = mqtt.Client(CallbackAPIVersion.VERSION2, client_id="fer1001")
        except ImportError:
            self.mqtt = mqtt.Client(client_id="fer1001")

        if MQTT_USER:
            self.mqtt.username_pw_set(MQTT_USER, MQTT_PASS)
        self.mqtt.will_set(f"{TOPIC}/status", "offline", retain=True)
        self.mqtt.connect(MQTT_HOST, MQTT_PORT, 60)
        self.mqtt.loop_start()
        self.mqtt.publish(f"{TOPIC}/status", "online", retain=True)

        self.influx = InfluxDBClient(url=INFLUX_URL, token=INFLUX_TOKEN, org=INFLUX_ORG)
        self.write_api = self.influx.write_api(
            write_options=WriteOptions(batch_size=10, flush_interval=2000)
        )

    def telegram(self, t: dict):
        self.mqtt.publish(f"{TOPIC}/telegram", json.dumps(t), qos=1)

        p = (Point("fer1001_telegram")
             .tag("addr", t["addr_hex"])
             .tag("ctrl", t["ctrl"])
             .field("raw", t["raw"])
             .field("user_hex", t["user_hex"])
             .field("checksum_ok", t["checksum_ok"]))
        if t["relays"]:
            mask = sum(b << i for i, b in enumerate(t["relays"]))
            p = p.field("relay_mask", mask)
            for i, b in enumerate(t["relays"], start=1):
                p = p.field(f"relay{i}", b)
                self.mqtt.publish(f"{TOPIC}/relais/{i}", str(b), retain=True)
        self.write_api.write(bucket=INFLUX_BUCKET, record=p)

    def config(self, cfg: dict):
        self.mqtt.publish(f"{TOPIC}/config", json.dumps(cfg), retain=True)

        p = Point("fer1001_config")
        for key in ("protokoll", "anwenderadresse"):
            if cfg.get(key):
                p = p.tag(key, str(cfg[key]))
        for key in ("empfangsstoerungen", "schaltbefehle", "schalthandlungen",
                    "betriebsstunden_s"):
            if isinstance(cfg.get(key), int):
                p = p.field(key, cfg[key])
        self.write_api.write(bucket=INFLUX_BUCKET, record=p)

    def close(self):
        try:
            self.write_api.close()
            self.influx.close()
        finally:
            self.mqtt.publish(f"{TOPIC}/status", "offline", retain=True)
            self.mqtt.loop_stop()
            self.mqtt.disconnect()


def run(port: str, sniff: bool = False, read_cfg: bool = False):
    sinks = None if sniff else Sinks()

    if read_cfg:
        print("Lese Konfiguration aus ...", file=sys.stderr)
        cfg = read_config(port)
        if sinks:
            sinks.config(cfg)
        print(json.dumps(cfg, indent=2, ensure_ascii=False), file=sys.stderr)

    reader = FrameReader()
    last = {}
    ser = serial.Serial(port, BAUD, bytesize=8, parity="N",
                        stopbits=1, timeout=0.2)
    time.sleep(1.0)
    ser.reset_input_buffer()
    print(f"FER1001 lauscht auf {port}", file=sys.stderr)
    try:
        while not stop_event.is_set():
            data = ser.read(256)
            if not data:
                continue
            for frame in reader.feed(data):
                t = decode(frame, RELAY_BYTE_INDEX)
                key = t["raw"]
                now = time.time()
                if key in last and now - last[key] < DEDUP_WINDOW:
                    continue
                last[key] = now

                if sniff:
                    body = bytes.fromhex(t["user_hex"].replace(" ", ""))
                    masks = " ".join(
                        f"u{i}={b:02X}/{b & 0x3F:06b}" for i, b in enumerate(body)
                    )
                    print(f"C={t['ctrl']} addr={t['addr_hex']} "
                          f"chk={'ok' if t['checksum_ok'] else 'FEHLER'} | {masks}",
                          flush=True)
                else:
                    sinks.telegram(t)
    finally:
        ser.close()
        if sinks:
            sinks.close()
        print("Beendet.", file=sys.stderr)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    ap = argparse.ArgumentParser()
    ap.add_argument("--port", default=SERIAL_PORT)
    ap.add_argument("--config", action="store_true",
                    help="Konfiguration beim Start auslesen, senden, dann lauschen")
    ap.add_argument("--sniff", action="store_true",
                    help="Rahmen nur auf stdout ausgeben, kein MQTT/Influx")
    args = ap.parse_args()

    run(args.port, sniff=args.sniff, read_cfg=args.config)
