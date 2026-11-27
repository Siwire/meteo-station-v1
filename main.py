import binascii
import gc
import json
import sys
import time
import network
import ntptime
import requests
from machine import ADC, DEEPSLEEP_RESET, I2C, Pin, RTC, deepsleep, reset_cause, PWM
from time import sleep_ms, ticks_diff, ticks_ms

# ========== CONFIG ==========

ACTIVE_TIME_LIMIT = 15000
INTERVAL = 300
FALLBACK_SLEEP = 300000
MIN_SLEEP_SEC = 5

MAINTENANCE_PIN = 6
BOOT_WINDOW_MS = 5000
DEBUG_NO_SLEEP = False

BATTERY_PIN = 3
SDA_PIN = 4
SCL_PIN = 5
LED_PIN = 8
LED_ACTIVE_LOW = True

AHT10 = 0x38
BH1750 = 0x23

BATTERY_CALIBRATION = 2.059

SENSOR_START_DELAY_MS = 200
SENSOR_RETRIES = 2
SENSOR_RETRY_DELAY_MS = 100
AHT_TIMEOUT_MS = 500

ntptime.timeout = 1


# ========== ENV & LED ==========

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

LED_DUTY = 980

led_pwm = PWM(Pin(LED_PIN), freq=1000)

def set_led(on):
    if not on:
        led_pwm.duty(1023 if LED_ACTIVE_LOW else 0)
    elif LED_ACTIVE_LOW:
        led_pwm.duty(LED_DUTY)
    else:
        led_pwm.duty(1023 - LED_DUTY)


set_led(True)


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

def connect_wifi():
    check_time()
    if not WIFI_SSID:
        raise RuntimeError("WIFI_SSID missing")

    wlan = network.WLAN(network.STA_IF)
    wlan.active(True)

    if not wlan.isconnected():
        wlan.connect(WIFI_SSID, WIFI_PASSWORD)

    failed_statuses = (
        network.STAT_WRONG_PASSWORD,
        network.STAT_NO_AP_FOUND,
        network.STAT_CONNECT_FAIL,
    )

    while not wlan.isconnected():
        check_time()
        status = wlan.status()
        if status in failed_statuses:
            raise RuntimeError("WiFi status: {}".format(status))
        sleep_ms(50)

    print("Wi-Fi OK, IP:", wlan.ifconfig()[0])
    return wlan


def clock_valid():
    try:
        return time.gmtime()[0] >= 2025
    except Exception:
        return False


def sync_time():
    if clock_valid():
        return True
    check_time()
    if time_left() < 1500:
        raise RuntimeError("Not enough time for NTP")
    ntptime.settime()
    print("NTP OK")
    return clock_valid()


def get_timestamp_ns():
    if not clock_valid():
        raise RuntimeError("Clock not synchronized")
    ts = int(time.time())
    if time.gmtime(0)[0] == 2000:
        ts += 946684800
    return str(ts) + "000000000"


# ========== GRAFANA ==========

def send_to_grafana(payload_data):
    check_time()
    if not LOKI_URL or not LOKI_USERNAME or not LOKI_TOKEN:
        raise RuntimeError("Loki config incomplete")

    ts_ns = get_timestamp_ns()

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

    remaining = time_left()
    if remaining < 300:
        raise RuntimeError("Not enough time for HTTP")

    response = None
    try:
        response = requests.post(
            LOKI_URL,
            data=json.dumps(payload),
            headers=headers,
            timeout=remaining / 1000,
        )
        status = response.status_code
        print("Grafana HTTP:", status)
        if status != 204:
            raise RuntimeError("Grafana HTTP {}".format(status))
        return True
    finally:
        if response is not None:
            try:
                response.close()
            except Exception:
                pass


# ========== SLEEP ==========

def calc_sleep_ms():
    if clock_valid():
        now = int(time.time())
        sec_left = INTERVAL - (now % INTERVAL)
        if sec_left < MIN_SLEEP_SEC:
            sec_left += INTERVAL
        return sec_left * 1000, now
    return FALLBACK_SLEEP, None


def go_to_sleep(sleep_ms_val):
    set_led(False)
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

if clock_valid():
    now_int = int(time.time())
    data["now_ts"] = now_int
    prev_now = previous_stats.get("last_now")
    prev_sleep_sec = previous_stats.get("last_sleep_sec")
    if prev_now is not None and prev_sleep_sec is not None:
        data["drift_sec"] = (now_int - prev_now) - prev_sleep_sec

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

    if "wifi" not in errors:
        try:
            sync_time()
        except Exception as e:
            record_error("ntp", e)

    gc.collect()
    data["status"] = "error" if errors else "ok"
    if errors:
        data["errors"] = errors

    for key in ("active_ms", "http_ms", "success", "errors"):
        if key in previous_stats and (key != "errors" or previous_stats[key]):
            data["previous_" + key] = previous_stats[key]

    if "wifi" not in errors:
        t0 = ticks_ms()
        try:
            success = send_to_grafana(data)
        except Exception as e:
            record_error("http", e)
        finally:
            http_ms = ticks_diff(ticks_ms(), t0)

except Exception as e:
    record_error("main", e)
    set_led(False)

finally:
    try:
        network.WLAN(network.STA_IF).active(False)
    except Exception:
        pass

    sleep_ms_val, sleep_now = calc_sleep_ms()
    total_ms = elapsed_ms()

    print("-------------------------")
    print("Wake:", wake_count, "Success:", success)
    print("Active:", total_ms, "ms | Wi-Fi:", wifi_ms, "ms | HTTP:", http_ms, "ms")
    print("Drift:", data.get("drift_sec"), "Next sleep:", sleep_ms_val // 1000, "s")
    print("Errors:", errors)
    print("-------------------------")

    save_stats({
        "wake_count": wake_count,
        "active_ms": total_ms,
        "http_ms": http_ms,
        "success": success,
        "errors": errors,
        "last_sleep_sec": sleep_ms_val // 1000,
        "last_now": sleep_now,
    })

    try:
        go_to_sleep(sleep_ms_val)
    except Exception as e:
        set_led(False)
        print("Sleep call error:", repr(e))
        deepsleep(FALLBACK_SLEEP)