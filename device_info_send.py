#!/usr/bin/env python3
"""Collect device health data and send it to the server.

The device is checked every CHECK_INTERVAL seconds. A report is sent:
  * every HEARTBEAT_INTERVAL seconds (regular heartbeat), and
  * immediately when something important happens: internet lost/restored,
    camera / G-sensor / modem state changed, CPU / RAM / GPU / NPU /
    temperature / storage / battery over the limit, or a sharp RAM / storage
    / temperature change.
While the internet is down the report is kept and sent as soon as it returns.
"""
import logging
import re
import socket
import subprocess
import threading
import time
from datetime import datetime, timezone

import requests

import g_sensor_monitor
from device_info import get_device_model, list_cameras

try:
    import ina3221
except ImportError:  # not available on dev machines
    ina3221 = None

URL = "https://dev-gw.tracksafe365.com/services/glsstream/api/mini-pc-healths/send"

HEARTBEAT_INTERVAL = 5 * 60     # regular report, seconds
CHECK_INTERVAL = 10             # how often the device is checked, seconds
MIN_SEND_GAP = 30               # minimum seconds between two send attempts
HTTP_TIMEOUT = 15
CMD_TIMEOUT = 10                # lsusb / mmcli
AI_MODEL_VERSION = "v1.0.0"
EXPECTED_CAMERAS = 2            # "in" and "out" cameras
G_SENSOR_FREEZE_TIMEOUT = 7

# Internet check: IPs first (no DNS needed), the gateway host last.
INTERNET_PROBES = (("1.1.1.1", 443), ("8.8.8.8", 53), ("dev-gw.tracksafe365.com", 443))
INTERNET_TIMEOUT = 3

# --- Alert rules -----------------------------------------------------------
# (name, limit, "high" = alert when value >= limit, "low" = when value <= limit)
ALERT_RULES = (
    ("cpu", 90, "high"),
    ("ram", 90, "high"),
    ("gpu", 95, "high"),
    ("npu", 95, "high"),
    ("temperature", 80, "high"),
    ("storage_used_percent", 90, "high"),
    ("battery", 15, "low"),
)
SUSTAIN_TICKS = 2               # over the limit this many checks in a row
HYSTERESIS = 5                  # must recover this far past the limit to clear
# Sudden change compared with the last sent report -> send immediately
RAM_JUMP = 15                   # percentage points
TEMP_JUMP = 10                  # degrees C
STORAGE_DROP_MB = 2048          # free space lost, MB
# Fields whose change (True <-> False) is reported at once
STATE_KEYS = ("connectivityStatus", "cameraConnected", "gSensorStatus", "modemStatus")

log = logging.getLogger("device_info_send")


# ==========================================
#              PLATFORM RESOURCES
# ==========================================
def load_resource_module(model):
    """Import the resource collector matching this board, or None."""
    model = (model or "").lower()
    # Matches "Rockchip RK3576 ...", "Firefly EXT-iCore-3576Q38 Linux", etc.
    if "3576" in model or "rockchip" in model:
        import device_resource_rk as module
        return module
    if "jetson" in model or "orin" in model:
        import device_resource_jt as module
        return module
    return None


def collect_resources(module):
    if module is None:
        return {}
    try:
        return module.collect_status()
    except Exception:
        log.exception("Resource collection failed")
        return {}


# ==========================================
#                   HELPERS
# ==========================================
def utc_now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def run_cmd(args):
    """Run a command, return stdout text or None on any failure."""
    try:
        return subprocess.run(
            args, capture_output=True, text=True, check=True, timeout=CMD_TIMEOUT
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None


def check_internet():
    """True if the internet is reachable (TCP connect, no root needed)."""
    for host, port in INTERNET_PROBES:
        try:
            with socket.create_connection((host, port), timeout=INTERNET_TIMEOUT):
                return True
        except OSError:
            continue
    return False


def are_cameras_connected(expected_count=EXPECTED_CAMERAS):
    """True when both cameras (in + out: one USB, one MIPI) are present."""
    try:
        cameras = list_cameras()
    except Exception:
        log.exception("Camera detection failed")
        return False
    if len(cameras) < expected_count:
        log.debug("Cameras: %d of %d found: %s", len(cameras), expected_count, cameras)
    return len(cameras) >= expected_count


def get_g_sensor_status():
    try:
        return g_sensor_monitor.mpu_is_ok(True, G_SENSOR_FREEZE_TIMEOUT)
    except Exception:
        log.exception("G-sensor check failed")
        return False


def get_power():
    """Returns (deviceVoltage, batteryLevel)."""
    if ina3221 is None:
        return 0, 0
    try:
        voltage, battery = ina3221.get_voltages()
        return voltage, battery
    except Exception:
        log.exception("INA3221 read failed")
        return 0, 0


# ==========================================
#                    MODEM
# ==========================================
_signal_configured = set()


def _parse_kv(text):
    """Parse `mmcli -K` output ("key : value" lines) into a dict."""
    result = {}
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if sep:
            result[key.strip()] = value.strip()
    return result


def get_modem_index():
    out = run_cmd(["mmcli", "-L"])
    if not out:
        return None
    match = re.search(r"/Modem/(\d+)", out)
    return match.group(1) if match else None


def get_modem_info_mmcli():
    info = {
        "state": False,         # modem data connection is up
        "modem_state": False,   # modem is present and usable
        "access_tech": "N/A",
        "operator_name": "N/A",
        "rssi": -110.0,
        "rsrp": -140.0,
        "rsrq": -20.0,
        "snr": -10.0,
    }

    index = get_modem_index()
    if index is None:
        return info

    out = run_cmd(["mmcli", "-m", index, "-K"])
    if out is None:
        return info
    kv = _parse_kv(out)

    state = kv.get("modem.generic.state", "").lower()
    info["modem_state"] = state != "failed"
    info["state"] = state == "connected"  # exact match: "disconnected" != "connected"

    for key, value in kv.items():
        if key.startswith("modem.generic.access-technologies") and value not in ("", "--"):
            info["access_tech"] = value
            break

    operator = kv.get("modem.3gpp.operator-name")
    if operator and operator != "--":
        info["operator_name"] = operator

    # Enable signal polling once per modem, not on every check.
    if index not in _signal_configured:
        if run_cmd(["mmcli", "-m", index, "--signal-setup=1"]) is not None:
            _signal_configured.add(index)

    sig_out = run_cmd(["mmcli", "-m", index, "--signal-get", "-K"])
    if sig_out:
        seen = set()
        for key, value in _parse_kv(sig_out).items():
            match = re.fullmatch(r"modem\.signal\.\w+\.(rssi|rsrp|rsrq|snr)", key)
            if not match or match.group(1) in seen:
                continue
            try:
                info[match.group(1)] = float(value)
            except ValueError:  # "--" when the technology is not active
                continue
            seen.add(match.group(1))

    return info


# ==========================================
#                  PAYLOAD
# ==========================================
def build_payload(resource_module, internet):
    modem = get_modem_info_mmcli()
    voltage, battery = get_power()
    res = collect_resources(resource_module)

    return {
        "deviceDateTime": utc_now(),
        "cameraConnected": are_cameras_connected(),
        "connectivityStatus": internet,   # real internet reachability
        "modemStatus": modem["modem_state"],
        "accessTech": modem["access_tech"],
        "rssi": modem["rssi"],
        "rsrp": modem["rsrp"],
        "rsrq": modem["rsrq"],
        "snr": modem["snr"],
        "batteryLevel": battery,
        "deviceVoltage": voltage,
        "aiModelVersion": AI_MODEL_VERSION,
        "gSensorStatus": get_g_sensor_status(),
        "cpuUsage": res.get("cpu", 0),
        "gpuUsage": res.get("gpu", 0),
        "npuUsage": res.get("npu", res.get("npu1", 0)),
        "ramUsage": res.get("ram", 0),
        "storageFreeMB": res.get("diskFree", 0),
        "storageMB": res.get("diskTotal", 0),
        "temperature": res.get("temperature", 0),
    }


def get_token():
    """Fetch the shared auth token from the local token service
    (utils/token_manager.py -> http://127.0.0.1:8787/token)."""
    from utils.token_manager import get_shared_token
    return get_shared_token()


def send_payload(payload):
    """POST the payload. Returns True on success. Retries once on 401."""
    for attempt in (1, 2):
        try:
            token = get_token()
        except Exception:
            log.exception("Could not get an auth token")
            return False
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        try:
            response = requests.post(
                URL, json=payload, headers=headers, timeout=HTTP_TIMEOUT
            )
        except requests.RequestException as exc:
            log.error("Request failed: %s", exc)
            return False

        if response.status_code == 401 and attempt == 1:
            log.warning("Token rejected (401), retrying with a fresh token")
            continue
        if response.ok:
            log.info("Sent OK (%s)", response.status_code)
            return True
        log.error("Server error %s: %s", response.status_code, response.text[:500])
        return False
    return False


# ==========================================
#              EVENT DETECTION
# ==========================================
def alert_values(p):
    """Metric name -> current value, for the alert rules."""
    total = p["storageMB"]
    values = {
        "cpu": p["cpuUsage"],
        "ram": p["ramUsage"],
        "gpu": p["gpuUsage"],
        "npu": p["npuUsage"],
        "temperature": p["temperature"],
    }
    if total:
        values["storage_used_percent"] = round((total - p["storageFreeMB"]) / total * 100)
    if p["deviceVoltage"] > 0:  # only when the INA3221 really answers
        values["battery"] = p["batteryLevel"]
    return values


class Monitor:
    def __init__(self, resource_module, heartbeat=HEARTBEAT_INTERVAL,
                 min_gap=MIN_SEND_GAP, dry_run=False):
        self.resource_module = resource_module
        self.heartbeat = heartbeat
        self.min_gap = min_gap
        self.dry_run = dry_run

        self.prev_states = None
        self.alert_active = {}
        self.over_count = {}
        self.reasons = {}           # key -> text; kept until a send succeeds
        self.last_sent = None
        self.last_sent_at = None    # monotonic
        self.last_attempt_at = None
        self._offline_logged = False

    # ---- detection ----
    def _detect(self, p):
        # 1. state changes since the previous check
        states = {k: p[k] for k in STATE_KEYS}
        if self.prev_states is not None:
            for key, value in states.items():
                if value != self.prev_states[key]:
                    self.reasons[f"state:{key}"] = f"{key} {self.prev_states[key]} -> {value}"
        self.prev_states = states

        # 2. over-limit alerts (with hysteresis)
        values = alert_values(p)
        for name, limit, direction in ALERT_RULES:
            if name not in values:
                continue
            value = values[name]
            high = direction == "high"
            breached = value >= limit if high else value <= limit
            recovered = value < limit - HYSTERESIS if high else value > limit + HYSTERESIS
            active = self.alert_active.get(name, False)

            if breached:
                self.over_count[name] = self.over_count.get(name, 0) + 1
                if not active and self.over_count[name] >= SUSTAIN_TICKS:
                    self.alert_active[name] = True
                    self.reasons[f"alert:{name}"] = f"{name} {value} over limit {limit}"
            else:
                self.over_count[name] = 0
                if active and recovered:
                    self.alert_active[name] = False
                    self.reasons[f"alert:{name}"] = f"{name} back to normal ({value})"

        # 3. sharp change compared with the last sent report
        last = self.last_sent
        if last:
            if p["ramUsage"] - last["ramUsage"] >= RAM_JUMP:
                self.reasons["jump:ram"] = f"ram {last['ramUsage']} -> {p['ramUsage']}"
            if p["temperature"] - last["temperature"] >= TEMP_JUMP:
                self.reasons["jump:temp"] = f"temperature {last['temperature']} -> {p['temperature']}"
            if last["storageFreeMB"] - p["storageFreeMB"] >= STORAGE_DROP_MB:
                self.reasons["jump:storage"] = (
                    f"free storage {last['storageFreeMB']} -> {p['storageFreeMB']} MB"
                )

    # ---- sending ----
    def tick(self):
        internet = check_internet()
        payload = build_payload(self.resource_module, internet)
        self._detect(payload)

        now = time.monotonic()
        if self.last_sent_at is None:
            self.reasons.setdefault("startup", "startup")
        elif now - self.last_sent_at >= self.heartbeat:
            self.reasons.setdefault("heartbeat", "heartbeat")

        if not self.reasons:
            return

        if not internet and not self.dry_run:
            if not self._offline_logged:
                log.warning("No internet, waiting to send: %s", self._reason_text())
                self._offline_logged = True
            return
        self._offline_logged = False

        if self.last_attempt_at is not None and now - self.last_attempt_at < self.min_gap:
            return
        self.last_attempt_at = now

        log.info("Sending (%s)", self._reason_text())
        log.debug("Payload: %s", payload)
        if self.dry_run:
            log.info("Payload: %s", payload)
            ok = True
        else:
            ok = send_payload(payload)

        if ok:
            self.last_sent = payload
            self.last_sent_at = now
            self.reasons.clear()

    def _reason_text(self):
        return "; ".join(self.reasons.values())


def run(stop_event=None, interval=HEARTBEAT_INTERVAL, check_interval=CHECK_INTERVAL,
        once=False, dry_run=False):
    """Monitor until `stop_event` is set (or send a single report if `once`)."""
    stop_event = stop_event or threading.Event()

    model = get_device_model()
    try:
        resource_module = load_resource_module(model)
    except ImportError:
        # Never send a report full of zeros: stop and tell what is missing.
        log.exception("Resource module for %r cannot be loaded "
                      "(run: pip install -r requirements.txt)", model)
        raise SystemExit(1)
    if resource_module is None:
        log.warning("Unsupported device model %r: CPU/GPU/NPU data will be 0", model)

    monitor = Monitor(resource_module, heartbeat=interval, dry_run=dry_run)

    while not stop_event.is_set():
        started = time.monotonic()
        try:
            monitor.tick()
        except Exception:
            log.exception("Check failed")  # never let the loop die
        if once:
            if monitor.last_sent_at is None:
                log.warning("Report was not sent (offline or error)")
            break
        stop_event.wait(max(0.0, check_interval - (time.monotonic() - started)))


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    try:
        run()
    except KeyboardInterrupt:
        pass
