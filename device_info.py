"""Static device information (hostname, serial, model, camera, Wi-Fi MAC)."""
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


def get_wifi_mac(interface="wlP1p1s0"):
    return read_file(f"/sys/class/net/{interface}/address")


def get_device_info(video_device="video0"):
    return {
        "device_name": socket.gethostname(),
        "device_serial_number": get_device_serial(),
        "device_model": get_device_model(),
        "camera_model": get_camera_model(video_device),
    }


if __name__ == "__main__":
    print(get_device_info("video0"))
