"""INA3221 voltage monitor: bus voltage (CH1) and battery level from CH2."""
import glob
import logging
import re

import smbus2

from device_info import get_device_model

logger = logging.getLogger(__name__)

INA_ADDRESS = 0x40

REG_CONFIG = 0x00
REG_CH1_BUS_V = 0x02
REG_CH2_BUS_V = 0x04
REG_MANUF_ID = 0xFE

TI_MANUFACTURER_ID = 0x5449  # Texas Instruments

_cached_bus_number = None


def _read_swapped_word(bus, reg):
    """Read a 16-bit register (INA sends the high byte first)."""
    try:
        raw = bus.read_word_data(INA_ADDRESS, reg)
        return ((raw & 0xFF) << 8) | (raw >> 8)
    except OSError:
        return None


def _bus_numbers():
    numbers = []
    for path in glob.glob("/dev/i2c-*"):
        match = re.search(r"i2c-(\d+)$", path)
        if match:
            numbers.append(int(match.group(1)))
    return sorted(numbers)


def _find_ina_bus():
    """Find the I2C bus with the INA3221 (verified by manufacturer ID)."""
    for number in _bus_numbers():
        try:
            with smbus2.SMBus(number) as bus:
                if _read_swapped_word(bus, REG_MANUF_ID) == TI_MANUFACTURER_ID:
                    return number
                # Clones without a valid ID: accept if the registers answer.
                if (_read_swapped_word(bus, REG_CONFIG) is not None
                        and _read_swapped_word(bus, REG_CH1_BUS_V) is not None):
                    return number
        except OSError:
            continue
    return None


def _battery_percent(voltage, min_v, max_v):
    percent = (voltage - min_v) / (max_v - min_v) * 100
    return int(max(0, min(100, percent)))


def battery_percent_2s(voltage):
    return _battery_percent(voltage, 6.2, 8.4)


def battery_percent_3s(voltage):
    return _battery_percent(voltage, 9.3, 12.6)


def _battery_level(voltage):
    model = (get_device_model() or "").lower()
    if "jetson" in model or "orin" in model:
        return battery_percent_3s(voltage)
    return battery_percent_2s(voltage)  # RK3576 and anything else: 2S pack


def get_voltages():
    """Return (voltage_ch1, battery_percent). (0.0, 0) if the sensor is missing."""
    global _cached_bus_number

    if _cached_bus_number is None:
        _cached_bus_number = _find_ina_bus()
        if _cached_bus_number is None:
            return 0.0, 0

    try:
        with smbus2.SMBus(_cached_bus_number) as bus:
            raw_v1 = _read_swapped_word(bus, REG_CH1_BUS_V)
            raw_v2 = _read_swapped_word(bus, REG_CH2_BUS_V)
        if raw_v1 is None or raw_v2 is None:
            raise OSError("INA3221 read failed")
        # The lowest 3 bits are flags; one step is 8 mV.
        v1 = (raw_v1 >> 3) * 0.008
        v2 = (raw_v2 >> 3) * 0.008
        return round(v1, 2), _battery_level(v2)
    except OSError:
        _cached_bus_number = None  # wire pulled: rescan next time
        return 0.0, 0
    except Exception:
        logger.exception("Unexpected INA3221 error")
        _cached_bus_number = None
        return 0.0, 0


if __name__ == "__main__":
    import time

    logging.basicConfig(level=logging.INFO)
    while True:
        print(get_voltages())
        time.sleep(1)
