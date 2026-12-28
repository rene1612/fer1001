# FER1001 – Rundsteuerempfänger Bridge

Adapter zwischen einem FER1001-Rundsteuerempfänger und der eigenen Smart-Home-Umgebung. Das Skript liest die Telegramme des Geräts über einen optischen Lesekopf, dekodiert die Relaiszustände und schreibt sie nach MQTT und InfluxDB. Zusätzlich kann die Gerätekonfiguration ausgelesen und als JSON veröffentlicht werden.

## Architektur

```
FER1001 ──optischer Kopf──> USB-RS232 ──> /dev/ttyUSB0
                                              │
                                        fer1001.py
                                         ├── MQTT  ──> mosquitto ──> Grafana / Automatisierung
                                         └── Flux  ──> InfluxDB  ──> Grafana
```

Das Skript läuft als systemd-Dienst in einem Debian-LXC auf Proxmox. MQTT-Broker und InfluxDB laufen im Docker-Stack auf demselben oder einem anderen Container.

## Voraussetzungen

### Hardware

- FER1001 Rundsteuerempfänger mit aktiver IR-Schnittstelle an der Frontseite
- Optischer Lesekopf für die IR-Schnittstelle, z. B. USB-IR-Schreib-Lesekopf mit FTDI-Chip
- USB-TTL-Adapter, sofern der Lesekopf keinen USB-Anschluss hat
- Freie USB-Buchse am Proxmox-Host

Wichtig: Der Lesekopf arbeitet halbduplex. Während gesendet wird, darf nicht gelesen werden. Deshalb sendet das Skript zeichenweise mit 30 ms Verzögerung.

### Serielle Parameter

| Parameter | Wert |
|---|---|
| Baudrate | 9600 |
| Datenbits | 8 |
| Parität | keine |
| Stopbits | 1 |
| Flusskontrolle | keine |

### Software

- Proxmox VE als Host
- Debian 12 LXC, unprivilegiert, mit aktiviertem `nesting=1`
- Python 3.9 oder neuer
- Mosquitto im Docker-Stack, erreichbar unter `docker-pwr-ct:1883`
- InfluxDB 2.7 im Docker-Stack, Org und Bucket `home-power`
- Grafana für die Visualisierung

### Python-Pakete

| Paket | Zweck |
|---|---|
| `pyserial` | Zugriff auf `/dev/ttyUSB0` |
| `paho-mqtt` | MQTT-Publishing |
| `influxdb-client` | Schreiben nach InfluxDB 2.x |

## Installation

### 1. USB-Gerät in den Container durchreichen

Am Proxmox-Host die Geräte-ID ermitteln:

```bash
ls -l /dev/serial/by-id/
```

Der symlink zeigt auf das tatsächliche Gerät, etwa `usb-FTDI_FT232R_USB_UART_A50285BI-if00-port0`. Dann in den Container durchreichen:

```bash
pct set 111 --dev0 /dev/serial/by-id/usb-FTDI_FT232R_USB_UART_A50285BI-if00-port0
pct stop 111 && pct start 111
```

Im Container prüfen:

```bash
ls -l /dev/ttyUSB0
```

Bei einem unprivilegierten Container gehören Geräte `root`. Der Dienst läuft deshalb als `root` oder als Benutzer in der Gruppe `dialout`. Einfacher ist ein udev-Symlink mit festen Rechten:

```bash
cat > /etc/udev/rules.d/99-fer1001.rules << 'EOF'
SUBSYSTEM=="tty", ATTRS{idVendor}=="0403", ATTRS{idProduct}=="6001", SYMLINK+="fer1001", MODE="0666"
EOF
udevadm control --reload-rules && udevadm trigger
```

Danach ist das Gerät stabil unter `/dev/fer1001` erreichbar, unabhängig von der Reihenfolge weiterer USB-Geräte.

### 2. Projektverzeichnis anlegen

```bash
mkdir -p /home/res/fre1001
cd /home/res/fre1001
```

`fer1001.py` und `fer1001.service` in dieses Verzeichnis kopieren.

### 3. Python-Umgebung einrichten

```bash
apt update
apt install -y python3 python3-pip python3-venv
python3 -m venv /opt/fer1001-venv
/opt/fer1001-venv/bin/pip install --upgrade pip
/opt/fer1001-venv/bin/pip install pyserial paho-mqtt influxdb-client
```

Alternativ systemweit:

```bash
apt install -y python3-serial python3-paho-mqtt python3-influxdb-client
```

### 4. Konfiguration als Umgebungsdatei

Alle Einstellungen laufen über Umgebungsvariablen. Die Datei `/etc/fer1001.env` wird vom systemd-Dienst gelesen:

```bash
cat > /etc/fer1001.env << 'EOF'
FER_PORT=/dev/ttyUSB0
FER_PASSWORD=1234
FER_RELAY_BYTE=1
MQTT_HOST=docker-ct
MQTT_PORT=1883
MQTT_USER=fer1001
MQTT_PASS=geheim
INFLUX_URL=http://docker-ct:8086
INFLUX_TOKEN=dein-influx-token
EOF
chmod 600 /etc/fer1001.env
```

| Variable | Standard | Bedeutung |
|---|---|---|
| `FER_PORT` | `/dev/ttyUSB0` | Serielle Schnittstelle zum Lesekopf |
| `FER_PASSWORD` | `1234` | Gerätepasswort für den Konfigurationszugang |
| `FER_RELAY_BYTE` | `1` | Position des Relais-Bytes im Telegramm |
| `MQTT_HOST` | `docker-ct` | Broker-Adresse |
| `MQTT_PORT` | `1883` | Broker-Port |
| `MQTT_USER` / `MQTT_PASS` | leer | Zugangsdaten, falls anonymes Publizieren gesperrt ist |
| `INFLUX_URL` | `http://docker-ct:8086` | InfluxDB-Endpunkt |
| `INFLUX_TOKEN` | leer | API-Token mit Schreibrecht auf den Bucket |

Org und Bucket sind im Skript auf `home-power` festgelegt. Weicht dein Setup ab, passe die Konstanten `INFLUX_ORG` und `INFLUX_BUCKET` im Kopf der Datei an.

### 5. Testlauf ohne Schreibzugriff

Vor dem Dienst erst prüfen, ob die Kommunikation mit dem Gerät klappt:

```bash
cd /home/res/fre1001
python3 fer1001.py --sniff
```

Die Ausgabe zeigt jedes empfangene Telegramm als JSON auf stdout, ohne MQTT oder InfluxDB zu berühren. Erscheint nichts, stimmen Port, Verkabelung oder die Ausrichtung des Lesekopfs nicht.

Konfiguration des Geräts auslesen:

```bash
python3 fer1001.py --config
```

Das liest Protokoll, Anwenderadresse, Identnummer, Relaiszuordnung und Zählerstände, publiziert sie und geht danach in den Lauschmodus.

### 6. systemd-Dienst installieren

```bash
cp fer1001.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now fer1001
systemctl status fer1001
journalctl -u fer1001 -f
```

Die Unit läuft als Benutzer `res` im Verzeichnis `/home/res/fre1001`, startet mit `--config` und Neustart nach 10 Sekunden bei Fehlern. Der Pfad in `ExecStart` muss zum tatsächlichen Python-Interpreter passen. Bei einer venv:

```ini
ExecStart=/opt/fer1001-venv/bin/python /home/res/fre1001/fer1001.py --config
```

## Datenfluss

### MQTT-Topics

| Topic | Payload | Retained |
|---|---|---|
| `fer1001/status` | `online` / `offline` | ja (Last Will) |
| `fer1001/telegram` | JSON des dekodierten Telegramms | nein |
| `fer1001/relais/1` … `fer1001/relais/6` | `0` oder `1` | ja |
| `fer1001/config` | JSON der Gerätekonfiguration | ja |

Beispieltelegramm:

```json
{
  "raw": "68 1b 1b 68 08 12 34 78 56 01 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 16",
  "len": 27,
  "ctrl": "0x08",
  "addr_dec": 4660,
  "addr_hex": "1234",
  "user_hex": "78 56 01 ...",
  "checksum_ok": true,
  "relays": [0, 1, 0, 0, 0, 0],
  "ts": 1798467066.42
}
```

### InfluxDB

Measurement `fer1001_telegram`, Tags `addr` und `ctrl`, Felder `raw`, `user_hex`, `checksum_ok`, `relay_mask` sowie `relay1` bis `relay6`.

Measurement `fer1001_config` mit Tags `protokoll` und `anwenderadresse` sowie den Zählern `empfangsstoerungen`, `schaltbefehle`, `schalthandlungen` und `betriebsstunden_s`.

Beispielabfrage in Flux:

```flux
from(bucket: "home-power")
  |> range(start: -24h)
  |> filter(fn: (r) => r._measurement == "fer1001_telegram")
  |> filter(fn: (r) => r._field == "relay1")
```

## Betriebsarten

| Aufruf | Verhalten |
|---|---|
| `python3 fer1001.py` | Nur lauschen, Telegramme publizieren |
| `python3 fer1001.py --config` | Konfiguration lesen, dann lauschen |
| `python3 fer1001.py --sniff` | Nur stdout, kein MQTT und keine InfluxDB |

## Fehlersuche

**Keine Telegramme in `--sniff`**

- Port prüfen: `ls -l /dev/ttyUSB0`, Test mit `python3 -m serial.tools.miniterm /dev/ttyUSB0 9600`
- Lesekopf richtig ausgerichtet? Die IR-Diode muss direkt vor der Geräteschnittstelle sitzen
- Gerät sendet nur bei Schaltbefehlen – im Ruhezustand kommt nichts

**`Permission denied` auf `/dev/ttyUSB0`**

- udev-Regel aus Schritt 1 prüfen, oder Dienst als `root` laufen lassen
- Bei unprivilegierten Containern muss das Gerät über `pct set --dev0` durchgereicht sein

**`Hauptmenue nicht erreicht (Passwort?)`**

- `FER_PASSWORD` prüfen, Standard ist `1234`
- Debug-Anzeige muss eingeschaltet sein, das Skript erledigt das automatisch

**MQTT verbindet nicht**

- `MQTT_HOST` muss der Container-Name im Docker-Netz sein, nicht `localhost`
- Bei gesperrtem anonymem Zugriff `MQTT_USER` und `MQTT_PASS` setzen und den Benutzer in Mosquitto anlegen

**InfluxDB schreibt nicht**

- Token muss Schreibrecht auf den Bucket haben
- Org und Bucket im Skriptkopf gegen die InfluxDB-Instanz prüfen
- `docker compose logs influxdb` auf abgelehnte Writes kontrollieren

## Sicherheit

- `/etc/fer1001.env` enthält Token und Passwörter, deshalb `chmod 600`
- Der Dienst läuft mit `NoNewPrivileges`, `PrivateTmp` und `ProtectSystem=strict`
- Nur das Projektverzeichnis ist beschreibbar, der Rest des Systems read-only

## Dateien im Projekt

| Datei | Zweck |
|---|---|
| `fer1001.py` | Adapter, Telegrammdekoder, Konfigurationsleser |
| `fer1001.service` | systemd-Unit |
| `README.md` | Diese Anleitung |
