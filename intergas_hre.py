#!/usr/bin/env python
import argparse
import serial
import logging
import sys
import time
import json
import math
import os
import signal
import socket
import paho.mqtt.client as mqtt
from struct import *
from logging.handlers import RotatingFileHandler

# MQTT Settings (defaults; each can be overridden with a command line option or an INTERGAS_* environment variable)
MQTT_BROKER = "homeassistant.local"
MQTT_PORT = 1883
MQTT_CLIENT_ID = "intergas_boiler"
MQTT_DISCOVERY_PREFIX = "homeassistant"

DEVICE_ID = "intergas_boiler"
DEVICE_NAME = "Intergas Boiler"
DEVICE_MODEL = "Kombi Kompakt HRE 36/30"
DEVICE_MANUFACTURER = "Intergas"

MQTT_BASE_TOPIC = f"boiler/{DEVICE_ID}"

LOG_FILE = "log.txt"
LOG_FILE_MQTT = "log_mqtt.txt"
LOG_FILE_DATA = "log_data.txt"

STALE_AFTER = 60                # seconds without a valid status read before marking the boiler offline
MQTT_MAX_DISCONNECTS = 15       # exit (and let systemd restart us) after this many disconnects...
MQTT_DISCONNECT_WINDOW = 1800   # ...within this many seconds
MQTT_MAX_OFFLINE = 300          # exit (and let systemd restart us) after this many seconds without a broker connection
SETTINGS_INTERVAL = 900         # seconds between reads of the boiler settings (V?)
# Fast-moving measurements are republished early only when they move at least this much; smaller changes still go
# out after PUBLISH_MAX_AGE seconds. This cuts the HA recorder writes several times without hiding real changes.
PUBLISH_DEADBAND = {
    "flow_temp": 0.2,
    "return_temp": 0.2,
    "hot_water_temp": 0.2,
    "fan_speed": 100,
    "ionisation_current": 0.2,
    "tap_flow": 0.2,
    "pump_speed": 5,
}
PUBLISH_MAX_AGE = 60
SERIAL_REOPEN_AFTER = 5         # close and reopen the serial port after this many failed status reads in a row
SERIAL_MAX_DEAD = 600           # exit (and let systemd restart us) after this many seconds without a valid status read
MAX_UNEXPECTED_ERRORS = 3       # exit after this many unexpected errors in a row, so a bug doesn't loop silently

SENSORS = {
    "flow_temp": {
        "name": "Flow Temperature",
        "device_class": "temperature",
        "unit_of_measurement": "°C",
        "state_class": "measurement"
    },
    "return_temp": {
        "name": "Return Temperature",
        "device_class": "temperature",
        "unit_of_measurement": "°C",
        "state_class": "measurement"
    },
    "hot_water_temp": {
        "name": "Hot Water Temperature",
        "device_class": "temperature",
        "unit_of_measurement": "°C",
        "state_class": "measurement"
    },
    "temp_setpoint": {
        "name": "Temperature Setpoint",
        "device_class": "temperature",
        "unit_of_measurement": "°C",
        "state_class": "measurement"
    },
    "fan_speed": {
        "name": "Burner Fan Speed",
        "device_class": None,
        "unit_of_measurement": "rpm",
        "state_class": "measurement"
    },
    "pump_speed": {
        "name": "Pump Speed",
        "device_class": None,
        "unit_of_measurement": "%",
        "state_class": "measurement",
        "suggested_display_precision": 0,
        "icon": "mdi:pump"
    },
    "status": {
        "name": "Status",
        "device_class": None,
        "unit_of_measurement": None,
        "state_class": None
    },
    "gas_meter_heating": {
        "name": "Gas meter (heating)",
        "device_class": "gas",
        "unit_of_measurement": "m³",
        "state_class": "total_increasing",
        "icon": "mdi:meter-gas",
        "suggested_display_precision": 3
    },
    "gas_meter_hot_water": {
        "name": "Gas meter (hot water)",
        "device_class": "gas",
        "unit_of_measurement": "m³",
        "state_class": "total_increasing",
        "icon": "mdi:meter-gas",
        "suggested_display_precision": 3
    },
    "ionisation_current": {
        "name": "Ionisation Current",
        "device_class": None,
        "unit_of_measurement": "µA",
        "state_class": "measurement",
        "suggested_display_precision": 2
    },
    "alarm_status": {
        "name": "Alarm Status",
        "device_class": None,
        "unit_of_measurement": None,
        "state_class": None,
        "icon": "mdi:alert-circle-outline"
    },
    "low_water_pressure": {
        "name": "Low Water Pressure",
        "device_class": None,
        "unit_of_measurement": None,
        "state_class": None,
        "icon": "mdi:water-off"
    },
    "fault_code": {
        "name": "Fault Code",
        "device_class": None,
        "unit_of_measurement": None,
        "state_class": None,
        "icon": "mdi:alert"
    },
    "heating_hours": {
        "name": "Heating Hours",
        "device_class": "duration",
        "unit_of_measurement": "h",
        "state_class": "total_increasing",
        "icon": "mdi:clock"
    },
    "hot_water_hours": {
        "name": "Hot Water Hours",
        "device_class": "duration",
        "unit_of_measurement": "h",
        "state_class": "total_increasing",
        "icon": "mdi:clock"
    },
    "tap_flow": {
        "name": "Tap Flow",
        "device_class": None,
        "unit_of_measurement": "L/min",
        "state_class": "measurement",
        "icon": "mdi:water-pump"
    },
    "using_gas": {
        "name": "Using Gas",
        "device_class": None,
        "unit_of_measurement": None,
        "state_class": None,
        "icon": "mdi:gas-burner"
    }
}

# Entities added later get a prefixed unique_id so they can't clash with other MQTT devices in HA. The original
# ones above keep their bare unique_ids: changing them would orphan their history and Energy statistics.
def add_entity(sensor_id, name, component="sensor", diagnostic=False, enabled=True, **config):
    config.update({"name": name, "component": component, "unique_id": f"{DEVICE_ID}_{sensor_id}"})
    if component == "binary_sensor":
        config.update({"payload_on": "True", "payload_off": "False"})
    if diagnostic:
        config["entity_category"] = "diagnostic"
    if not enabled:
        config["enabled_by_default"] = False
    SENSORS[sensor_id] = config

add_entity("gas_valve", "Burner", "binary_sensor", icon="mdi:fire")
add_entity("pump", "Pump", "binary_sensor", device_class="running", icon="mdi:pump")
add_entity("tap_switch", "Hot Water Demand", "binary_sensor", device_class="running", icon="mdi:faucet")
add_entity("room_thermostat", "Heating Demand", "binary_sensor", device_class="heat")
add_entity("three_way_valve", "Three-Way Valve", "binary_sensor", diagnostic=True, enabled=False)
add_entity("opentherm", "OpenTherm", "binary_sensor", diagnostic=True, enabled=False)
add_entity("burner_block", "Burner Block", "binary_sensor", device_class="problem", diagnostic=True, enabled=False)
add_entity("gas_meter_total", "Gas meter (total)", device_class="gas", unit_of_measurement="m³",
           state_class="total_increasing", icon="mdi:meter-gas", suggested_display_precision=3)
add_entity("burner_start_count_heating", "Burner Starts (heating)", diagnostic=True,
           state_class="total_increasing", icon="mdi:counter")
add_entity("burner_start_count_hot_water", "Burner Starts (hot water)", diagnostic=True,
           state_class="total_increasing", icon="mdi:counter")
add_entity("ignition_failed", "Failed Ignitions", diagnostic=True, state_class="total_increasing", icon="mdi:fire-alert")
add_entity("flame_lost", "Flame Losses", diagnostic=True, state_class="total_increasing", icon="mdi:fire-off")
add_entity("reset_count", "Resets", diagnostic=True, enabled=False, state_class="total_increasing", icon="mdi:restart")
add_entity("line_power_connected_hours", "Powered Hours", diagnostic=True, enabled=False, device_class="duration",
           unit_of_measurement="h", state_class="total_increasing")
add_entity("line_power_connected_count", "Power-Ups", diagnostic=True, enabled=False, state_class="total_increasing",
           icon="mdi:power-plug")
add_entity("status_code", "Status Code", diagnostic=True, enabled=False, icon="mdi:numeric")
add_entity("heat_exchanger_temp", "Heat Exchanger Temperature", diagnostic=True, enabled=False,
           device_class="temperature", unit_of_measurement="°C", state_class="measurement")
add_entity("outside_temp", "Outside Temperature", enabled=False, device_class="temperature",
           unit_of_measurement="°C", state_class="measurement")
add_entity("fan_speed_setpoint", "Burner Fan Speed Setpoint", diagnostic=True, enabled=False,
           unit_of_measurement="rpm", state_class="measurement")

# Layout of the V? response: one signed byte per setting, in this order. The order comes from the
# community reverse engineering of Intergas' IDS software and matches the iC3 parameter list for the HRE.
# The iC3-only parameters (3., 5., c., L, O., P., q) are not part of this response, see BOILER_SETTINGS_V1.
# Entries with a name are published to HA; installer parameters keep their manual code in the name.
BOILER_SETTINGS = [
    ("heater_on", None, None),
    ("comfort_mode", "Hot Water Comfort Mode", None),
    ("ch_set_max", "Max Heating Temperature Setting", "°C"),
    ("dhw_set", "Hot Water Temperature Setting", "°C"),
    ("eco_days", "Eco Days", None),
    ("comfort_set", None, None),
    ("dhw_at_night", None, None),
    ("ch_at_night", None, None),
    ("installer_param_1", "Param 1 - Installation Type", None),
    ("installer_param_2", "Param 2 - Heating Pump Mode", None),
    ("installer_param_3", "Param 3 - Max Heating Power", "%"),
    ("installer_param_4", "Param 4 - Max Hot Water Power", "%"),
    ("installer_param_5", "Param 5 - Heating Curve Min Flow Temperature", "°C"),
    ("installer_param_6", "Param 6 - Heating Curve Min Outside Temperature", "°C"),
    ("installer_param_7", "Param 7 - Heating Curve Max Outside Temperature", "°C"),
    ("installer_param_8", "Param 8 - Pump Post-Run Time", "min"),
    ("installer_param_9", "Param 9 - Pump Post-Run Time After Hot Water", "min"),
    ("installer_param_A", "Param A - X2 Pin 5 Output", None),
    ("installer_param_b", None, None),   # not used
    ("installer_param_C", "Param C - Heating Pump Modulation", None),
    ("installer_param_c", "Param c - Min Heating Power", "%"),
    ("installer_param_d", "Param d - Min Hot Water Power", "%"),
    ("installer_param_E", "Param E - Min Flow Temperature on OpenTherm Demand", "°C"),
    ("installer_param_E_dot", "Param E. - OpenTherm Response", None),
    ("installer_param_F", "Param F - Fan Speed During Heating Ignition", "%"),
    ("installer_param_H", "Param H - Max Fan Speed", None),
    ("installer_param_n", "Param n - Max Flow Setpoint as System Boiler", "°C"),
    ("installer_param_o", "Param o - Heating Demand Delay After Hot Water", "min"),
    ("installer_param_P", "Param P - Anti-Cycle Time", "min"),
    ("installer_param_r", "Param r - Heating Curve Coefficient", None),
    ("installer_param_F_dot", "Param F. - Fan Speed During Hot Water Ignition", "%"),
]

# iC3-only parameters in the V1 response, as (byte, id, name, unit). Located by changing each parameter on the
# display and re-reading; L, n. and q are still unknown. 3. and c. read 100 where the display shows 99.
BOILER_SETTINGS_V1 = [
    (6, "installer_param_O_dot", "Param O. - Heating Demand Delay", "min"),
    (16, "installer_param_5_dot", "Param 5. - Max Heating Temperature for User", "°C"),
    (19, "installer_param_c_dot", "Param c. - Min Pump Power", "%"),
    (20, "installer_param_3_dot", "Param 3. - Max Pump Power", "%"),
    (21, "installer_param_P_dot", "Param P. - Hot Water Output Value", None),
]

SETTINGS_SENSOR_IDS = set()   # published under a separate "settings" device so the boiler device stays short

for setting_id, name, unit in BOILER_SETTINGS + [(i, n, u) for _, i, n, u in BOILER_SETTINGS_V1]:
    if name:
        SETTINGS_SENSOR_IDS.add(setting_id)
        SENSORS[setting_id] = {
            "name": name,
            "device_class": "temperature" if unit == "°C" else None,
            "unit_of_measurement": unit,
            "state_class": None,
            "icon": "mdi:cog"
        }
        if setting_id.startswith("installer_"):
            SENSORS[setting_id]["entity_category"] = "diagnostic"

class MQTTHandler:
    def __init__(self, mqtt_user, mqtt_password, tls=False, ca_cert=None):
        logger.info("Initializing MQTT client...")
        self.client = mqtt.Client(
            client_id=MQTT_CLIENT_ID,
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            reconnect_on_failure=True
        )
        if mqtt_user:
            self.client.username_pw_set(mqtt_user, mqtt_password)
        if tls:
            self.client.tls_set(ca_certs=ca_cert)   # system CA store when ca_cert is None
        self.client.on_connect = self.on_connect
        self.client.on_disconnect = self.on_disconnect
        self.client.on_connect_fail = self.on_connect_fail
        self.client.will_set(f"{MQTT_BASE_TOPIC}/status", "offline", retain=True)
        self.client.reconnect_delay_set(min_delay=1, max_delay=300)
        self.client.max_queued_messages_set(200)    # never let the outgoing queue grow without bound
        self.client.on_message = self.on_message
        # self.client.enable_logger(logger)

        self.available = False
        self.disconnect_times = []
        self.disconnected_since = None
        self.cached_sensor_values = {}  # sensor_id -> (value, payload, monotonic time) last published

    def connect(self):
        try:
            self.client.connect(MQTT_BROKER, MQTT_PORT)
            self.client.loop_start()
        except Exception as e:
            logger.error(f"MQTT Connection failed: {str(e)}")
            sys.exit(1)

    def on_connect(self, client, userdata, flags, rc, properties=None):
        if rc == 0:
            logger.info("Connected to MQTT broker successfully")
            self.disconnected_since = None
            # Clear cached values on reconnect to force republishing sensor states
            self.cached_sensor_values = {}

            # Republish discovery on every connect and whenever HA comes back online, so the entities return even
            # if the broker lost its retained messages
            self.client.subscribe(f"{MQTT_DISCOVERY_PREFIX}/status")
            self.setup_discovery()
            self.publish_availability()
        else:
            logger.error(f"Connection to MQTT broker failed with result code {rc}")

    def on_message(self, client, userdata, message):
        if message.topic == f"{MQTT_DISCOVERY_PREFIX}/status" and message.payload == b"online":
            logger.info("Home Assistant came online, republishing discovery and states")
            self.cached_sensor_values = {}
            self.setup_discovery()
            self.publish_availability()

    def on_disconnect(self, client, userdata, disconnect_flags, reason_code, properties):
        logger.info(f"Disconnected from MQTT broker: {reason_code}")
        self.disconnect_times.append(time.monotonic())
        if self.disconnected_since is None:
            self.disconnected_since = time.monotonic()

    def on_connect_fail(self, client, userdata):
        logger.warning("Reconnecting to MQTT broker failed, retrying")

    def is_flapping(self):
        """True when the MQTT connection keeps dropping (only a process restart has fixed this before)"""
        cutoff = time.monotonic() - MQTT_DISCONNECT_WINDOW
        self.disconnect_times = [t for t in self.disconnect_times if t > cutoff]
        return len(self.disconnect_times) >= MQTT_MAX_DISCONNECTS

    def is_stuck_offline(self):
        """True when the broker connection has been down too long (e.g. the broker hostname stopped resolving)"""
        return self.disconnected_since is not None and time.monotonic() - self.disconnected_since >= MQTT_MAX_OFFLINE

    def publish_availability(self):
        self.client.publish(f"{MQTT_BASE_TOPIC}/status", "online" if self.available else "offline", retain=True, qos=1)

    def shutdown(self):
        """Mark the boiler offline and disconnect cleanly (the broker only sends the last will on an unclean drop)"""
        self.available = False
        try:
            self.client.publish(f"{MQTT_BASE_TOPIC}/status", "offline", retain=True, qos=1).wait_for_publish(timeout=3)
        except Exception as e:
            logger.warning(f"Could not publish offline status on shutdown: {e}")
        self.client.disconnect()
        self.client.loop_stop()

    def set_available(self, available):
        """Mark boiler data as (un)available in HA so stale values are not shown as current"""
        if available != self.available:
            self.available = available
            logger.info(f"Boiler data {'available' if available else 'unavailable'}")
            self.publish_availability()

    def setup_discovery(self):
        """Setup device and sensors discovery"""
        device_info = {
            "identifiers": [DEVICE_ID],
            "name": DEVICE_NAME,
            "model": DEVICE_MODEL,
            "manufacturer": DEVICE_MANUFACTURER
        }
        settings_device_info = {
            "identifiers": [f"{DEVICE_ID}_settings"],
            "name": f"{DEVICE_NAME} Settings",
            "model": DEVICE_MODEL,
            "manufacturer": DEVICE_MANUFACTURER,
            "via_device": DEVICE_ID
        }

        # Register sensors
        for sensor_id, entity in SENSORS.items():
            config = {key: value for key, value in entity.items() if key != "component"}
            config.setdefault("unique_id", sensor_id)
            config["device"] = settings_device_info if sensor_id in SETTINGS_SENSOR_IDS else device_info
            config["state_topic"] = f"{MQTT_BASE_TOPIC}/{sensor_id}/state"
            config["availability_topic"] = f"{MQTT_BASE_TOPIC}/status"
            component = entity.get("component", "sensor")

            self.client.publish(
                f"{MQTT_DISCOVERY_PREFIX}/{component}/{DEVICE_ID}/{sensor_id}/config",
                json.dumps(config),
                retain=True
            )

    def should_publish(self, sensor_id, value, payload, now):
        last = self.cached_sensor_values.get(sensor_id)
        if last is None:
            return True
        last_value, last_payload, last_time = last
        if payload == last_payload:
            return False
        deadband = PUBLISH_DEADBAND.get(sensor_id)
        if deadband is None or not isinstance(value, (int, float)) or not isinstance(last_value, (int, float)) \
                or isinstance(value, bool) or math.isnan(value) or math.isnan(last_value):
            return True
        if (value == 0) != (last_value == 0):   # burner, pump and tap starting or stopping go out immediately
            return True
        return abs(value - last_value) >= deadband or now - last_time >= PUBLISH_MAX_AGE

    def publish_data(self, data):
        """Publish boiler data to MQTT topics when values change"""
        if not self.client.is_connected():
            return  # on_connect clears the cache, so everything is republished after reconnecting
        now = time.monotonic()
        for sensor_id in SENSORS.keys():
            if sensor_id not in data:
                logger.error(f"Missing data for sensor '{sensor_id}'")
                continue

            value = data[sensor_id]
            topic = f"{MQTT_BASE_TOPIC}/{sensor_id}/state"

            # HA's MQTT sensor treats the payload "None" as unknown; "nan" would be rejected by numeric sensors
            payload = "None" if isinstance(value, float) and math.isnan(value) else str(value)
            if not self.should_publish(sensor_id, value, payload, now):
                continue
            try:
                # QoS 0 is enough for states: they are retained, and everything is republished after a reconnect
                result = self.client.publish(topic, payload, qos=0, retain=True)
                if result.rc == mqtt.MQTT_ERR_SUCCESS:
                    self.cached_sensor_values[sensor_id] = (value, payload, now)
                    if mqtt_logger:
                        mqtt_logger.debug(f"{topic}: {payload}")
                else:
                    logger.error(f"Failed to publish to {topic}: {result.rc}")
            except Exception as e:
                logger.error(f"Error publishing to {topic}: {str(e)}")  # bad payload, etc

## Data parsing

def convert_to_signed_word(msb, lsb):
    """Convert MSB/LSB bytes to signed 16-bit integer"""
    word = (msb << 8 | lsb)
    if word > 32767:
        word -= 65536
    return word

def getFloat(msb, lsb):
    word = convert_to_signed_word(msb, lsb)
    return float(word) / 100.0

def get_uint(*msb_first):
    """Unsigned integer from bytes given most significant first. Counters never go negative, so a set top bit
    is part of the value, not a sign."""
    value = 0
    for b in msb_first:
        value = (value << 8) | b
    return value

def getTemp(msb, lsb):
    word = convert_to_signed_word(msb, lsb)
    if word <= -5100 or word == 32767:  # 32767 is SHRT_MAX
        # Intergas gives -5100 for disconnected sensors
        return float('nan')
    return float(word) / 100.0

def getInt(msb, lsb):
    word = convert_to_signed_word(msb, lsb)
    return int(word)

def get_bool(data, bit):
    return bool(data & (1 << bit))

# Byte 24 of the S? response holds the boiler's operating mode (which demand it is serving), not the digit on
# its service display. Intergas' own gateway exports the same value as displ_code; the codes not seen on this
# boiler take their meaning from incomfort-client, which decodes that gateway for Home Assistant.
STATUS_CODES = {
    0: "Central Heating active",            # heat demand over OpenTherm
    15: "Hot water storage heating",        # external storage tank ("boiler ext")
    24: "Frost protection",
    37: "Central Heating active",           # RF thermostat demand
    51: "Hot water ramp down",
    85: "Sensor test",
    102: "Central Heating health-check",    # anti-blockade run once every 24 hours
    103: "Central Heating waiting",
    104: "Central Heating low load",
    106: "Heat pump error recovery",
    126: "Idle",
    127: "Off",
    153: "Hot water storage ramp down",
    170: "Service mode",
    204: "Hot water active",
    230: "Central Heating starting",
    231: "Central Heating ramp down",       # water recirculation after each heating period
    240: "Hot water storage heating",       # internal storage tank ("boiler int")
    255: "Buffer heating",
}

# Modes in which the boiler heats tap water. Its setpoint then follows the hot water demand instead of the
# heating circuit, so it is published as 0 (no heating setpoint).
HOT_WATER_STATUS_CODES = {15, 51, 153, 204, 240}

seen_status_codes = set()

def describe_status(displ_code, gas_valve, fan_speed, tap_switch):
    """Map the mode in byte 24 to text, logging each code the first time it is seen with the burner flags"""
    if displ_code not in seen_status_codes:
        seen_status_codes.add(displ_code)
        logger.info(f"Status code {displ_code} seen (gas valve {gas_valve}, fan {fan_speed} rpm, tap {tap_switch})")
    return STATUS_CODES.get(displ_code, f"Unknown ({displ_code})")

def parse_status_response(s):
    heat_exchanger_temp = getTemp(s[1],s[0])    # not 100% sure it's heat exchanger, could be flue gas temp
    flow_temp = getTemp(s[3], s[2])
    return_temp = getTemp(s[5], s[4])
    hot_water_temp = getTemp(s[7], s[6])
    t5 = getTemp(s[9], s[8])                     # boiler temp (?)
    outside_temp = getTemp(s[11], s[10])
    water_pressure = getFloat(s[13], s[12])
    temp_setpoint = getFloat(s[15], s[14])
    fan_speed_setpoint = getInt(s[17], s[16])
    fan_speed = getInt(s[19], s[18])
    fan_pwm = getFloat(s[21], s[20]) * 10        # watts?
    ionisation_current = getFloat(s[23], s[22])
    displ_code = s[24]

    # TO-DO: What's on byte 25?

    # bit flags from byte 26
    gp_switch = get_bool(s[26], 0)
    tap_switch = get_bool(s[26], 1)
    roomtherm = get_bool(s[26], 2)
    pump = get_bool(s[26], 3)
    three_way_valve = get_bool(s[26], 4)
    alarm_status = get_bool(s[26], 5)
    ch_cascade_relay = get_bool(s[26], 6)
    opentherm = get_bool(s[26], 7)

    # TO-DO: What are the flags for byte 27 beyond fault code?

    # bit flags from byte 28
    gas_valve = get_bool(s[28], 0)
    spark = get_bool(s[28], 1)
    ionisation_signal = get_bool(s[28], 2)
    opentherm_disabled = get_bool(s[28], 3)
    low_water_pressure = get_bool(s[28], 4)
    pressure_sensor = get_bool(s[28], 5)
    burner_block = get_bool(s[28], 6)
    gradient_flag = get_bool(s[28], 7)

    if not pressure_sensor:
        water_pressure = float('nan')

    if get_bool(s[27], 7):
        # last known fault code
        fault_code = prettify_fault_code(s[29])
    else:
        fault_code = "No fault"

    # Outside temp sensor may not be connected (getTemp already gives NaN for the usual "missing" values)
    if outside_temp < -50:
        outside_temp = float('nan')

    status = describe_status(displ_code, gas_valve, fan_speed, tap_switch)

    if displ_code in HOT_WATER_STATUS_CODES:
        temp_setpoint = 0.0

    # determine gas consumption source to facilitate creating template sensors in HA
    using_gas = "false"
    if gas_valve:
        if tap_switch:
            using_gas = "hotwater"
        else:
            using_gas = "heating"

    return {
        'status': status,
        'status_code': displ_code,
        'temp_setpoint': round(temp_setpoint, 1),
        'flow_temp': round(flow_temp, 1),
        'return_temp': round(return_temp, 1),
        'hot_water_temp': round(hot_water_temp, 1),
        'heat_exchanger_temp': round(heat_exchanger_temp, 1),
        'outside_temp': round(outside_temp, 1),
        't5': round(t5, 1),
        'fan_speed': fan_speed,
        'fan_speed_setpoint': fan_speed_setpoint,
        'fan_pwm': fan_pwm,
        'pump': pump,
        'gas_valve': gas_valve,
        'spark': spark,
        'ionisation_current': ionisation_current,
        'alarm_status': alarm_status,
        'fault_code': fault_code,
        'pressure_sensor': pressure_sensor,
        'pressure': water_pressure,
        'low_water_pressure': low_water_pressure,
        'gp_switch': gp_switch,
        'tap_switch': tap_switch,
        'opentherm': opentherm,
        'room_thermostat': roomtherm,
        'three_way_valve': three_way_valve,
        'ch_cascade_relay': ch_cascade_relay,
        'ionisation_signal': ionisation_signal,
        'opentherm_disabled': opentherm_disabled,
        'burner_block': burner_block,
        'gradient_flag': gradient_flag,
        'using_gas': using_gas,
        'byte_26_flags': f"{bin(s[26])[2:].zfill(8)}",
        'byte_27_flags': f"{bin(s[27])[2:].zfill(8)}",
        'byte_28_flags': f"{bin(s[28])[2:].zfill(8)}"
    }

def parse_status_extra_response(s):
    tap_flow = getFloat(s[1], s[0])
    pump_speed = int((200 - int(s[2])) / 2)   # percentage speed 0-100

    return {
        'tap_flow': tap_flow,
        'pump_speed': pump_speed
    }

def parse_stats_response(s):
    line_power_connected_hours = get_uint(s[30], s[1], s[0])
    line_power_connected_count = get_uint(s[3], s[2])
    heating_hours = get_uint(s[5], s[4])
    hot_water_hours = get_uint(s[7], s[6])
    burner_start_count_heating = get_uint(s[31], s[9], s[8])
    ignition_failed = get_uint(s[11], s[10])
    flame_lost = get_uint(s[13], s[12])
    reset_count = get_uint(s[15], s[14])
    gas_meter_heating = get_uint(s[19], s[18], s[17], s[16]) / 10000     # m3
    gas_meter_hot_water = get_uint(s[23], s[22], s[21], s[20]) / 10000   # m3
    water_meter = get_uint(s[28], s[25], s[24]) / 10000                  # m3?
    burner_start_count_hot_water = get_uint(s[29], s[27], s[26])

    return {
        'line_power_connected_hours': line_power_connected_hours,
        'line_power_connected_count': line_power_connected_count,
        'heating_hours': heating_hours,
        'hot_water_hours': hot_water_hours,
        'burner_start_count_heating': burner_start_count_heating,
        'burner_start_count_hot_water': burner_start_count_hot_water,
        'gas_meter_heating': gas_meter_heating,
        'gas_meter_hot_water': gas_meter_hot_water,
        'water_meter': water_meter,
        'ignition_failed': ignition_failed,
        'flame_lost': flame_lost,
        'reset_count': reset_count
    }

def parse_settings_response(s):
    data = {setting_id: s[i] - 256 if s[i] > 127 else s[i] for i, (setting_id, _, _) in enumerate(BOILER_SETTINGS)}
    data['comfort_mode'] = {0: "Off", 1: "On"}.get(data['comfort_mode'], data['comfort_mode'])   # eco not confirmed yet
    return data

def parse_settings_v1_response(s):
    return {setting_id: s[i] - 256 if s[i] > 127 else s[i] for i, setting_id, _, _ in BOILER_SETTINGS_V1}

def prettify_key(key):
    return ' '.join(word.capitalize() for word in key.split('_'))

def prettify_fault_code(code):
    fault_codes = {
        0: "F000 - Sensor defect",
        1: "F001 - Temperature too high during central heating demand",
        2: "F002 - Temperature too high during domestic hot water (DHW) demand",
        3: "F003 - Flue gas temperature too high",
        4: "F004 - No flame during startup",
        5: "F005 - Flame disappears during operation",
        6: "F006 - Flame simulation error",
        7: "F007 - No or insufficient ionisation flow",
        8: "F008 - Fan speed incorrect",
        9: "F009 - Burner controller has internal fault",
        10: "F010 - Sensor fault",
        11: "F011 - Sensor fault",
        12: "F012 - Sensor 5 fault",
        14: "F014 - Mounting fault sensor",
        15: "F015 - Mounting fault sensor S1",
        16: "F016 - Mounting fault S3",
        18: "F018 - Flue and/or air supply duct is blocked",
        19: "F019 - BMM error",
        27: "F027 - Short circuit of outdoor",
        28: "F028 - Reset error",
        29: "F029 - Gas valve error",
        30: "F030 - Sensor S3 fault",
        31: "F031 - Sensor fault S1"
    }
    return fault_codes.get(code, f"Unknown fault code: {code}")

def display_readings(data):
    print("\033[2J\033[H")  # Clear screen and move cursor to top
    for key, value in data.items():
        pretty_key = prettify_key(key)
        if isinstance(value, float):
            print(f"{pretty_key}: {value:.1f}")
        elif isinstance(value, bool):
            print(f"{pretty_key}: {'ON' if value else 'OFF'}")
        else:
            print(f"{pretty_key}: {value}")
    print("\nPress Ctrl+C to stop...")

def query(ser, command):
    """Send a command and read its 32-byte response, discarding leftovers from earlier partial responses"""
    if command.startswith(b'P'):
        # 'P' + index + value writes a boiler parameter; this script only reads
        raise ValueError(f"Refusing to send write command {command!r}")
    ser.reset_input_buffer()
    ser.write(command)
    return ser.read(32)

# Largest change between two back-to-back HN reads that still counts as the same reading. The gas counters
# advance in 0.1 L steps, a few per second at full power, so two reads ~0.1 s apart can legitimately differ a
# little; a torn read is off by 256 steps (0.0256 m3) or more.
STATS_READ_TOLERANCE = {'gas_meter_heating': 0.005, 'gas_meter_hot_water': 0.005, 'water_meter': 0.005}

def stats_consistent(first, second):
    """True when two decoded HN reads agree: every counter equal, or moved forward by no more than its tolerance"""
    for key in MONOTONIC_COUNTERS:
        step = second[key] - first[key]
        if step < 0 or step > STATS_READ_TOLERANCE.get(key, 1):
            return False
    return True

def query_stats(ser, attempts=4):
    """Read HN until two consecutive responses agree, and return the later one decoded, or None.

    The responses carry no checksum, and the boiler can send a multi-byte counter while it is incrementing it,
    so a single read can mix old and new bytes (e.g. 7.4751 -> 7.4496 m3 for one read). Two agreeing reads in
    a row rule that out."""
    previous = None
    for _ in range(attempts):
        data = query(ser, b'HN\r')
        if len(data) != 32:
            previous = None
            continue
        stats = parse_stats_response(data)
        if previous is not None:
            if stats_consistent(previous[1], stats):
                return stats
            logger.debug(f"HN responses disagree: {previous[0].hex()} vs {data.hex()}")
        previous = (data, stats)
    return None

# Counters from HN that HA stores as total_increasing: a decrease is taken as a meter reset and corrupts the
# long-term statistics, so a decrease, or a jump larger than the boiler could burn between two reads, is held
# back until the same value has been read COUNTER_CONFIRM_READS times in a row.
MONOTONIC_COUNTERS = ('gas_meter_heating', 'gas_meter_hot_water', 'water_meter', 'heating_hours', 'hot_water_hours',
                      'line_power_connected_hours', 'line_power_connected_count', 'burner_start_count_heating',
                      'burner_start_count_hot_water', 'ignition_failed', 'flame_lost', 'reset_count')
COUNTER_MAX_STEP = {'gas_meter_heating': 1.0, 'gas_meter_hot_water': 1.0}   # m3 between two HN reads (~4 m3/h at full power)
COUNTER_CONFIRM_READS = 3

class CounterGuard:
    """Keeps published counters from stepping back or jumping on a bad read, while still following a real reset"""
    def __init__(self):
        self.accepted = {}
        self.pending = {}

    def filter(self, stats):
        out = dict(stats)
        for key in MONOTONIC_COUNTERS:
            if key not in stats:
                continue
            new, last = stats[key], self.accepted.get(key)
            if last is not None and (new < last or new - last > COUNTER_MAX_STEP.get(key, math.inf)):
                value, seen = self.pending.get(key, (None, 0))
                seen = seen + 1 if value == new else 1
                if seen < COUNTER_CONFIRM_READS:
                    if seen == 1:
                        logger.warning(f"Holding {key} at {last}: read {new}")
                    self.pending[key] = (new, seen)
                    out[key] = last
                    continue
                logger.warning(f"Accepting {key} = {new} after {seen} identical reads (was {last})")
            self.pending.pop(key, None)
            self.accepted[key] = new
        return out

def sd_notify(message):
    """Send a status to systemd (Type=notify / WatchdogSec) without needing the systemd Python package"""
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return
    if address.startswith("@"):
        address = "\0" + address[1:]   # abstract socket namespace
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.connect(address)
            sock.sendall(message.encode())
    except OSError as e:
        logger.warning(f"Could not notify systemd: {e}")

def check_serial_dead(last_good_read):
    if time.monotonic() - last_good_read >= SERIAL_MAX_DEAD:
        logger.error(f"No valid response from the boiler for {SERIAL_MAX_DEAD} seconds, exiting so systemd restarts the service")
        sys.exit(2)

def get_packet(mqtt_handler, port, show_readings, log_data):
    last_stats_time = -math.inf
    last_settings_time = -math.inf
    parsed_status_data = {}
    parsed_status_extra_data = {}
    parsed_stats_data = {}
    parsed_settings_data = {}
    counter_guard = CounterGuard()
    last_good_read = time.monotonic()   # monotonic: the Pi has no RTC and its clock jumps when NTP syncs
    unexpected_errors = 0
    sd_notify("READY=1")

    while True:  # outer serial reconnection loop
        try:
            # write_timeout: a wedged USB adapter can otherwise block write() forever
            # exclusive: refuse to share the port with a second instance
            with serial.Serial(port, 9600, timeout=2, write_timeout=2, exclusive=True) as ser:
                logger.info(f"Connected to {port}")
                failed_reads = 0
                while True:
                    sd_notify("WATCHDOG=1")
                    if mqtt_handler.is_flapping():
                        logger.error("MQTT connection keeps dropping, exiting so systemd restarts the service")
                        sys.exit(1)
                    if mqtt_handler.is_stuck_offline():
                        logger.error(f"No MQTT connection for {MQTT_MAX_OFFLINE} seconds, exiting so systemd restarts the service")
                        sys.exit(1)

                    # Retrieve status
                    data = query(ser, b'S?\r')
                    if len(data) == 32:
                        parsed_status_data = parse_status_response(data)
                        last_good_read = time.monotonic()
                        failed_reads = 0
                    else:
                        failed_reads += 1
                        logger.error(f"Unexpected status response received: {len(data)} bytes ({failed_reads} in a row)")
                        if time.monotonic() - last_good_read >= STALE_AFTER:
                            mqtt_handler.set_available(False)
                        check_serial_dead(last_good_read)
                        if failed_reads >= SERIAL_REOPEN_AFTER:
                            raise serial.SerialException(f"{failed_reads} failed status reads in a row")
                        time.sleep(2)
                        continue

                    # Retrieve status extra
                    data = query(ser, b'S2\r')
                    if len(data) == 32:
                        parsed_status_extra_data = parse_status_extra_response(data)
                    else:
                        logger.error(f"Unexpected status extra response received: {len(data)} bytes")

                    # Retrieve runtime stats every 60 seconds
                    current_time = time.monotonic()
                    if current_time - last_stats_time >= 60:
                        last_stats_time = current_time
                        stats = query_stats(ser)
                        if stats is not None:
                            parsed_stats_data = counter_guard.filter(stats)
                            parsed_stats_data['gas_meter_total'] = round(
                                parsed_stats_data['gas_meter_heating'] + parsed_stats_data['gas_meter_hot_water'], 4)
                        else:
                            logger.error("No consistent stats response received, retrying in 10 seconds")
                            last_stats_time = current_time - 50

                    # Retrieve settings at startup and every 15 minutes, retrying on the next loop if the read fails
                    if current_time - last_settings_time >= SETTINGS_INTERVAL:
                        data = query(ser, b'V?\r')
                        data_v1 = query(ser, b'V1\r')
                        if len(data) == 32 and len(data_v1) == 32:
                            parsed_settings_data = parse_settings_response(data) | parse_settings_v1_response(data_v1)
                            last_settings_time = current_time
                        else:
                            logger.error(f"Unexpected settings response received: {len(data)} and {len(data_v1)} bytes")

                    aggregated_data = parsed_status_data | parsed_status_extra_data | parsed_stats_data | parsed_settings_data
                    if show_readings:
                        display_readings(aggregated_data)
                    if log_data:
                        data_logger.debug(aggregated_data)
                    mqtt_handler.publish_data(aggregated_data)
                    mqtt_handler.set_available(True)
                    unexpected_errors = 0

                    time.sleep(2)

        except serial.SerialException as e:
            logger.error(f"Serial connection lost: {e}")
            mqtt_handler.set_available(False)
        except Exception:
            unexpected_errors += 1
            logger.exception(f"Unexpected error ({unexpected_errors} in a row)")
            mqtt_handler.set_available(False)
            if unexpected_errors >= MAX_UNEXPECTED_ERRORS:
                logger.error("Too many unexpected errors in a row, exiting so systemd restarts the service")
                sys.exit(3)
        check_serial_dead(last_good_read)
        # Keep pinging the watchdog while the port is gone; check_serial_dead() exits if it stays gone
        for _ in range(5):
            sd_notify("WATCHDOG=1")
            time.sleep(2)

def handle_stop_signal(signum, frame):
    raise SystemExit(0)

def make_general_logger(log_dir):
    formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(message)s', datefmt='%Y-%m-%d %H:%M:%S')

    log_file = RotatingFileHandler(os.path.join(log_dir, LOG_FILE), maxBytes=10000000, backupCount=2)
    log_file.setFormatter(formatter)

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    console_handler.setLevel(logging.INFO)

    logger = logging.getLogger("logger")
    logger.setLevel(logging.DEBUG)
    logger.addHandler(log_file)
    logger.addHandler(console_handler)

    return logger

def make_mqtt_logger(log_dir):
    formatter = logging.Formatter('%(asctime)s %(message)s', datefmt='%Y-%m-%d %H:%M:%S')
    log_file = RotatingFileHandler(os.path.join(log_dir, LOG_FILE_MQTT), maxBytes=10000000, backupCount=1)
    log_file.setFormatter(formatter)

    logger = logging.getLogger("mqtt_logger")
    logger.setLevel(logging.DEBUG)
    logger.addHandler(log_file)

    return logger

def make_data_logger(log_dir):
    formatter = logging.Formatter('%(asctime)s %(message)s', datefmt='%Y-%m-%d %H:%M:%S')
    log_file = RotatingFileHandler(os.path.join(log_dir, LOG_FILE_DATA), maxBytes=10000000, backupCount=1)
    log_file.setFormatter(formatter)

    logger = logging.getLogger("data_logger")
    logger.setLevel(logging.DEBUG)
    logger.addHandler(log_file)

    return logger

def env(name, default=None):
    return os.environ.get(f"INTERGAS_{name}", default)

def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description='Intergas boiler reader',
        epilog='Every option can also be set with the INTERGAS_* environment variable named in its help, '
               'e.g. from a systemd EnvironmentFile, so the password stays out of the command line.')
    parser.add_argument('--port', default=env('SERIAL_PORT'), help='Serial port (INTERGAS_SERIAL_PORT)')
    parser.add_argument('--mqtt-host', default=env('MQTT_HOST', MQTT_BROKER), help=f'MQTT broker (INTERGAS_MQTT_HOST, default {MQTT_BROKER})')
    parser.add_argument('--mqtt-port', type=int, default=env('MQTT_PORT'), help='MQTT port (INTERGAS_MQTT_PORT, default 1883, or 8883 with TLS)')
    parser.add_argument('--mqtt-user', default=env('MQTT_USER'), help='MQTT username (INTERGAS_MQTT_USER); anonymous if omitted')
    parser.add_argument('--mqtt-password', default=env('MQTT_PASSWORD'), help='MQTT password (INTERGAS_MQTT_PASSWORD); visible in ps when given here')
    parser.add_argument('--mqtt-password-file', default=env('MQTT_PASSWORD_FILE'), help='Read the MQTT password from this file (INTERGAS_MQTT_PASSWORD_FILE)')
    parser.add_argument('--mqtt-client-id', default=env('MQTT_CLIENT_ID', MQTT_CLIENT_ID), help=f'MQTT client ID (INTERGAS_MQTT_CLIENT_ID, default {MQTT_CLIENT_ID})')
    parser.add_argument('--mqtt-tls', action='store_true', default=env('MQTT_TLS', '').lower() in ('1', 'true', 'yes'), help='Connect with TLS (INTERGAS_MQTT_TLS=1)')
    parser.add_argument('--mqtt-ca-cert', default=env('MQTT_CA_CERT'), help='CA certificate for TLS (INTERGAS_MQTT_CA_CERT); system store if omitted')
    parser.add_argument('--discovery-prefix', default=env('DISCOVERY_PREFIX', MQTT_DISCOVERY_PREFIX), help=f'HA discovery prefix (INTERGAS_DISCOVERY_PREFIX, default {MQTT_DISCOVERY_PREFIX})')
    parser.add_argument('--device-model', default=env('DEVICE_MODEL', DEVICE_MODEL), help=f'Boiler model shown in HA (INTERGAS_DEVICE_MODEL, default {DEVICE_MODEL})')
    # LOGS_DIRECTORY is set by systemd's LogsDirectory=
    parser.add_argument('--log-dir', default=env('LOG_DIR', os.environ.get('LOGS_DIRECTORY', '.')), help='Directory for the log files (INTERGAS_LOG_DIR, default the current directory)')
    parser.add_argument('--log-data', action='store_true', help=f'Log every reading to {LOG_FILE_DATA} and every MQTT publish to {LOG_FILE_MQTT} (heavy SD card writes)')
    args = parser.parse_args(argv)

    if not args.port:
        parser.error('--port or INTERGAS_SERIAL_PORT is required')
    if args.mqtt_password_file:
        with open(args.mqtt_password_file) as f:
            args.mqtt_password = f.read().strip()
    args.mqtt_port = int(args.mqtt_port) if args.mqtt_port else (8883 if args.mqtt_tls else 1883)
    return args

if __name__ == '__main__':
    args = parse_args()
    MQTT_BROKER = args.mqtt_host
    MQTT_PORT = args.mqtt_port
    MQTT_CLIENT_ID = args.mqtt_client_id
    MQTT_DISCOVERY_PREFIX = args.discovery_prefix
    DEVICE_MODEL = args.device_model

    logger = make_general_logger(args.log_dir)
    if any(a == '--mqtt-password' or a.startswith('--mqtt-password=') for a in sys.argv[1:]):
        logger.warning("The MQTT password on the command line is visible to every user in ps; prefer INTERGAS_MQTT_PASSWORD or --mqtt-password-file")
    # Both logs write every few seconds, so they stay off unless asked for to spare the SD card
    mqtt_logger = make_mqtt_logger(args.log_dir) if args.log_data else None
    data_logger = make_data_logger(args.log_dir) if args.log_data else None

    signal.signal(signal.SIGTERM, handle_stop_signal)
    signal.signal(signal.SIGHUP, handle_stop_signal)   # screen -X quit sends SIGHUP

    mqtt_handler = MQTTHandler(args.mqtt_user, args.mqtt_password, args.mqtt_tls, args.mqtt_ca_cert)
    mqtt_handler.connect()
    try:
        # Only redraw the readings on an interactive terminal; under systemd stdout goes to the journal
        get_packet(mqtt_handler, args.port, sys.stdout.isatty(), args.log_data)
    except KeyboardInterrupt:
        pass
    finally:
        sd_notify("STOPPING=1")
        mqtt_handler.shutdown()
