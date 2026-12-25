import os
import socket
import tempfile
import unittest
from unittest import mock

from helpers import FakeClock, FakeSerialPort, intergas_hre


class FakeMQTT:
    def __init__(self):
        self.available = []

    def is_flapping(self):
        return False

    def is_stuck_offline(self):
        return False

    def set_available(self, available):
        self.available.append(available)

    def publish_data(self, data):
        pass


class DeadSerialTest(unittest.TestCase):
    def test_reopens_then_exits_when_the_boiler_stays_silent(self):
        clock = FakeClock()
        port = FakeSerialPort([])          # every read returns b''
        FakeSerialPort.opened = 0
        mqtt_handler = FakeMQTT()
        with mock.patch.object(intergas_hre.serial, 'Serial', port), \
                mock.patch.object(intergas_hre.time, 'monotonic', clock.monotonic), \
                mock.patch.object(intergas_hre.time, 'sleep', clock.sleep):
            with self.assertRaises(SystemExit) as exit:
                intergas_hre.get_packet(mqtt_handler, '/dev/null', False, False)
        self.assertEqual(exit.exception.code, 2)
        self.assertGreater(FakeSerialPort.opened, 1)
        self.assertIn(False, mqtt_handler.available)
        self.assertGreaterEqual(clock.now - 1000.0, intergas_hre.SERIAL_MAX_DEAD)


class SdNotifyTest(unittest.TestCase):
    def test_sends_datagram_to_notify_socket(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'notify')
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as server:
                server.bind(path)
                with mock.patch.dict(os.environ, {'NOTIFY_SOCKET': path}):
                    intergas_hre.sd_notify('WATCHDOG=1')
                self.assertEqual(server.recv(64), b'WATCHDOG=1')

    def test_noop_without_systemd(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            intergas_hre.sd_notify('READY=1')


if __name__ == '__main__':
    unittest.main()
