
from machine import Pin, I2C
from time import sleep_ms, ticks_ms, ticks_diff
import network
import ntptime
import time
import json
import binascii
import sys
import gc

try:
    import requests
except ImportError:
    import urequests as requests


# ========== CONFIG ==========

def load_env(path=".env"):
    env = {}
    try:
        with open(path, "r") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key = key.strip()
                val = val.strip().strip('"').strip("'")
                env[key] = val
    except Exception as e:
        print("ENV load error:", repr(e))
    return env

_env = load_env()
WIFI_SSID = _env.get("WIFI_SSID", "")
WIFI_PASSWORD = _env.get("WIFI_PASSWORD", "")
LOKI_URL = _env.get("LOKI_URL", "")
LOKI_USERNAME = _env.get("LOKI_USERNAME", "")
LOKI_TOKEN = _env.get("LOKI_TOKEN", "")

SDA_PIN = 4
SCL_PIN = 5

AHT10 = 0x38
BH1750 = 0x23

WIFI_TIMEOUT_MS = 10000
HTTP_TIMEOUT_SEC = 10


# ========== HELPERS ==========

def test(name, func):
    print("\n==========", name, "==========")
    start = ticks_ms()

    try:
        result = func()

        print(
            "OK:",
            ticks_diff(ticks_ms(), start),
            "ms"
        )

        return result

    except Exception as e:
        print("FAILED:", name)
        print("ERROR:", repr(e))
        sys.print_exception(e)
        return None


# ========== I2C ==========

def test_i2c():
    i2c = I2C(
        0,
        sda=Pin(SDA_PIN),
        scl=Pin(SCL_PIN),
        freq=100000
    )

    devices = [hex(x) for x in i2c.scan()]
    print("Found:", devices)

    return i2c


# ========== BH1750 ==========

def test_bh1750(i2c):
    i2c.writeto(BH1750, b'\x01')
    i2c.writeto(BH1750, b'\x20')

    sleep_ms(180)

    data = i2c.readfrom(BH1750, 2)

    lux = ((data[0] << 8) | data[1]) / 1.2

    print("Light:", round(lux, 2), "lux")

    return round(lux, 2)


# ========== AHT10 ==========

def test_aht10(i2c):
    i2c.writeto(AHT10, b'\xBE\x08\x00')
    sleep_ms(40)

    i2c.writeto(AHT10, b'\xAC\x33\x00')
    sleep_ms(80)

    data = i2c.readfrom(AHT10, 6)

    if data[0] & 0x80:
        raise RuntimeError("AHT10 busy")

    raw_h = (
        (data[1] << 16) |
        (data[2] << 8) |
        data[3]
    ) >> 4

    raw_t = (
        ((data[3] & 0x0F) << 16) |
        (data[4] << 8) |
        data[5]
    )

    humidity = round(
        raw_h * 100 / 1048576, 2
    )

    temperature = round(
        raw_t * 200 / 1048576 - 50, 2
    )

    print("Temperature:", temperature, "C")
    print("Humidity:", humidity, "%")

    return temperature, humidity


# ========== WIFI ==========

def test_wifi():
    wlan = network.WLAN(network.STA_IF)
    wlan.active(True)

    print("Connecting...")

    if not wlan.isconnected():
        wlan.connect(WIFI_SSID, WIFI_PASSWORD)

    start = ticks_ms()

    while not wlan.isconnected():
        if ticks_diff(ticks_ms(), start) >= WIFI_TIMEOUT_MS:
            raise RuntimeError(
                "Wi-Fi timeout, status={}".format(
                    wlan.status()
                )
            )

        sleep_ms(100)

    print("IP:", wlan.ifconfig()[0])

    try:
        print("RSSI:", wlan.status("rssi"), "dBm")
    except Exception:
        pass

    return wlan


# ========== NTP ==========

def test_ntp():
    ntptime.timeout = 3
    ntptime.settime()

    print("Time:", time.gmtime())

    return True


# ========== GRAFANA ==========

def test_grafana():
    timestamp = time.time()

    if time.gmtime(0)[0] == 2000:
        timestamp += 946684800

    payload = {
        "streams": [
            {
                "stream": {
                    "job": "meteo_station",
                    "device": "esp32_c3"
                },
                "values": [
                    [
                        str(timestamp) + "000000000",
                        json.dumps({
                            "test": True,
                            "temperature": 22.5,
                            "humidity": 40.0,
                            "light": 15.0
                        })
                    ]
                ]
            }
        ]
    }

    auth = LOKI_USERNAME + ":" + LOKI_TOKEN

    encoded = binascii.b2a_base64(
        auth.encode()
    ).strip().decode()

    headers = {
        "Content-Type": "application/json",
        "Authorization": "Basic " + encoded
    }

    response = None

    try:
        print("Sending HTTPS POST...")

        response = requests.post(
            LOKI_URL,
            data=json.dumps(payload),
            headers=headers,
            timeout=HTTP_TIMEOUT_SEC
        )

        print("HTTP status:", response.status_code)

        if response.status_code != 204:
            print("Response:", response.text)
            raise RuntimeError("Grafana rejected request")

        print("GRAFANA SUCCESS")

        return True

    finally:
        if response is not None:
            response.close()


# ========== MAIN ==========

print("\n===== METEO DIAGNOSTICS =====")

total_start = ticks_ms()

i2c = test("I2C SCAN", test_i2c)

if i2c is not None:
    test("BH1750", lambda: test_bh1750(i2c))
    test("AHT10", lambda: test_aht10(i2c))

wlan = test("WI-FI", test_wifi)

if wlan is not None:
    ntp_ok = test("NTP", test_ntp)

    if ntp_ok:
        test("GRAFANA HTTPS", test_grafana)

    wlan.active(False)

gc.collect()

print("\n========== SUMMARY ==========")
print(
    "Total time:",
    ticks_diff(ticks_ms(), total_start),
    "ms"
)
print("Free RAM:", gc.mem_free(), "bytes")
print("Deep Sleep: DISABLED")
print("===== TEST FINISHED =====")
