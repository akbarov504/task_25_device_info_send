"""MPU6050 (G-sensor) health check.

`mpu_is_ok()` returns True when the sensor is present on any I2C bus, awake and
its accelerometer data is still changing.
"""
import glob
import re
import struct
import time

import smbus2

MPU_ADDRESSES = (0x68, 0x69)  # 0x69 when the AD0 pin is pulled high
VALID_WHO_AM_I = {0x68, 0x69, 0x70, 0x71, 0x72, 0x73}

WHO_AM_I = 0x75
PWR_MGMT_1 = 0x6B
ACCEL_XOUT_H = 0x3B
SLEEP_BIT = 0x40

# Internal state
_location = None          # (bus_number, address) once the sensor was found
_last_sample = None       # last (x, y, z) reading
_last_change = 0.0        # monotonic time when the reading last changed


def _wake(bus, address):
    """The MPU6050 powers up in sleep mode, where its data never changes."""
    bus.write_byte_data(address, PWR_MGMT_1, 0x00)
    time.sleep(0.05)


def _is_mpu(bus, address):
    return bus.read_byte_data(address, WHO_AM_I) in VALID_WHO_AM_I


def _bus_numbers():
    numbers = []
    for path in glob.glob("/dev/i2c-*"):
        match = re.search(r"i2c-(\d+)$", path)
        if match:
            numbers.append(int(match.group(1)))
    return sorted(numbers)


def _find_sensor():
    """Scan all I2C buses. Returns (bus_number, address) or None."""
    for bus_num in _bus_numbers():
        try:
            with smbus2.SMBus(bus_num) as bus:
                for address in MPU_ADDRESSES:
                    try:
                        if _is_mpu(bus, address):
                            _wake(bus, address)
                            return bus_num, address
                    except OSError:
                        continue
        except OSError:
            continue
    return None


def _read_accel(bus, address):
    """Read X, Y, Z in a single burst so the values belong to one sample."""
    raw = bus.read_i2c_block_data(address, ACCEL_XOUT_H, 6)
    return struct.unpack(">hhh", bytes(raw))


def _reset_location():
    global _location
    _location = None


def mpu_is_ok(check_freeze=True, freeze_timeout=3):
    """Return True if the MPU6050 works properly, False otherwise.

    check_freeze:   treat identical readings as a fault
    freeze_timeout: seconds the readings may stay identical
    """
    global _location, _last_sample, _last_change

    if _location is None:
        _location = _find_sensor()
        if _location is None:
            return False

    bus_num, address = _location
    try:
        with smbus2.SMBus(bus_num) as bus:
            if not _is_mpu(bus, address):
                _reset_location()
                return False

            # The sensor may have been power-cycled and fallen asleep again.
            if bus.read_byte_data(address, PWR_MGMT_1) & SLEEP_BIT:
                _wake(bus, address)

            sample = _read_accel(bus, address)
    except OSError:
        _reset_location()
        return False

    if not check_freeze:
        return True

    now = time.monotonic()
    if _last_sample is None or sample != _last_sample:
        _last_sample = sample
        _last_change = now
        return True

    if now - _last_change > freeze_timeout:
        # Identical data for too long: probably a bus lock-up, rescan next time.
        _reset_location()
        return False
    return True


if __name__ == "__main__":
    while True:
        print(mpu_is_ok())
        time.sleep(1)
