import unittest
from unittest import mock

from helpers import intergas_hre


class FakeClient:
    def __init__(self, connected=True):
        self.connected = connected
        self.published = []

    def is_connected(self):
        return self.connected

    def publish(self, topic, payload, qos=0, retain=False):
        self.published.append((topic.split('/')[-2], payload))
        return mock.Mock(rc=intergas_hre.mqtt.MQTT_ERR_SUCCESS)


def readings(**values):
    data = {sensor_id: 0 for sensor_id in intergas_hre.SENSORS}
    data.update(values)
    return data


class PublishTest(unittest.TestCase):
    def setUp(self):
        self.handler = intergas_hre.MQTTHandler(None, None)
        self.handler.client = FakeClient()
        self.now = 1000.0
        patcher = mock.patch.object(intergas_hre.time, 'monotonic', lambda: self.now)
        patcher.start()
        self.addCleanup(patcher.stop)

    def publish(self, **values):
        self.handler.client.published = []
        self.handler.publish_data(readings(**values))
        return dict(self.handler.client.published)

    def test_first_publish_sends_everything(self):
        self.assertEqual(len(self.publish(flow_temp=45.0)), len(intergas_hre.SENSORS))

    def test_small_change_waits_for_max_age(self):
        self.publish(flow_temp=45.0)
        self.now += 2
        self.assertEqual(self.publish(flow_temp=45.1), {})
        self.now += intergas_hre.PUBLISH_MAX_AGE
        self.assertEqual(self.publish(flow_temp=45.1), {'flow_temp': '45.1'})

    def test_large_change_goes_out_immediately(self):
        self.publish(flow_temp=45.0)
        self.now += 2
        self.assertEqual(self.publish(flow_temp=45.3), {'flow_temp': '45.3'})

    def test_start_and_stop_edges_go_out_immediately(self):
        self.publish(fan_speed=0)
        self.now += 2
        self.assertEqual(self.publish(fan_speed=50), {'fan_speed': '50'})
        self.now += 2
        self.assertEqual(self.publish(fan_speed=0), {'fan_speed': '0'})

    def test_unlisted_sensors_publish_every_change(self):
        self.publish(temp_setpoint=40.0)
        self.now += 2
        self.assertEqual(self.publish(temp_setpoint=40.1), {'temp_setpoint': '40.1'})

    def test_nothing_is_queued_while_disconnected(self):
        self.handler.client.connected = False
        self.assertEqual(self.publish(flow_temp=45.0), {})

    def test_nan_is_published_as_unknown(self):
        self.assertEqual(self.publish(flow_temp=float('nan'))['flow_temp'], 'None')


if __name__ == '__main__':
    unittest.main()
