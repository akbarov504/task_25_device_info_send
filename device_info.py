"""Static device information (hostname, serial, model, camera, Wi-Fi MAC)."""
import glob
import os
import re
import socket


def read_file(path):
    """Read a sysfs/devicetree file. Returns a clean string or None."""
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError:
        return None
    text = raw.replace(b"\x00", b"").decode("utf-8", errors="ignore").strip()
    return text or None


def get_device_model():
    return read_file("/proc/device-tree/model")


def get_device_serial():
    return (
        read_file("/proc/device-tree/serial-number")
        or read_file("/sys/firmware/devicetree/base/serial-number")
    )


def get_camera_model(video_device="video0"):
    return read_file(f"/sys/class/video4linux/{video_device}/name")


V4L_DIR = "/sys/class/video4linux"
# Rockchip camera sensor sub-devices are named "m00_f_imx415 9-0037"
_MIPI_SENSOR_RE = re.compile(r"^m\d+_[a-z]_(\S+)\s+(\d+-[0-9a-f]{4})$")


def list_cameras():
    """Return the connected cameras as a sorted list of readable names.

    - USB cameras: every uvcvideo device counted once, even though it exposes
      several /dev/video* nodes.
    - MIPI cameras: image sensors registered as V4L2 sub-devices (e.g. imx415).
    """
    cameras = {}

    for node in glob.glob(f"{V4L_DIR}/video*"):
        device = os.path.realpath(os.path.join(node, "device"))
        if "/usb" not in device:
            continue
        key = device.rsplit(":", 1)[0]  # strip the ":1.0" interface suffix
        if key not in cameras:
            cameras[key] = "USB: " + (read_file(os.path.join(node, "name")) or "camera")

    for node in glob.glob(f"{V4L_DIR}/v4l-subdev*"):
        match = _MIPI_SENSOR_RE.match(read_file(os.path.join(node, "name")) or "")
        if match:
            cameras[f"i2c-{match.group(2)}"] = f"MIPI: {match.group(1)} ({match.group(2)})"

    return sorted(cameras.values())


def get_wifi_mac(interface="wlP1p1s0"):
    return read_file(f"/sys/class/net/{interface}/address")


def get_device_info(video_device="video0"):
    return {
        "device_name": socket.gethostname(),
        "device_serial_number": get_device_serial(),
        "device_model": get_device_model(),
        "camera_model": get_camera_model(video_device),
        "cameras": list_cameras(),
    }


if __name__ == "__main__":
    print(get_device_info("video0"))
