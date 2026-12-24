import os
import tempfile
import unittest
from unittest import mock

from helpers import intergas_hre


class ConfigTest(unittest.TestCase):
    def parse(self, argv, env=None):
        with mock.patch.dict(os.environ, env or {}, clear=True):
            return intergas_hre.parse_args(argv)

    def test_existing_flags_still_work(self):
        args = self.parse(['--mqtt-user', 'u', '--mqtt-password', 'p', '--port', '/dev/ttyUSB0'])
        self.assertEqual((args.mqtt_user, args.mqtt_password, args.port), ('u', 'p', '/dev/ttyUSB0'))
        self.assertEqual((args.mqtt_host, args.mqtt_port), ('homeassistant.local', 1883))

    def test_environment(self):
        args = self.parse([], {'INTERGAS_SERIAL_PORT': '/dev/x', 'INTERGAS_MQTT_PASSWORD': 'secret',
                               'INTERGAS_MQTT_HOST': 'broker', 'INTERGAS_MQTT_PORT': '1884'})
        self.assertEqual((args.port, args.mqtt_password, args.mqtt_host, args.mqtt_port), ('/dev/x', 'secret', 'broker', 1884))

    def test_flag_wins_over_environment(self):
        self.assertEqual(self.parse(['--port', '/dev/a'], {'INTERGAS_SERIAL_PORT': '/dev/b'}).port, '/dev/a')

    def test_password_file(self):
        with tempfile.NamedTemporaryFile('w', delete=False) as f:
            f.write('from-file\n')
        self.addCleanup(os.unlink, f.name)
        self.assertEqual(self.parse(['--port', 'x', '--mqtt-password-file', f.name]).mqtt_password, 'from-file')

    def test_tls_default_port(self):
        self.assertEqual(self.parse(['--port', 'x'], {'INTERGAS_MQTT_TLS': '1'}).mqtt_port, 8883)

    def test_port_is_required(self):
        with self.assertRaises(SystemExit), mock.patch('sys.stderr'):
            self.parse([])


if __name__ == '__main__':
    unittest.main()
