import logging
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import intergas_hre  # noqa: E402

# The script creates its loggers in __main__; give the tests plain ones
intergas_hre.logger = logging.getLogger("test")
intergas_hre.mqtt_logger = logging.getLogger("test.mqtt")
intergas_hre.data_logger = logging.getLogger("test.data")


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
