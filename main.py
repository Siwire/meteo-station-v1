import binascii
import gc
import json
import sys
import time
import network
import ntptime
import requests
from machine import ADC, DEEPSLEEP_RESET, I2C, Pin, RTC, deepsleep, reset, reset_cause
from time import sleep_ms, ticks_diff, ticks_ms

# ========== CONFIG ==========

ACTIVE_TIME_LIMIT = 12000
INTERVAL = 300
FALLBACK_SLEEP = 300000
MIN_SLEEP_SEC = 5
AUTO_RESET_EVERY_WAKES = 144  # 144 * 300s = 12h (0 = disabled)

MAINTENANCE_PIN = 6
BOOT_WINDOW_MS = 5000
DEBUG_NO_SLEEP = False

BATTERY_PIN = 3
SDA_PIN = 4
SCL_PIN = 5

AHT10 = 0x38
BH1750 = 0x23

BATTERY_CALIBRATION = 2.059

SENSOR_START_DELAY_MS = 200
SENSOR_RETRIES = 2
SENSOR_RETRY_DELAY_MS = 100
AHT_TIMEOUT_MS = 500

NTP_RETRIES = 2
NTP_RETRY_DELAY_MS = 300
ntptime.timeout = 3


# ========== ENV ==========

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


# ========== MAINTENANCE & BOOT WINDOW ==========

maintenance = Pin(MAINTENANCE_PIN, Pin.IN, Pin.PULL_UP)
if maintenance.value() == 0:
    print("MAINTENANCE MODE")
    sys.exit()

if reset_cause() != DEEPSLEEP_RESET:
    print("Programming window:", BOOT_WINDOW_MS)
    sleep_ms(BOOT_WINDOW_MS)


# ========== HARDWARE & TIMERS ==========

battery_adc = ADC(Pin(BATTERY_PIN))
battery_adc.atten(ADC.ATTN_11DB)

rtc = RTC()
start_time = ticks_ms()
boot_reason = reset_cause()
errors = {}
time_synced = False


def elapsed_ms():
    return ticks_diff(ticks_ms(), start_time)


def time_left():
    return ACTIVE_TIME_LIMIT - elapsed_ms()


def check_time():
    if time_left() <= 0:
        raise RuntimeError("Active time limit reached")


def record_error(stage, error):
    msg = repr(error)
    errors[stage] = msg
    print("ERROR:", stage, msg)


# ========== RTC MEMORY ==========

def load_stats():
    try:
        raw = rtc.memory()
        if not raw:
            return {}
        return json.loads(raw.decode())
    except Exception as e:
        print("RTC read error:", repr(e))
        return {}


def save_stats(stats):
    try:
        rtc.memory(json.dumps(stats).encode())
    except Exception as e:
        print("RTC write error:", repr(e))


previous_stats = load_stats()


# ========== BATTERY ==========

def read_battery():
    battery_adc.read_uv()
    sleep_ms(5)

    total = 0
    for _ in range(10):
        total += battery_adc.read_uv()
        sleep_ms(2)

    adc_voltage = total / 10 / 1000000
    return round(adc_voltage * BATTERY_CALIBRATION, 3)


# ========== SENSORS ==========

def read_sensors_once():
    check_time()
    i2c = I2C(0, sda=Pin(SDA_PIN), scl=Pin(SCL_PIN), freq=100000)

    sleep_ms(SENSOR_START_DELAY_MS)
    devices = i2c.scan()
    print("I2C devices:", [hex(x) for x in devices])

    if AHT10 not in devices:
        raise RuntimeError("AHT10 not found")
    if BH1750 not in devices:
        raise RuntimeError("BH1750 not found")

    i2c.writeto(BH1750, b'\x01')
    sleep_ms(10)
    i2c.writeto(BH1750, b'\x20')
    light_start = ticks_ms()

    i2c.writeto(AHT10, b'\xBE\x08\x00')
    sleep_ms(40)
    i2c.writeto(AHT10, b'\xAC\x33\x00')
    aht_start = ticks_ms()

    while True:
        check_time()
        sleep_ms(20)
        data = i2c.readfrom(AHT10, 6)
        if len(data) != 6:
            raise RuntimeError("AHT10 invalid response")
        if not (data[0] & 0x80):
            break
        if ticks_diff(ticks_ms(), aht_start) >= AHT_TIMEOUT_MS:
            raise RuntimeError("AHT10 timeout")

    raw_h = ((data[1] << 16) | (data[2] << 8) | data[3]) >> 4
    raw_t = ((data[3] & 0x0F) << 16) | (data[4] << 8) | data[5]
    humidity = raw_h * 100 / 1048576
    temperature = raw_t * 200 / 1048576 - 50

    remaining = 180 - ticks_diff(ticks_ms(), light_start)
    if remaining > 0:
        check_time()
        sleep_ms(remaining)

    check_time()
    light_data = i2c.readfrom(BH1750, 2)
    if len(light_data) != 2:
        raise RuntimeError("BH1750 invalid response")

    lux = ((light_data[0] << 8) | light_data[1]) / 1.2

    return {
        "temperature": round(temperature, 2),
        "humidity": round(humidity, 2),
        "light": round(lux, 2),
    }


def read_sensors():
    last_error = None
    for attempt in range(SENSOR_RETRIES):
        try:
            check_time()
            result = read_sensors_once()
            print("Sensors OK, attempt:", attempt + 1)
            return result, last_error, attempt + 1
        except Exception as e:
            last_error = repr(e)
            print("Sensor attempt:", attempt + 1, "FAILED:", last_error)
            if attempt < SENSOR_RETRIES - 1 and time_left() > (SENSOR_RETRY_DELAY_MS + 100):
                sleep_ms(SENSOR_RETRY_DELAY_MS)
            else:
                break
    return None, last_error, SENSOR_RETRIES


# ========== WIFI & TIME ==========

def connect_wifi(max_wait_ms=7000):
    check_time()
    if not WIFI_SSID:
        raise RuntimeError("WIFI_SSID missing")

    wlan = network.WLAN(network.STA_IF)

    failed_statuses = (
        network.STAT_WRONG_PASSWORD,
        network.STAT_NO_AP_FOUND,
        network.STAT_CONNECT_FAIL,
    )

    for attempt in range(2):
        check_time()
        if attempt == 1:
            print("Resetting WLAN interface...")
            try:
                wlan.disconnect()
            except Exception:
                pass
            try:
                wlan.active(False)
                sleep_ms(150)
            except Exception:
                pass

        wlan.active(True)
        if not wlan.isconnected():
            wlan.connect(WIFI_SSID, WIFI_PASSWORD)

        local_start = ticks_ms()
        while not wlan.isconnected():
            check_time()
            if max_wait_ms is not None and ticks_diff(ticks_ms(), local_start) >= max_wait_ms:
                break
            status = wlan.status()
            if status in failed_statuses:
                break
            sleep_ms(50)

        if wlan.isconnected():
            print("Wi-Fi OK, IP:", wlan.ifconfig()[0])
            return wlan

    raise RuntimeError("WiFi failed -> reset board")


def clock_valid():
    try:
        return time.gmtime()[0] >= 2025
    except Exception:
        return False


def sync_time():
    last_err = None
    for attempt in range(NTP_RETRIES):
        check_time()
        if time_left() < 1200:
            raise RuntimeError("Not enough time for NTP")
        try:
            t0 = ticks_ms()
            ntptime.settime()
            dt = ticks_diff(ticks_ms(), t0)
            print("NTP OK ({} ms), attempt:".format(dt), attempt + 1)
            return clock_valid()
        except Exception as e:
            last_err = e
            print("NTP attempt:", attempt + 1, "FAILED:", repr(e))
            if attempt < NTP_RETRIES - 1 and time_left() > (NTP_RETRY_DELAY_MS + 1200):
                sleep_ms(NTP_RETRY_DELAY_MS)
            else:
                break

    raise last_err if last_err is not None else RuntimeError("NTP failed")


def get_epoch_sec():
    ts = int(time.time())
    if time.gmtime(0)[0] == 2000:
        ts += 946684800
    return ts


def get_timestamp_ns():
    if clock_valid():
        return str(get_epoch_sec()) + "000000000", True
    return None, False


# ========== GRAFANA ==========

def send_to_grafana(payload_data, allow_unsynced_clock=False):
    if not LOKI_URL or not LOKI_USERNAME or not LOKI_TOKEN:
        raise RuntimeError("Loki config incomplete")

    ts_ns, is_synced = get_timestamp_ns()
    if not is_synced and not allow_unsynced_clock:
        raise RuntimeError("Clock not synchronized")

    payload_data["clock_ok"] = is_synced

    payload = {
        "streams": [
            {
                "stream": {
                    "job": "meteo_station",
                    "device": "esp32_c3",
                },
                "values": [
                    [ts_ns, json.dumps(payload_data)]
                ],
            }
        ]
    }

    auth = LOKI_USERNAME + ":" + LOKI_TOKEN
    encoded = binascii.b2a_base64(auth.encode()).strip().decode()
    headers = {
        "Content-Type": "application/json",
        "Authorization": "Basic " + encoded,
    }

    payload_str = json.dumps(payload)
    print("Loki ts_ns:", ts_ns, "synced:", is_synced)
    print("Loki payload:", payload_str)

    remaining = time_left()
    if remaining < 300:
        raise RuntimeError("Not enough time for HTTP")

    timeout_sec = min(remaining / 1000, 6.0)
    response = None
    try:
        response = requests.post(
            LOKI_URL,
            data=payload_str,
            headers=headers,
            timeout=timeout_sec,
        )
        status = response.status_code
        print("Grafana HTTP:", status)
        if status != 204:
            try:
                body = response.text
            except Exception:
                body = ""
            print("Loki resp body:", body)
            raise RuntimeError("HTTP {}: {}".format(status, body[:180]))
        return True
    finally:
        if response is not None:
            try:
                response.close()
            except Exception:
                pass


# ========== SLEEP ==========

def get_sleep_ms():
    if time_synced and clock_valid() and isinstance(INTERVAL, int) and INTERVAL >= 1:
        now = get_epoch_sec()
        sec_left = INTERVAL - (now % INTERVAL)
        if sec_left < MIN_SLEEP_SEC:
            sec_left += INTERVAL
        return sec_left * 1000
    return FALLBACK_SLEEP


def go_to_sleep(sleep_ms_val):
    if DEBUG_NO_SLEEP:
        print("DEBUG: Deep Sleep disabled")
        return
    if not isinstance(sleep_ms_val, int) or sleep_ms_val < 1000:
        sleep_ms_val = FALLBACK_SLEEP
    print("Sleep:", sleep_ms_val // 1000, "sec")
    deepsleep(sleep_ms_val)


# ========== MAIN ==========

print("\n===== METEO STATION V1 =====")
print("Reset cause:", boot_reason)
print("Previous stats:", previous_stats)

success = False
http_ms = -1
wifi_ms = -1
wake_count = previous_stats.get("wake_count", 0) + 1

data = {
    "wake_count": wake_count,
    "temperature": None,
    "humidity": None,
    "light": None,
    "battery_voltage": None,
    "reset_cause": boot_reason,
}

try:
    try:
        data["battery_voltage"] = read_battery()
    except Exception as e:
        record_error("battery", e)

    try:
        sensor_data, sensor_error, attempts = read_sensors()
        data["sensor_attempts"] = attempts
        if sensor_data is not None:
            data.update(sensor_data)
            if sensor_error:
                errors["sensor_recovered"] = sensor_error
        else:
            errors["sensors"] = sensor_error
    except Exception as e:
        record_error("sensors", e)

    try:
        t0 = ticks_ms()
        connect_wifi()
        wifi_ms = ticks_diff(ticks_ms(), t0)
        data["wifi_ms"] = wifi_ms
    except Exception as e:
        record_error("wifi", e)
        save_stats({
            "wake_count": wake_count,
            "active_ms": elapsed_ms(),
            "http_ms": http_ms,
            "success": False,
            "errors": errors,
        })
        try:
            network.WLAN(network.STA_IF).active(False)
            sleep_ms(100)
        except Exception:
            pass
        print("Resetting MCU...")
        reset()

    try:
        sync_time()
        time_synced = clock_valid()
    except Exception as e:
        time_synced = False
        record_error("ntp", e)

    if clock_valid():
        data["now_ts"] = get_epoch_sec()

    for key in ("active_ms", "http_ms", "success", "errors"):
        if key in previous_stats and (key != "errors" or previous_stats[key]):
            data["previous_" + key] = previous_stats[key]

    gc.collect()
    data["mem_free"] = gc.mem_free()
    data["status"] = "error" if errors else "ok"
    if errors:
        data["errors"] = errors

    t0 = ticks_ms()
    try:
        success = send_to_grafana(data, allow_unsynced_clock=False)
    except Exception as e:
        record_error("http", e)
        data["status"] = "error"
        data["errors"] = errors
    finally:
        http_ms = ticks_diff(ticks_ms(), t0)

    if not success and clock_valid() and time_left() > 1500:
        try:
            data["retry_error_send"] = True
            data["mem_free"] = gc.mem_free()
            data["errors"] = errors
            success = send_to_grafana(data, allow_unsynced_clock=False)
        except Exception as e:
            record_error("fallback_send", e)

except Exception as e:
    record_error("main", e)
    data["status"] = "error"
    data["errors"] = errors

finally:
    try:
        network.WLAN(network.STA_IF).active(False)
    except Exception:
        pass

    sleep_ms_val = get_sleep_ms()
    total_ms = elapsed_ms()

    print("-------------------------")
    print("Wake:", wake_count, "Success:", success)
    print("Active:", total_ms, "ms | Wi-Fi:", wifi_ms, "ms | HTTP:", http_ms, "ms")
    print("Time synced:", time_synced, "| Next sleep:", sleep_ms_val // 1000, "s")
    print("Errors:", errors)
    print("-------------------------")

    save_stats({
        "wake_count": wake_count,
        "active_ms": total_ms,
        "http_ms": http_ms,
        "success": success,
        "errors": errors,
    })

    if AUTO_RESET_EVERY_WAKES > 0 and (wake_count % AUTO_RESET_EVERY_WAKES == 0):
        print("Auto reset at wake:", wake_count)
        sleep_ms(50)
        reset()

    try:
        go_to_sleep(sleep_ms_val)
    except Exception as e:
        print("Sleep call error:", repr(e))
        deepsleep(FALLBACK_SLEEP)