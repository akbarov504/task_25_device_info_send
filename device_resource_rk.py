#!/usr/bin/env python3
"""Resource usage (CPU, RAM, disk, temperature, GPU, NPU) for Rockchip boards."""
import glob
import os
import re
import time

import psutil

NPU_PATH = "/sys/kernel/debug/rknpu/load"  # needs root (debugfs)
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
def get_gpu_usage_rk():
    """GPU load in percent (int). Handles the "12@300000000" format."""
    for path in GPU_PATHS + sorted(glob.glob(GPU_GLOB)):
        content = _read_text(path)
        if content:
            try:
                return int(content.split("@")[0].strip())
            except ValueError:
                continue
    return 0


def get_npu_usage_rk():
    """Per-core NPU load in percent: list of NPU_CORES ints."""
    content = _read_text(NPU_PATH) or ""
    cores = [int(x) for x in re.findall(r"(\d+)\s*%", content)]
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


def get_size_mb(bytes_val):
    return round(bytes_val / (1024 * 1024), 2)


# ==========================================
#             COLLECT DEVICE STATUS
# ==========================================
def collect_status():
    disk = psutil.disk_usage("/")
    npu = get_npu_usage_rk()
    return {
        "cpu": int(psutil.cpu_percent(interval=1)),
        "ram": int(psutil.virtual_memory().percent),
        "diskFree": int(get_size_mb(disk.free)),
        "diskTotal": int(get_size_mb(disk.total)),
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
