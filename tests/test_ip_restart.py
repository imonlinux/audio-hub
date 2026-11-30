#!/usr/bin/env python3
"""Unit tests for the IP Address sensor and the Restart Hub button.

Covers: discovery payloads (entity categories, device class, topics), the
IP state published at connect and on change via the 2 s tick, the restart
request file (token written atomically, non-PRESS payloads ignored), and
that the daemon registers the restart handler.

Run from the repo root:

    .venv/bin/python tests/test_ip_restart.py

No audio stack, broker, or root required; MQTT publishes are recorded via a
stub client and the /run/audiohub paths are redirected into a temp dir.
"""

import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "hubd"))
import main as hubd  # noqa: E402


class RecordingClient:
    """Stub MQTT client: records every publish instead of sending."""

    def __init__(self):
        self.published = []

    def publish(self, topic, payload, retain=False):
        self.published.append((topic, payload))
        return True

    def by_topic(self):
        return {t: p for t, p in self.published}


class FakeAudio:
    def __init__(self):
        self.volume = 0.5
        self.muted = False

    def get_lineout_volume(self):
        return self.volume

    def set_lineout_volume(self, level):
        self.volume = level

    def get_lineout_mute(self):
        return self.muted

    def set_lineout_mute(self, muted):
        self.muted = muted

    def get_bus_volume(self, bus):
        return self.volume


class FakeDucking:
    def __init__(self):
        self.ducking_enabled = True

    def set_enabled(self, enabled):
        self.ducking_enabled = enabled

    def snapshot(self):
        return {"ducking_enabled": True, "ducked": False,
                "music": False, "bt": False, "tv": False}


def make_config(**overrides):
    kwargs = dict(
        hostname="t", device_id="t_dev", device_name="T",
        mqtt_host="x", mqtt_port=1883, mqtt_username="u", mqtt_password="p")
    kwargs.update(overrides)
    return hubd.HubConfig(**kwargs)


class ImmediateLoop:
    """Runs call_soon_threadsafe callbacks synchronously (tests the full
    paho _on_message -> loop -> handler path without a real loop)."""

    def call_soon_threadsafe(self, fn, *args):
        fn(*args)


def mqtt_msg(topic: str, payload: str):
    return type("M", (), {"topic": topic, "payload": payload.encode()})()


class IpRestartFixture:
    """HubDaemon with the reboot request redirected into a temp dir and the
    primary IP stubbed."""

    def __init__(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_home = os.environ.get("HOME")
        os.environ["HOME"] = self._tmp.name
        run_dir = os.path.join(self._tmp.name, "run")
        os.makedirs(run_dir, exist_ok=True)
        self.request_path = os.path.join(run_dir, "reboot-request")
        self._patches = [
            mock.patch.object(hubd, "REBOOT_REQUEST_PATH", self.request_path),
        ]
        for p in self._patches:
            p.start()
        self.daemon = hubd.HubDaemon(make_config())
        self.daemon.audio = FakeAudio()
        self.daemon.ducking = FakeDucking()
        self.daemon.mqtt._loop = ImmediateLoop()
        self.client = RecordingClient()
        self.daemon.mqtt.client = self.client

    def __enter__(self):
        return self.daemon

    def __exit__(self, *exc):
        for p in self._patches:
            p.stop()
        if self._old_home is None:
            del os.environ["HOME"]
        else:
            os.environ["HOME"] = self._old_home
        self._tmp.cleanup()

    # -- helpers -------------------------------------------------------------
    def press_restart(self, payload="PRESS"):
        self.daemon.mqtt._on_message(
            self.daemon.mqtt.client,
            None,
            mqtt_msg("t_dev/restart/set", payload))

    def request_token(self):
        with open(self.request_path) as f:
            return f.read().strip()

    def payloads_for(self, topic):
        return [p for t, p in self.client.published if t == topic]


class TestDiscovery(unittest.TestCase):
    def test_ip_sensor_payload(self):
        fx = IpRestartFixture()
        with fx as d:
            fx.daemon.mqtt._publish_discovery(fx.client)
            topic = "homeassistant/sensor/t_dev_ip_address/config"
            payload = json.loads(fx.client.by_topic()[topic])
        self.assertEqual(payload["name"], "IP Address")
        self.assertEqual(payload["state_topic"], "t_dev/ip_address/state")
        self.assertEqual(payload["entity_category"], "diagnostic")
        self.assertEqual(payload["icon"], "mdi:ip-network")
        self.assertIn("availability_topic", payload)
        self.assertIn("device", payload)

    def test_restart_button_payload(self):
        fx = IpRestartFixture()
        with fx as d:
            fx.daemon.mqtt._publish_discovery(fx.client)
            topic = "homeassistant/button/t_dev_restart/config"
            payload = json.loads(fx.client.by_topic()[topic])
        self.assertEqual(payload["name"], "Restart Hub")
        self.assertEqual(payload["command_topic"], "t_dev/restart/set")
        self.assertEqual(payload["payload_press"], "PRESS")
        self.assertEqual(payload["device_class"], "restart")
        self.assertEqual(payload["entity_category"], "config")
        self.assertIn("availability_topic", payload)


class TestRestartRequest(unittest.TestCase):
    def test_press_writes_token_file(self):
        fx = IpRestartFixture()
        with fx as d:
            fx.press_restart()
            token = fx.request_token()
            self.assertTrue(token)
            self.assertNotIn("\n", token)

    def test_second_press_rewrites_file(self):
        fx = IpRestartFixture()
        with fx as d:
            fx.press_restart()
            first = fx.request_token()
            fx.press_restart()
            second = fx.request_token()
            self.assertNotEqual(first, second)

    def test_non_press_payload_ignored(self):
        fx = IpRestartFixture()
        with fx as d:
            fx.press_restart("GO")
            self.assertFalse(os.path.exists(fx.request_path))

    def test_unwritable_request_path_is_tolerated(self):
        fx = IpRestartFixture()
        with fx as d:
            # Replace the (patched) path with a directory so open() fails;
            # the handler must log and return, not raise into paho.
            os.makedirs(fx.request_path, exist_ok=True)
            fx.press_restart()  # must not raise
            self.assertTrue(os.path.isdir(fx.request_path))


class TestIpAddressSensor(unittest.TestCase):
    def test_initial_state_publishes_ip(self):
        fx = IpRestartFixture()
        with fx as d:
            with mock.patch.object(d.mqtt, "_primary_ip",
                                   return_value="10.0.1.5"):
                d.mqtt.attach_state_provider(d._snapshot)
                d.mqtt._publish_initial_state()
            self.assertEqual(fx.payloads_for("t_dev/ip_address/state"),
                             ["10.0.1.5"])

    def test_tick_publishes_on_change_only(self):
        fx = IpRestartFixture()
        with fx as d:
            ips = iter(["10.0.1.5", "10.0.1.5", "10.0.1.6", "10.0.1.6"])
            with mock.patch.object(d.mqtt, "_primary_ip",
                                   side_effect=lambda: next(ips)):
                d._ip_address_tick()
                d._ip_address_tick()
                self.assertEqual(len(fx.payloads_for(
                    "t_dev/ip_address/state")), 1)
                d._ip_address_tick()
                d._ip_address_tick()
                self.assertEqual(
                    fx.payloads_for("t_dev/ip_address/state"),
                    ["10.0.1.5", "10.0.1.6"])

    def test_unknown_ip_not_published(self):
        fx = IpRestartFixture()
        with fx as d:
            with mock.patch.object(d.mqtt, "_primary_ip", return_value=None):
                d._ip_address_tick()
            self.assertEqual(fx.payloads_for("t_dev/ip_address/state"), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
