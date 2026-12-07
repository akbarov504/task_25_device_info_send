#!/usr/bin/env python3
"""Resource usage (CPU, RAM, disk, temperature, GPU, NPU) for Rockchip boards."""
import glob
import logging
import os
import re
import time

import psutil

from storage_info import get_storage

log = logging.getLogger(__name__)

NPU_PATH ="/sys/kernel/debug/rknpu/load"  # needs root (debugfs)
GPU_PATHS = ["/sys/class/devfreq/fb000000.gpu/load"]
GPU_GLOB = "/sys/class/devfreq/*.gpu/load"
THERMAL_DIR = "/sys/class/thermal"
SOC_THERMAL_TYPES = ("soc-thermal", "cpu-thermal", "center-thermal")
NPU_CORES = 2  # RK3576 has two NPU cores


def _read_text(path):
    try:
        with open(path, "r") as f:
            return f.read().strip()
    except OSError:
        return None


# ==========================================
#          GPU & NPU USAGE - ROCKCHIP
# ==========================================
_warned = set()


def _warn_once(key, message):
    if key not in _warned:
        _warned.add(key)
        log.warning(message)


def get_gpu_usage_rk():
    """GPU load in percent (int). Handles the "12@300000000Hz" format."""
    for path in GPU_PATHS + sorted(glob.glob(GPU_GLOB)):
        content = _read_text(path)
        if content:
            try:
                return int(content.split("@")[0].strip())
            except ValueError:
                continue
    _warn_once("gpu", "GPU load file not readable, reporting 0")
    return 0


def get_npu_usage_rk():
    """Per-core NPU load in percent: list of NPU_CORES ints."""
    content = _read_text(NPU_PATH)
    if content is None:
        _warn_once("npu", f"{NPU_PATH} not readable (run as root), reporting 0")
    cores = [int(x) for x in re.findall(r"(\d+)\s*%", content or "")]
    cores = cores[:NPU_CORES]
    cores += [0] * (NPU_CORES - len(cores))
    return cores


# ==========================================
#                TEMPERATURE
# ==========================================
def get_temperature():
    """SoC temperature in Celsius (float), 0.0 if it cannot be read."""
    try:
        zones = sorted(glob.glob(os.path.join(THERMAL_DIR, "thermal_zone*")))
    except OSError:
        zones = []

    for zone in zones:
        if _read_text(os.path.join(zone, "type")) in SOC_THERMAL_TYPES:
            temp = _read_text(os.path.join(zone, "temp"))
            if temp and temp.lstrip("-").isdigit():
                return round(int(temp) / 1000.0, 1)

    # Fallback: first zone
    temp = _read_text(os.path.join(THERMAL_DIR, "thermal_zone0", "temp"))
    if temp and temp.lstrip("-").isdigit():
        return round(int(temp) / 1000.0, 1)
    return 0.0


# ==========================================
#             COLLECT DEVICE STATUS
# ==========================================
def collect_status():
    storage = get_storage()
    npu = get_npu_usage_rk()
    return {
        "cpu": int(psutil.cpu_percent(interval=1)),
        "ram": int(psutil.virtual_memory().percent),
        "diskFree": storage["freeMB"],
        "diskTotal": storage["totalMB"],
        "diskUsed": storage["usedMB"],
        "temperature": get_temperature(),
        "gpu": get_gpu_usage_rk(),
        "npu": round(sum(npu) / len(npu)),  # average over all cores
        "npu1": npu[0],
        "npu2": npu[1],
    }


if __name__ == "__main__":
    while True:
        print(collect_status())
        time.sleep(3)
