#!/usr/bin/env python3
"""Unit tests for the Bluetooth output feature (docs/bluetooth-output-spec.md).

Pure-logic coverage: MAC/option helpers, the bluetoothctl output parsers,
the A2DP-sink endpoint filter, the unblocked output filter, BTControl
outcome verification against a stubbed bluetoothctl, the pairing entity
payloads, the command routing (scan button, devices select), and the
lifecycle tick's connect/backoff/disconnect decisions with a stubbed
BTControl. Run from the repo root:

    .venv/bin/python tests/test_bt_output.py

(The repo .venv needs pulsectl/paho-mqtt/evdev — the same system packages
the Pi installs.) No BlueZ, audio stack or broker required.
"""

import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "hubd"))
import main as hubd  # noqa: E402


A2DP_SINK_UUID = "0000110b-0000-1000-8000-00805f9b34fb"
A2DP_SRC_UUID = "0000110a-0000-1000-8000-00805f9b34fb"
AVRCP_CTRL_UUID = "0000110e-0000-1000-8000-00805f9b34fb"
AVRCP_TARGET_UUID = "0000110c-0000-1000-8000-00805f9b34fb"
OBEX_OPP_UUID = "00001105-0000-1000-8000-00805f9b34fb"
MAC = "AA:BB:CC:DD:EE:FF"

INFO_SPEAKER = (
    "Device " + MAC + " (public)\n"
    "\tName: Lounge Speaker\n"
    "\tAlias: Lounge Speaker\n"
    "\tPaired: yes\n"
    "\tTrusted: yes\n"
    "\tBlocked: no\n"
    "\tConnected: yes\n"
    "\tUUID: Audio Sink                (" + A2DP_SINK_UUID + ")\n"
    "\tUUID: A/V Remote Control        (" + AVRCP_CTRL_UUID + ")\n")

INFO_PHONE = (
    "Device 11:22:33:44:55:66 (public)\n"
    "\tName: James's Phone\n"
    "\tPaired: yes\n"
    "\tConnected: no\n"
    "\tUUID: OBEX Object Push          (" + OBEX_OPP_UUID + ")\n"
    "\tUUID: Audio Source              (" + A2DP_SRC_UUID + ")\n"
    "\tUUID: A/V Remote Control Target (" + AVRCP_TARGET_UUID + ")\n"
    "\tUUID: A/V Remote Control        (" + AVRCP_CTRL_UUID + ")\n")

# Real post-pairing SDP set captured from the hub's QC45 (C8:7B:23:9E:B8:D7):
# AVRCP Target 110c is present on headphones too — not a source signal.
INFO_BOSE_POSTPAIR = (
    "Device C8:7B:23:9E:B8:D7 (public)\n"
    "\tName: Bose QC45\n"
    "\tAlias: Bose QC45\n"
    "\tPaired: yes\n"
    "\tTrusted: yes\n"
    "\tConnected: no\n"
    "\tUUID: Serial Port               (00001101-0000-1000-8000-00805f9b34fb)\n"
    "\tUUID: Headset                   (00001108-0000-1000-8000-00805f9b34fb)\n"
    "\tUUID: Audio Sink                (" + A2DP_SINK_UUID + ")\n"
    "\tUUID: A/V Remote Control Target (" + AVRCP_TARGET_UUID + ")\n"
    "\tUUID: A/V Remote Control        (" + AVRCP_CTRL_UUID + ")\n"
    "\tUUID: Handsfree                 (0000111e-0000-1000-8000-00805f9b34fb)\n"
    "\tUUID: PnP Information           (00001200-0000-1000-8000-00805f9b34fb)\n")


def make_config(**kwargs):
    base = dict(hostname="t", device_id="t_dev", device_name="T",
                mqtt_host="h", mqtt_port=1, mqtt_username="", mqtt_password="")
    base.update(kwargs)
    return hubd.HubConfig(**base)


class ImmediateLoop:
    """Runs call_soon_threadsafe callbacks synchronously (the paho
    _on_message -> loop -> handler path without a real loop)."""

    def call_soon_threadsafe(self, fn, *args):
        fn(*args)


def mqtt_msg(topic: str, payload: str):
    return type("M", (), {"topic": topic, "payload": payload.encode()})()


class TestOptionHelpers(unittest.TestCase):
    def test_mac_from_stable_prefix(self):
        self.assertEqual(hubd.bt_mac_from_output_option(
            "bluez_sink.AA_BB_CC_DD_EE_FF"), MAC)

    def test_mac_from_full_node_name(self):
        self.assertEqual(hubd.bt_mac_from_output_option(
            "bluez_sink.AA_BB_CC_DD_EE_FF.a2dp-sink"), MAC)

    def test_non_bt_options_are_none(self):
        self.assertIsNone(hubd.bt_mac_from_output_option(
            "alsa_output.usb-DAC.analog-stereo"))
        self.assertIsNone(hubd.bt_mac_from_output_option("bus.tv"))
        self.assertIsNone(hubd.bt_mac_from_output_option(""))

    def test_prefix_stability_across_profile(self):
        self.assertEqual(
            hubd.node_prefix("bluez_sink.AA_BB_CC_DD_EE_FF.a2dp-sink"),
            "bluez_sink.AA_BB_CC_DD_EE_FF")

    def test_endpoint_label_roundtrip(self):
        label = hubd.bt_endpoint_label("Lounge Speaker", MAC)
        self.assertEqual(label, "Lounge Speaker (AA:BB:CC:DD:EE:FF)")
        self.assertEqual(hubd.bt_endpoint_mac(label), MAC)

    def test_endpoint_label_with_parens_in_name(self):
        label = hubd.bt_endpoint_label("Fun (v2)", MAC)
        self.assertEqual(hubd.bt_endpoint_mac(label), MAC)

    def test_endpoint_mac_rejects_bare_name(self):
        self.assertIsNone(hubd.bt_endpoint_mac("Lounge Speaker"))


class TestParsers(unittest.TestCase):
    def test_parse_devices(self):
        out = ("Device AA:BB:CC:DD:EE:FF Lounge Speaker\n"
               "Device 11:22:33:44:55:66 James's Phone\n")
        devs = hubd.parse_bt_devices(out)
        self.assertEqual(devs, [{"mac": "AA:BB:CC:DD:EE:FF",
                                 "name": "Lounge Speaker"},
                                {"mac": "11:22:33:44:55:66",
                                 "name": "James's Phone"}])

    def test_parse_devices_dedups_and_skips_malformed(self):
        out = ("Device AA:BB:CC:DD:EE:FF One\n"
               "Device AA:BB:CC:DD:EE:FF Again\n"
               "Device no-mac-here\n"
               "Device BB:CC:DD:EE:FF:00\n"   # no name -> malformed, skipped
               "garbage line\n")
        devs = hubd.parse_bt_devices(out)
        self.assertEqual([d["mac"] for d in devs], ["AA:BB:CC:DD:EE:FF"])

    def test_parse_info_uuids(self):
        uuids = hubd.parse_bt_info_uuids(INFO_SPEAKER)
        self.assertEqual(uuids, [A2DP_SINK_UUID, AVRCP_CTRL_UUID])
        self.assertEqual(hubd.parse_bt_info_uuids("no uuids here"), [])

    def test_excluded_endpoint_markers(self):
        # Phones and PCs carry the marker set (Audio Source / OBEX / AGs).
        self.assertTrue(hubd.is_excluded_endpoint(
            hubd.parse_bt_info_uuids(INFO_PHONE)))
        for marker in ("0000110a", "00001105", "00001106",
                       "00001112", "0000111f"):
            self.assertTrue(hubd.is_excluded_endpoint([marker + "-0000-1000-8000-00805f9b34fb"]))
        # The QC45 post-pairing: AVRCP Target 110c on every audio device —
        # kept, not read as a source signal.
        self.assertFalse(hubd.is_excluded_endpoint(
            hubd.parse_bt_info_uuids(INFO_SPEAKER)))
        self.assertFalse(hubd.is_excluded_endpoint(
            hubd.parse_bt_info_uuids(INFO_BOSE_POSTPAIR)))
        # Pre-pair LE advert: no roles at all — kept.
        self.assertFalse(hubd.is_excluded_endpoint([]))
        self.assertFalse(hubd.is_excluded_endpoint(
            ["0000febe-0000-1000-8000-00805f9b34fb"]))

    def test_pair_outcome(self):
        self.assertTrue(hubd.bt_pair_output_ok("Pairing successful"))
        self.assertTrue(hubd.bt_pair_output_ok(
            "Failed to pair: org.bluez.Error.AlreadyExists"))
        self.assertFalse(hubd.bt_pair_output_ok("Failed to connect"))


class TestOutputFilter(unittest.TestCase):
    def test_bt_sinks_are_selectable_outputs(self):
        sinks = ["bus.tv", "auto_null.sink",
                 "alsa_output.platform.stereo-fallback",
                 "bluez_sink.AA_BB_CC_DD_EE_FF.a2dp-sink", "bus.music"]
        got = hubd.hardware_output_names(sinks)
        self.assertEqual(got, ["alsa_output.platform.stereo-fallback",
                               "bluez_sink.AA_BB_CC_DD_EE_FF.a2dp-sink"])
        options = hubd.build_options(got)
        self.assertIn("bluez_sink.AA_BB_CC_DD_EE_FF", options)


def make_bt(info_by_mac, cmd_outputs=None):
    """BTControl with a stubbed bluetoothctl: canned info blocks per MAC and
    canned stdout per command string."""
    bt = hubd.BTControl()
    cmd_outputs = cmd_outputs or {}

    def fake_ctl(*args, timeout=None):
        key = " ".join(args)
        if key in cmd_outputs:
            return cmd_outputs[key]
        if args[0] == "info":
            return info_by_mac.get(args[1], "")
        return ""
    bt._ctl = fake_ctl
    return bt


class TestBTControl(unittest.TestCase):
    class FakeProc:
        def __init__(self):
            self.written = []
            self.waited = 0
            self.killed = False
            self.stdin = self

        def write(self, data):
            self.written.append(data)

        def flush(self):
            pass

        def wait(self, timeout=None):
            self.waited += 1
            return 0

        def kill(self):
            self.killed = True

    def _patch_popen(self):
        procs = []
        real_popen = hubd.subprocess.Popen

        def fake_popen(*args, **kwargs):
            proc = self.FakeProc()
            procs.append(proc)
            return proc
        return mock.patch.object(hubd.subprocess, "Popen",
                                 side_effect=fake_popen), procs

    def test_start_scan_holds_client_open(self):
        """The discovery client must outlive the call: bluetoothd ends the
        session when the bluetoothctl process exits (~10 ms with the old
        fire-and-forget spawn; regression)."""
        patcher, procs = self._patch_popen()
        bt = hubd.BTControl()
        bt._ctl = lambda *a, **k: ""
        with patcher:
            bt.start_scan()
        self.assertIs(bt._scan_proc, procs[0])
        self.assertEqual(procs[0].written, ["scan on\n"])

    def test_start_scan_restarts_close_previous_client(self):
        patcher, procs = self._patch_popen()
        bt = hubd.BTControl()
        bt._ctl = lambda *a, **k: ""
        with patcher:
            bt.start_scan()
            bt.start_scan()
        self.assertEqual(len(procs), 2)
        self.assertIn("scan off\nquit\n", procs[0].written)
        self.assertIs(bt._scan_proc, procs[1])

    def test_stop_scan_closes_held_client(self):
        patcher, procs = self._patch_popen()
        bt = hubd.BTControl()
        bt._ctl = lambda *a, **k: ""
        with patcher:
            bt.start_scan()
            bt.stop_scan()
        self.assertIn("scan off\nquit\n", procs[0].written)
        self.assertIsNotNone(procs[0].waited)
        self.assertIsNone(bt._scan_proc)

    def test_stop_scan_falls_back_without_client(self):
        bt = hubd.BTControl()
        sent = []
        bt._ctl = lambda *a, **k: sent.append(" ".join(a)) or ""
        bt.stop_scan()
        self.assertIn("scan off", sent)
        self.assertIsNone(bt._scan_proc)

    def test_pair_idempotent_on_already_paired(self):
        bt = make_bt({MAC: INFO_SPEAKER},
                     {"pair " + MAC: "Failed to pair: org.bluez.Error.AlreadyExists"})
        self.assertTrue(bt.pair(MAC))

    def test_pair_failure_when_not_paired(self):
        bt = make_bt({MAC: INFO_SPEAKER.replace("Paired: yes", "Paired: no")},
                     {"pair " + MAC: ""})
        self.assertFalse(bt.pair(MAC))

    def test_connect_verified_against_state(self):
        bt = make_bt({MAC: INFO_SPEAKER}, {"connect " + MAC: ""})
        self.assertTrue(bt.connect(MAC))

    def test_connect_failure_when_not_connected(self):
        bt = make_bt({MAC: INFO_SPEAKER.replace("Connected: yes", "Connected: no")},
                     {"connect " + MAC: ""})
        self.assertFalse(bt.connect(MAC))

    def test_disconnect_verifies_state(self):
        bt = make_bt({MAC: INFO_SPEAKER.replace("Connected: yes", "Connected: no")},
                     {"disconnect " + MAC: ""})
        self.assertTrue(bt.disconnect(MAC))

    def test_audio_endpoints_filter(self):
        info_bose_prepair = (
            "Device C8:7B:23:9E:B8:D7 (public)\n"
            "\tAlias: C8-7B-23-9E-B8-D7\n"
            "\tPaired: no\n"
            "\tTrusted: no\n"
            "\tConnected: no\n")  # vendor UUID advert only — no UUID lines
        bt = make_bt({MAC: INFO_SPEAKER,
                      "11:22:33:44:55:66": INFO_PHONE,
                      "C8:7B:23:9E:B8:D7": INFO_BOSE_POSTPAIR,
                      "DD:DD:DD:DD:DD:DD": info_bose_prepair},
                     {"devices": "Device " + MAC + " Lounge Speaker\n"
                      "Device 11:22:33:44:55:66 James's Phone\n"
                      "Device C8:7B:23:9E:B8:D7 Bose QC45\n"
                      "Device DD:DD:DD:DD:DD:DD C8-7B-23-9E-B8-D7\n"})
        endpoints = bt.audio_endpoints()
        self.assertEqual(endpoints, [
            {"mac": MAC, "name": "Lounge Speaker"},
            {"mac": "C8:7B:23:9E:B8:D7", "name": "Bose QC45"},
            {"mac": "DD:DD:DD:DD:DD:DD", "name": "C8-7B-23-9E-B8-D7"},
        ])

    def test_available_false_when_missing(self):
        bt = hubd.BTControl()
        bt._ctl = lambda *a, **k: (_ for _ in ()).throw(OSError("no bluetoothctl"))
        self.assertFalse(bt.available())


class TestDiscovery(unittest.TestCase):
    def _bridge(self):
        return hubd.MQTTBridge(make_config())

    def test_bt_entities_published(self):
        bridge = self._bridge()
        entities = dict(bridge._bt_discovery(
            "homeassistant", "t_dev", "t_dev/status", {"name": "T"}))
        button = entities["homeassistant/button/t_dev_bt_scan/config"]
        self.assertEqual(button["command_topic"], "t_dev/bt/scan/set")
        self.assertEqual(button["payload_press"], "PRESS")
        self.assertEqual(button["entity_category"], "config")
        select = entities["homeassistant/select/t_dev_bt_devices/config"]
        self.assertEqual(select["state_topic"], "t_dev/bt_devices/state")
        self.assertEqual(select["command_topic"], "t_dev/bt_devices/set")
        self.assertEqual(select["entity_category"], "config")
        self.assertEqual(select["options"], [])

    def test_on_connect_subscribes_bt_topics(self):
        """_on_connect must subscribe to every command topic the dispatcher
        handles — the scan button and devices select are advertised to HA
        but inert without their subscriptions (regression)."""
        bridge = self._bridge()

        class Rec:
            subs = []
            def subscribe(self, topic):
                self.subs.append(topic)
            def publish(self, topic, payload, retain=False):
                pass
        bridge.client = Rec()
        with tempfile.TemporaryDirectory() as tmp:
            bridge._on_connect(bridge.client, None, None,
                               mock.Mock(value=0), None)
        self.assertIn("t_dev/bt/scan/set", Rec.subs)
        self.assertIn("t_dev/bt_devices/set", Rec.subs)

    def test_full_discovery_includes_bt_entities(self):
        bridge = self._bridge()

        class Rec:
            published = []
            def publish(self, topic, payload, retain=False):
                self.published.append((topic, payload))
        bridge.client = Rec()
        with tempfile.TemporaryDirectory() as tmp:
            bridge._publish_discovery(bridge.client)
        topics = [t for t, _ in Rec.published]
        self.assertIn("homeassistant/button/t_dev_bt_scan/config", topics)
        self.assertIn("homeassistant/select/t_dev_bt_devices/config", topics)

    def test_publish_bt_options_dedups_and_sorts(self):
        bridge = self._bridge()
        bridge.client = None
        bridge.publish_bt_options(["B (BB:BB:BB:BB:BB:BB)", "A (AA:AA:AA:AA:AA:AA)"])
        self.assertEqual(bridge._bt_options,
                         ["A (AA:AA:AA:AA:AA:AA)", "B (BB:BB:BB:BB:BB:BB)"])
        bridge.publish_bt_options(
            ["A (AA:AA:AA:AA:AA:AA)", "B (BB:BB:BB:BB:BB:BB)"])  # unchanged
        self.assertEqual(len(bridge._bt_options), 2)

    def test_publish_device_state_skips_none(self):
        class Rec:
            published = []
            def publish(self, topic, payload, retain=False):
                self.published.append((topic, payload))
        bridge = self._bridge()
        bridge.client = Rec()
        bridge.publish_bt_device_state(None)
        self.assertEqual(Rec.published, [])
        bridge.publish_bt_device_state("Lounge (AA:AA:AA:AA:AA:AA)")
        self.assertEqual(Rec.published,
                         [("t_dev/bt_devices/state", "Lounge (AA:AA:AA:AA:AA:AA)")])


class TestRouting(unittest.TestCase):
    def test_scan_button_and_devices_select(self):
        bridge = hubd.MQTTBridge(make_config())
        captured = []
        bridge.on_bt_scan(lambda: captured.append("scan"))
        bridge.on_bt_device_select(captured.append)
        bridge._loop = ImmediateLoop()

        bridge._on_message(None, None, mqtt_msg("t_dev/bt/scan/set", "PRESS"))
        self.assertEqual(captured, ["scan"])
        bridge._on_message(None, None, mqtt_msg(
            "t_dev/bt_devices/set", "Lounge Speaker (AA:BB:CC:DD:EE:FF)"))
        self.assertEqual(captured, ["scan", "Lounge Speaker (AA:BB:CC:DD:EE:FF)"])

    def test_scan_ignores_non_press(self):
        bridge = hubd.MQTTBridge(make_config())
        captured = []
        bridge.on_bt_scan(lambda: captured.append("scan"))
        bridge._loop = ImmediateLoop()
        bridge._on_message(None, None, mqtt_msg("t_dev/bt/scan/set", "ON"))
        self.assertEqual(captured, [])

    def test_source_volume_paths_untouched(self):
        bridge = hubd.MQTTBridge(make_config())
        captured = []
        bridge.on_volume_command("bt", lambda level: captured.append(level))
        bridge._loop = ImmediateLoop()
        bridge._on_message(None, None, mqtt_msg("t_dev/bt/volume/set", "0.5"))
        self.assertEqual(captured, [0.5])


class TestSelectFlow(unittest.TestCase):
    """_on_bt_device_select connect-retry and outcome logging with a
    stubbed BTControl and a synchronous _bt_spawn."""

    def _daemon(self, connect_results, paired=True):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        old_home = os.environ.get("HOME")
        os.environ["HOME"] = tmp.name
        self.addCleanup(lambda: os.environ.__setitem__("HOME", old_home)
                        if old_home is not None
                        else os.environ.pop("HOME", None))
        daemon = hubd.HubDaemon(make_config())
        calls = {"pair": 0, "connect": 0}

        def connect(mac):
            calls["connect"] += 1
            results = list(connect_results)
            return results[min(calls["connect"] - 1, len(results) - 1)]

        daemon.bt = type("B", (), {
            "paired": lambda self, mac: paired,
            "pair": lambda self, mac: (calls.__setitem__("pair", 1), True)[1],
            "trust": lambda self, mac: True,
            "connect": lambda self, mac: connect(mac),
            "audio_endpoints": lambda self: [],
        })()
        daemon._loop = ImmediateLoop()
        daemon._bt_spawn = lambda key, fn=None, done=None: (
            done(None, fn()) if (done and fn) else None)
        daemon.published = []
        daemon.options_published = []
        daemon.mqtt = type("M", (), {
            "publish_bt_device_state": lambda self, o:
                daemon.published.append(o),
            "publish_bt_options": lambda self, options:
                daemon.options_published.append(tuple(options)),
        })()
        daemon.calls = calls
        return daemon

    def option(self):
        return "Bose QC45 (C8:7B:23:9E:B8:D7)"

    def test_connect_retry_until_transport_up(self):
        d = self._daemon([False, True])
        with mock.patch.object(hubd.time, "sleep"), \
                self.assertLogs("hubd", level="INFO") as logs:
            d._on_bt_device_select(self.option())
        self.assertEqual(d.calls["connect"], 2)
        self.assertIn("BT: endpoint 'Bose QC45 (C8:7B:23:9E:B8:D7)' connected",
                      logs.output[-1])
        self.assertEqual(d.published, [self.option()])

    def test_connect_exhausted_reports_clearly(self):
        d = self._daemon([False])
        with mock.patch.object(hubd.time, "sleep"), \
                self.assertLogs("hubd", level="WARNING") as logs:
            d._on_bt_device_select(self.option())
        self.assertEqual(d.calls["connect"], hubd.BT_CONNECT_ATTEMPTS)
        joined = "\n".join(logs.output)
        self.assertIn("paired but the transport did not come up", joined)
        # The state still records the last endpoint acted on (§3.3).
        self.assertEqual(d.published, [self.option()])

    def test_already_paired_skips_pair(self):
        d = self._daemon([True])
        with mock.patch.object(hubd.time, "sleep"):
            d._on_bt_device_select(self.option())
        self.assertEqual(d.calls["pair"], 0)
        self.assertEqual(d.calls["connect"], 1)


class FakeSelection:
    def __init__(self, value=None):
        self.value = value

    def get(self, key):
        return self.value


class TestLifecycleTick(unittest.TestCase):
    """_reconcile_bt_tick decisions with a stubbed BTControl and a
    synchronous _bt_spawn (no event loop, no subprocesses)."""

    def _daemon(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        old_home = os.environ.get("HOME")
        os.environ["HOME"] = tmp.name
        self.addCleanup(lambda: os.environ.__setitem__("HOME", old_home)
                        if old_home is not None
                        else os.environ.pop("HOME", None))
        daemon = hubd.HubDaemon(make_config())
        # Benign BTControl stub: the synchronous _bt_spawn below calls fn()
        # inline, so any real subprocess call would fail in this container.
        # connect returns False (failure path) so _bt_attempts survive done()
        # and the backoff assertions below hold.
        daemon.bt = type("B", (), {
            "paired": lambda self, mac: False,
            "pair": lambda self, mac: False,
            "trust": lambda self, mac: True,
            "connect": lambda self, mac: False,
            "disconnect": lambda self, mac: True,
            "audio_endpoints": lambda self: [],
            "start_scan": lambda self: None,
            "stop_scan": lambda self: None,
        })()
        spawned = []
        daemon._bt_spawn = lambda key, fn=None, done=None: (
            spawned.append(key),
            done(None, fn()) if (done and fn) else None)
        daemon.spawned = spawned
        return daemon

    def test_selected_absent_speaker_connects_with_backoff(self):
        d = self._daemon()
        d.selection = FakeSelection(f"bluez_sink.{MAC.replace(':', '_')}")
        d._bt_sink_macs = set()

        d._reconcile_bt_tick()
        self.assertIn(f"connect:{MAC}", d.spawned)
        self.assertEqual(d._bt_attempts[MAC], 1)

        # Backoff: the immediate next tick must not re-attempt.
        d._reconcile_bt_tick()
        self.assertEqual(d.spawned.count(f"connect:{MAC}"), 1)

        # Once the sink exists, no attempt at all.
        d._bt_sink_macs = {MAC}
        d.spawned.clear()
        d._reconcile_bt_tick()
        self.assertEqual(d.spawned, [])

    def test_deselect_disconnects_driven_speaker(self):
        d = self._daemon()
        d.selection = FakeSelection(None)
        d._bt_driven_mac = MAC

        d._reconcile_bt_tick()
        self.assertIn(f"disconnect:{MAC}", d.spawned)
        self.assertIsNone(d._bt_driven_mac)

        d.spawned.clear()
        d._reconcile_bt_tick()
        self.assertEqual(d.spawned, [])

    def test_scan_window_lifecycle(self):
        import time as _time
        d = self._daemon()

        d._on_bt_scan()
        self.assertIn("scan", d.spawned)          # scan on
        self.assertGreater(d._bt_scan_until, 0.0)

        # Window expired -> scan off, then the window state clears.
        d.spawned.clear()
        d._bt_scan_until = _time.monotonic() - 1.0
        d._reconcile_bt_tick()
        self.assertIn("scan", d.spawned)
        self.assertIs(d._bt_scan_close_pending, False)
        self.assertEqual(d._bt_scan_until, 0.0)

    def test_mid_window_refresh_throttled(self):
        import time as _time
        d = self._daemon()
        d._on_bt_scan()
        d.spawned.clear()
        d._reconcile_bt_tick()                     # due refresh
        self.assertIn("endpoints", d.spawned)
        d.spawned.clear()
        d._reconcile_bt_tick()                     # throttled
        self.assertNotIn("endpoints", d.spawned)

    def test_pairing_select_flow_completes_only_when_up(self):
        d = self._daemon()
        ok_calls = []
        d.bt = type("B", (), {
            "paired": lambda self, mac: False,
            "pair": lambda self, mac: ok_calls.append("pair") or True,
            "trust": lambda self, mac: ok_calls.append("trust") or True,
            "connect": lambda self, mac: ok_calls.append("connect") or True,
            "audio_endpoints": lambda self: [],
            "start_scan": lambda self: None,
            "stop_scan": lambda self: None,
            "disconnect": lambda self, mac: True,
        })()

        d._on_bt_device_select(f"Lounge Speaker ({MAC})")
        self.assertEqual(ok_calls, ["pair", "trust", "connect"])
        # Spawn key dedupes per mac: a second press while in flight no-ops
        # in production; with the synchronous stub the state is simply the
        # last outcome — assert the state topic was published.
        states = []
        d.mqtt._publish = lambda topic, payload: states.append((topic, payload))
        d._on_bt_device_select(f"Lounge Speaker ({MAC})")
        self.assertIn(("t_dev/bt_devices/state", f"Lounge Speaker ({MAC})"),
                      states)


if __name__ == "__main__":
    unittest.main(verbosity=1)
