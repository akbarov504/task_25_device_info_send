"""Internal storage usage of the physical disk(s) (eMMC / NVMe / SSD).

On overlay-root systems "/" only shows the writable partition, not the real
device. Here we sum the physical disks and every mounted partition on them.
"""
import os

import psutil

MB = 1024 * 1024
_IGNORED_PREFIXES = ("loop", "ram", "zram", "nbd", "dm-", "md")


def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def _parent_disk(name):
    """Whole-disk name for a block device or partition name, or None."""
    if os.path.exists(f"/sys/block/{name}"):
        return name
    real = os.path.realpath(f"/sys/class/block/{name}")
    parent = os.path.basename(os.path.dirname(real))
    return parent if os.path.exists(f"/sys/block/{parent}") else None


def _is_internal_disk(disk):
    if disk.startswith(_IGNORED_PREFIXES):
        return False
    return _read(f"/sys/block/{disk}/removable") != "1"


def _disk_size_bytes(disk):
    sectors = _read(f"/sys/block/{disk}/size")
    return int(sectors) * 512 if sectors and sectors.isdigit() else 0


def get_storage():
    """Return {"totalMB", "freeMB", "usedMB", "disks": {...}}.

    totalMB: real capacity of the internal disk(s)
    freeMB:  space actually available on their mounted partitions
    usedMB:  totalMB - freeMB
    """
    disks = {}
    seen = set()

    for part in psutil.disk_partitions(all=False):
        name = os.path.basename(part.device)  # "/root/dev/mmcblk0p3" -> "mmcblk0p3"
        if name in seen:
            continue
        disk = _parent_disk(name)
        if not disk or not _is_internal_disk(disk):
            continue
        try:
            usage = psutil.disk_usage(part.mountpoint)
        except OSError:
            continue
        seen.add(name)
        entry = disks.setdefault(
            disk, {"size": _disk_size_bytes(disk), "free": 0, "partitions": {}}
        )
        entry["free"] += usage.free
        entry["partitions"][part.mountpoint] = {
            "sizeMB": int(usage.total / MB),
            "usedMB": int(usage.used / MB),
            "freeMB": int(usage.free / MB),
        }

    total = sum(d["size"] for d in disks.values())
    free = sum(d["free"] for d in disks.values())

    if total <= 0:  # no physical disk found: fall back to "/"
        usage = psutil.disk_usage("/")
        total, free = usage.total, usage.free

    free = min(free, total)
    return {
        "totalMB": int(total / MB),
        "freeMB": int(free / MB),
        "usedMB": int((total - free) / MB),
        "disks": disks,
    }


if __name__ == "__main__":
    import json

    print(json.dumps(get_storage(), indent=2))
