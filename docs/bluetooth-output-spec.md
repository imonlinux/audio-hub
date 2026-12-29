# Bluetooth Output Spec

BT speaker as a first-class, HA-managed output target for the hub.

> Status: draft for operator review. Design agreed 2026-12-29; implementation
> has not started. This spec amends the device-selection spec's decision 3
> ("BT speakers excluded from the output list") for outputs — that exclusion
> was explicitly "revisit if a use case appears", and one has.

## 1. Goal

A paired Bluetooth speaker becomes a selectable hub output, alongside wired
sinks, in the existing Output Device select. Pairing (discovery, pair,
trust, connect) is managed entirely from HA entities published by hubd. The
hub remains a single-zone, single-output-at-a-time mixer: selecting the BT
speaker retargets the mixed output to it; selecting any other output
retargets away.

## 2. Decisions locked by the operator (2026-12-29)

1. **Single output for this spec** — the BT speaker is an alternative
   output, not an additional zone.
2. **Full pairing from HA** — a scan button plus a selector listing found
   endpoints, filtered to exclude phone/computer-role devices.
3. **Output Device select integration** — BT sinks appear in the output
   select whenever a sink is registered.
4. **Master volume over BT** — master volume maps to the speaker's absolute
   volume via the bluez sink; confirmed by test before ship.
5. **Latency caveat accepted** — A2DP adds ~150-300 ms; TV-through-BT
   lip-sync lag is documented, not engineered around.
6. **USB BT dongle deferred** — simultaneous A2DP sink (phone in) + source
   (speaker out) strain on the built-in adapter is a known risk; the dongle
   contingency waits until the problem is actually observed.

## 3. Design

### 3.1 BlueZ control plane

hubd drives BlueZ through `bluetoothctl` subprocess calls — no new Python
dependency (same discipline as the device-selection spec's Pulse list
calls). Commands used: `scan on` / `scan off`, `devices`, `info <mac>`,
`pair <mac>`, `trust <mac>`, `connect <mac>`, `disconnect <mac>`. Each call
is timeout-bounded; hubd never blocks its MQTT or Pulse loops on BlueZ.

The existing `bt-agent` (NoInputNoOutput, auto-accept) registers as the
default agent and covers outgoing just-works pairing authorization — the
same agent already serving inbound phone pairing. `bluetooth-setup.service`
is unchanged.

### 3.2 Endpoint filter

A discovered or known device is offered for pairing unless its UUID set
includes a phone/computer role marker: A2DP Source `0000110a` (audio
pushed *at* the hub — phones, PCs, TX dongles), OBEX Object Push
`00001105`, OBEX File Transfer `00001106`, Headset AG `00001112`, or
Handsfree AG `0000111f`. Headphones and speakers carry none of these.

Revision note: the original rule required the A2DP Sink UUID `0000110b`
pre-pairing, which failed both ways in practice. Modern headsets
LE-advertise vendor UUIDs alone (the Bose QC45 advertises only 0xFEBE)
and expose their real roles from SDP only after pairing, so the speaker
this feature exists for was never listable; and post-pairing, AVRCP
Target `0000110c` appears on every audio device including headphones, so
it is not a source signal either. The marker set above was verified
against the hub's own paired phone, PCs, and the QC45. Names come from
BlueZ when available (a freshly discovered device may show its MAC until
the scan response is merged); the MAC is the stable option value.

### 3.3 Entity surface (both entity_category: config)

- **Button: Bluetooth Scan** — MQTT `{id}/bt/scan/set` (PRESS). Starts a
  bounded discovery window (15 s), then issues `scan off`. Pressing during
  an active window restarts the window.
- **Select: Bluetooth Devices** — MQTT `{id}/bt_devices/set`. Options are
  discovered/known devices passing the §3.2 filter; options republish live
  as discovery finds devices (same dynamic-options machinery as the
  selection and IR-editor selects). Selecting an endpoint runs
  pair → trust → connect; pairing an already-paired endpoint is idempotent
  (pair's AlreadyExists is treated as success). The select state records
  the last endpoint acted on.

Pairing succeeds only when the transport comes up: the visible completion
signal is the speaker's `bluez_sink.*` appearing in the Output Device
select. Pairing ≠ routing: a newly paired speaker is not auto-selected as
the output.

### 3.4 Routing integration

`hardware_output_names()` stops excluding `bluez_sink.*` (auto_null stays
excluded). Everything downstream is reused unchanged:

- **Stable prefix** — `bluez_sink.<MAC>.a2dp-sink` reduces to the stable
  key `bluez_sink.<MAC>`, which survives codec/profile transitions
  (`a2dp-sink` vs `a2dp-sbc` etc.), exactly like the UR23 profile flip.
- **Selection semantics** — master volume tracks the selected output
  (pulse volume on a bluez sink maps to BT absolute volume), persistence in
  `selection.json` survives reboots, resolution resolves prefix-to-live-node
  when the speaker is connected, and duct retargeting rides the existing
  `sink_input_move` path with no dropout or PipeWire restart.
- **Absent-output semantics** — identical to an unplugged wired DAC: while
  the selected BT output is absent (speaker powered off), routing stays on
  the fallback device and master control stays alive there; routing state
  is held separately from availability.

### 3.5 Connection lifecycle

Selection drives connection — one lever, no separate per-device switch:

- Selecting the BT speaker as the Output Device connects it if not already
  connected (pairing was done at §3.3; connect alone is enough).
- Switching the Output Device away from the BT speaker disconnects it,
  freeing the radio and the speaker's battery.
- While the BT output is selected but the speaker is off, hubd retries
  connect with capped backoff; when the speaker powers on and the sink
  appears, the ducts retarget automatically (existing absent→present
  handling). No BlueZ-side auto-reconnect is relied on.

### 3.6 Persistence boundary

Pairings persist in BlueZ's own store (`/var/lib/bluetooth`) — hubd adds no
pairing persistence. Removing a pairing is out of scope for this pass
(tracked, not scheduled).

## 4. Failure semantics

- `connect` fails (speaker off, out of range): logged, state unchanged;
  the absent-output semantics of §3.4 apply until the speaker returns.
- `pair` fails: logged; the found-devices select state remains on the
  endpoint so the operator can retry.
- hubd down: BlueZ keeps the connected transport and PipeWire keeps
  routing — the degradation guarantee (no remote control, never no audio)
  is unchanged. Only pairing and connect/disconnect management are lost.

## 5. Test plan

Container-side (unit): bluez sinks pass `hardware_output_names()`; prefix
stability across `a2dp-sink`/`a2dp-sbc`; found-endpoint filter excludes
phone/computer role markers; idempotent-pair result parsing.

On-device (operator): scan lists the speaker; select → pair + connect;
Output Device gains the speaker; selecting it moves audio; master volume
drives the speaker's own volume (decision 4 check); IR volume follows;
speaker power-off → wired fallback continues; power-on → auto
reconnect + retarget; switching output away → speaker disconnects;
phone A2DP input into the hub still works while the speaker is the output
(radio-budget observation for decision 6).

## 6. Caveats and deferred

- **Latency** — A2DP ~150-300 ms; documented in the howto, not mitigated.
- **Codec** — SBC baseline; aptX/AAC depend on speaker + BlueZ negotiation,
  best-effort, not spec'd.
- **Radio budget** — simultaneous A2DP sink + source on the built-in
  adapter may degrade; USB dongle is the standing contingency (decision 6).
- **Unpair / device removal from HA** — deferred.
