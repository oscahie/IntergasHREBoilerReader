# Intro

This project started as a fork of https://github.com/rixvet/IntergasBoilerReader adapted to work with my *Intergas Kombi Kompakt HRE 36/30* boiler, but it quickly grew up to a state where most of the code is new. 

Features:
- Reads and displays in the console most of the known data available for the HRE boiler (state, extra state and runtime stats commands).
- Reads the boiler settings (temperature settings, comfort mode and installer parameters) at startup and every 15 minutes. It never writes them.
- The most relevant data is published to an MQTT broker as sensors bundled in a boiler device that is auto-discovered by Home Assistant.
- Much improved error handling, data logging and reconnection logic.

![Home Assistant device for the boiler](https://raw.githubusercontent.com/oscahie/IntergasHREBoilerReader/trunk/home_assistant.png)

# Dependencies
```
pip3 install pyserial paho-mqtt
```
Note: Requires Python 3.9 or later.

# Connection to the boiler

You'll need a FTDI USB to TTL serial device (e.g. I purchased [this one](https://es.aliexpress.com/item/1005006445462581.html)) and wire it to the boiler's X5 connector (using an ATX 4 pin plug like [this one](https://es.aliexpress.com/item/1005006821754564.html?)) following this schema:

FTDI TTL | X5 Interface
---------|-------------
RX       | Rx
TX       | Tx
GND      | Gnd

With the VCC jumper set to 5v. Do NOT connect the VCC wire however or the boiler will trip.

# Usage

I run this on a Raspberry Pi 2B permanently mounted near the Intergas boiler.

Edit the MQTT details, host, port and client ID in the python script, and preferably create a new dedicated user in HA for this. Then find out the associated serial port for the USB device and run it, e.g.:

`python3 intergas_hre.py --mqtt-user <user> --mqtt-password <password> --port /dev/ttyUSB0`

The readings are redrawn in the console only when it is an interactive terminal (e.g. inside `screen`), so they don't flood the systemd journal. Add `--log-data` to also log every reading to `log_data.txt` and every MQTT publish to `log_mqtt.txt`; both are off by default because they write a lot to the SD card.

To keep the HA database small, fast-moving readings (temperatures, fan and pump speed, ionisation current, tap flow) are republished right away only when they change by more than a small step, or when they start or stop; smaller changes are sent at most a minute later. Discovery is republished whenever HA restarts (`homeassistant/status` goes `online`) or the broker connection is re-established.

If the boiler stops answering for 60 seconds, or the serial port disappears, the sensors are marked unavailable in HA instead of keeping their last values. After 5 failed reads in a row the serial port is closed and reopened, and if there is still no valid response after 10 minutes the script exits so systemd can restart it. If the MQTT connection drops 15 times within 30 minutes, or stays down for 5 minutes, the script also exits. Failed reconnection attempts are logged. On a clean stop (SIGTERM, Ctrl+C) the boiler is marked offline in HA right away.

The runtime stats (gas meters, hours, burner starts) are only accepted when two back-to-back reads agree (equal, or a counter a few steps ahead), and a counter that steps back or jumps further than the boiler could burn is held at its last value until the new value is read three times in a row. The responses carry no checksum, so this keeps a garbled read from showing up in HA as a meter reset.

The script supports the systemd watchdog: with `Type=notify` and `WatchdogSec=` systemd restarts it if the main loop ever hangs (e.g. on a wedged USB adapter).

For 24x7 running and launching automatically after booting, create a `systemd` service. Use the adapter's `/dev/serial/by-id/...` path rather than `/dev/ttyUSB0`, which can change to `ttyUSB1` if the adapter re-enumerates. Follow the output with `journalctl -fu intergas-boiler`, or stop the service and run the script by hand in a terminal to see the live readings.

`/etc/systemd/system/intergas-boiler.service`

```
[Unit]
Description=Intergas HRE Boiler Monitoring
Wants=network-online.target
After=network-online.target
StartLimitIntervalSec=0

[Service]
User=pi
WorkingDirectory=/home/pi/IntergasHREBoilerReader
Type=notify
ExecStart=/usr/bin/python3 /home/pi/IntergasHREBoilerReader/intergas_hre.py --mqtt-user <user> --mqtt-password <password> --port /dev/serial/by-id/usb-FTDI_FT232R_USB_UART_<serial>-if00-port0
WatchdogSec=90
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

If you prefer to keep running it inside `screen`, add `NotifyAccess=all` so systemd accepts the watchdog pings from the Python process.

# Tests

`python3 -m unittest discover -s tests`

For 24x7 runnning and launching automatically after booting I created a new `systemd` service and rely on `screen` to handle persistent sessions that I can attach to if needed.

`/etc/systemd/system/intergas-boiler.service`

```
[Unit]
Description=Intergas HRE Boiler Monitoring
After=network.target

[Service]
User=pi
WorkingDirectory=/home/pi/IntergasHREBoilerReader
Type=simple
ExecStart=/usr/bin/screen -DmS boiler /usr/bin/python3 /home/pi/IntergasHREBoilerReader/intergas_hre.py --mqtt-user <user> --mqtt-password <password> --port /dev/ttyUSB0
ExecStop=/usr/bin/screen -S boiler -X quit
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```