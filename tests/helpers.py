import logging
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import intergas_hre  # noqa: E402

# The script creates its loggers in __main__; give the tests plain ones
_quiet = logging.getLogger("test")
_quiet.addHandler(logging.NullHandler())
_quiet.propagate = False
intergas_hre.logger = _quiet
intergas_hre.mqtt_logger = _quiet
intergas_hre.data_logger = _quiet


def frame(**fields):
    """A 32-byte response with the given {byte index: value} pairs (keys as b0, b1, ...)"""
    data = bytearray(32)
    for key, value in fields.items():
        data[int(key[1:])] = value
    return bytes(data)


class FakeSerial:
    """Returns the given responses in order from read(); records what was written"""
    def __init__(self, responses):
        self.responses = list(responses)
        self.written = []

    def reset_input_buffer(self):
        pass

    def write(self, data):
        self.written.append(data)

    def read(self, size):
        return self.responses.pop(0) if self.responses else b''


class FakeSerialPort(FakeSerial):
    """Stands in for serial.Serial(...) as a context manager"""
    opened = 0

    def __init__(self, responses):
        super().__init__(responses)

    def __call__(self, *args, **kwargs):
        FakeSerialPort.opened += 1
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeClock:
    """Replaces time.monotonic/time.sleep so loops run instantly"""
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
