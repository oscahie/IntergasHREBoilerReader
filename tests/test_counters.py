import struct
import unittest

from helpers import FakeSerial, intergas_hre


def hn_frame(gas_heating_raw=0, heating_hours=0):
    data = bytearray(32)
    data[4:6] = struct.pack('<H', heating_hours)
    data[16:20] = struct.pack('<I', gas_heating_raw)
    return bytes(data)


class DecodeTest(unittest.TestCase):
    def test_gas_meter_scale(self):
        self.assertAlmostEqual(intergas_hre.parse_stats_response(hn_frame(74751))['gas_meter_heating'], 7.4751)

    def test_counters_are_unsigned(self):
        stats = intergas_hre.parse_stats_response(hn_frame(0x80000000, 0x8000))
        self.assertEqual(stats['heating_hours'], 32768)
        self.assertGreater(stats['gas_meter_heating'], 0)


class QueryStatsTest(unittest.TestCase):
    def test_skips_a_torn_read(self):
        torn = hn_frame(74752 - 256)
        ser = FakeSerial([torn, hn_frame(74752), hn_frame(74753)])
        self.assertAlmostEqual(intergas_hre.query_stats(ser)['gas_meter_heating'], 7.4753)

    def test_accepts_a_counter_moving_while_burning(self):
        ser = FakeSerial([hn_frame(74751), hn_frame(74755)])
        self.assertAlmostEqual(intergas_hre.query_stats(ser)['gas_meter_heating'], 7.4755)

    def test_gives_up_when_reads_keep_disagreeing(self):
        ser = FakeSerial([hn_frame(1000), hn_frame(744), hn_frame(1000), hn_frame(744)])
        self.assertIsNone(intergas_hre.query_stats(ser))

    def test_short_read_does_not_count(self):
        good = hn_frame(5)
        ser = FakeSerial([good, good[:31], good])
        self.assertIsNone(intergas_hre.query_stats(ser, attempts=3))

    def test_hours_must_match(self):
        ser = FakeSerial([hn_frame(5, heating_hours=10), hn_frame(5, heating_hours=266)])
        self.assertIsNone(intergas_hre.query_stats(ser, attempts=2))


class CounterGuardTest(unittest.TestCase):
    def setUp(self):
        self.guard = intergas_hre.CounterGuard()

    def gas(self, value):
        return self.guard.filter({'gas_meter_heating': value})['gas_meter_heating']

    def test_increase_passes(self):
        self.assertEqual([self.gas(v) for v in (7.47, 7.48, 7.50)], [7.47, 7.48, 7.50])

    def test_single_drop_is_held(self):
        self.gas(7.4751)
        self.assertEqual(self.gas(7.4496), 7.4751)
        self.assertEqual(self.gas(7.4760), 7.4760)

    def test_never_publishes_a_decrease_after_a_high_spike(self):
        published = [self.gas(v) for v in (7.4751, 7.5007, 7.4752, 7.4800, 7.5010)]
        self.assertEqual(published, sorted(published))

    def test_implausible_jump_is_held(self):
        self.gas(7.4751)
        self.assertEqual(self.gas(1913.6), 7.4751)
        self.assertEqual(self.gas(7.48), 7.48)

    def test_real_reset_is_accepted_after_confirmation(self):
        self.gas(7.4751)
        self.assertEqual([self.gas(0.0) for _ in range(3)], [7.4751, 7.4751, 0.0])

    def test_other_fields_untouched(self):
        self.assertEqual(self.guard.filter({'gas_meter_heating': 1.0, 'x': 'y'})['x'], 'y')


if __name__ == '__main__':
    unittest.main()
