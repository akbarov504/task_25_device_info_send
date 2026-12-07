#!/usr/bin/env python3
"""Collect device health data and send it to the server every few minutes."""
import logging
import re
import subprocess
import threading
import time
from datetime import datetime, timezone

import requests

import g_sensor_monitor  # noqa: E402
from device_info import get_device_model, list_cameras  # noqa: E402

try:
    import ina3221
except ImportError:  # not available on dev machines
    ina3221 = None

URL = "https://dev-gw.tracksafe365.com/services/glsstream/api/mini-pc-healths/send"
SEND_INTERVAL = 5 * 60          # seconds between sends
HTTP_TIMEOUT = 15               # seconds
CMD_TIMEOUT = 10                # seconds for lsusb / mmcli
AI_MODEL_VERSION = "v1.0.0"
EXPECTED_CAMERAS = 2            # "in" and "out" cameras
G_SENSOR_FREEZE_TIMEOUT = 7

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


def are_cameras_connected(expected_count=EXPECTED_CAMERAS):
    """True when both cameras (in + out: one USB, one MIPI) are present."""
    try:
        cameras = list_cameras()
    except Exception:
        log.exception("Camera detection failed")
        return False
    if len(cameras) < expected_count:
        log.warning("Cameras: %d of %d found: %s", len(cameras), expected_count, cameras)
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
        "state": False,         # data connection is up
        "modem_state": False,   # modem is present and answers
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

    # Enable signal polling once per modem, not on every loop.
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
def build_payload(resource_module):
    modem = get_modem_info_mmcli()
    voltage, battery = get_power()
    res = collect_resources(resource_module)

    return {
        "deviceDateTime": utc_now(),
        "cameraConnected": are_cameras_connected(),
        "connectivityStatus": modem["state"],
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
#                 MAIN LOOP
# ==========================================
def run(stop_event=None, interval=SEND_INTERVAL, once=False, dry_run=False):
    """Collect and send until `stop_event` is set (or once, if requested)."""
    stop_event = stop_event or threading.Event()

    model = get_device_model()
    try:
        resource_module = load_resource_module(model)
    except ImportError:
        log.exception("Resource module for %r is missing", model)
        resource_module = None
    if resource_module is None:
        log.warning("Unsupported device model %r: CPU/GPU/NPU data will be 0", model)

    while not stop_event.is_set():
        started = time.monotonic()
        try:
            payload = build_payload(resource_module)
            log.info("Payload: %s", payload)
            if not dry_run:
                send_payload(payload)
        except Exception:
            log.exception("Iteration failed")  # never let the loop die
        if once:
            break
        # Interruptible sleep: wakes immediately on shutdown.
        stop_event.wait(max(0.0, interval - (time.monotonic() - started)))


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    try:
        run()
    except KeyboardInterrupt:
        pass
