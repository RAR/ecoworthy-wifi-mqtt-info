# ecoworthy-wifi-mqtt-info

Protocol notes and a reference decoder for **Eco-Worthy 48V LiFePO4 batteries
with the WiFi BMS module** — the ones that normally phone home to the vendor's
cloud MQTT broker.

Point that hostname at a broker you control and the batteries publish to you
instead. No cloud account, no credentials, no modification to the batteries.
This repo documents what they say.

## Redirecting the batteries to your own broker

The modules publish to **`app.eco-worthy.com`** over plain MQTT on port 1883.
They do not pin a certificate, verify the broker, or authenticate — so:

1. Run a local Mosquitto instance with anonymous access allowed.
2. Add a DNS rewrite on your local resolver (Pi-hole, AdGuard Home, Unbound,
   your router — anything that serves DNS to that VLAN) mapping
   `app.eco-worthy.com` to that broker's address.
3. Power-cycle the batteries so they re-resolve, then subscribe to
   `/bms_wifi/#`.

That is the whole setup. The batteries reconnect to the local broker and carry
on publishing as though nothing changed.

Under the rebrand these are JBD (Jiabaida) BMSes behind a "BW03" WiFi module.
The wire format is **not** raw JBD — it is a repackaging with a different field
order and different capacity scaling, wrapped in GT06/Concox framing.

## Contents

| File | What it is |
|---|---|
| [`PROTOCOL.md`](PROTOCOL.md) | The protocol: framing, full field map, traps, how each field was verified |
| `ecoworthy_bms.py` | Reference decoder. No dependencies, Python 3.7+ |

## Quick start

```bash
python3 ecoworthy_bms.py     # self-test against known-good packets
```

```python
from ecoworthy_bms import decode, FrameError

try:
    t = decode(mqtt_payload)          # bytes or ASCII-hex string
except FrameError:
    return                            # bad CRC / truncated -- drop it

print(t.voltage, t.current, t.soc, t.cell_delta, t.cycles)
```

Subscribe to `/bms_wifi/+/device/passthrough` for telemetry.

## Three things that will bite you

**The topic root has a leading slash.** `bms_wifi/#` matches nothing at all.
Use `/bms_wifi/#`.

**Payloads are ASCII hex strings, not raw bytes.** A payload starts with the
*characters* `"7878"`. An MQTT client that hex-dumps binary shows identical
output either way, so you cannot tell from a UI — `coerce_payload()` accepts
both.

**In a multi-battery bank, one battery is the master and reports bank totals
in place of its own values.** Summing every battery double-counts the entire
bank. Detect it with `packs_represented > 1` (exposed as `Telemetry.is_master`)
rather than assuming an index.

## Status

Everything is decoded except one 2-byte trailer, whose algorithm is
unidentified and which the outer CRC makes redundant anyway.

Field meanings were verified against an independent BLE readout of the same
batteries — charge cycles matched exactly on all six, and temperature-sensor
indices matched on every captured packet. See
[Verification](PROTOCOL.md#6-verification) for the full method, and
[Open questions](PROTOCOL.md#7-open-questions) for what is still unknown.

Observed on 48 V / 100 Ah packs (`ECO-LFP48100-3U`) reporting firmware
`JBD.BW03.01.011`, in a six-battery bank. Other models and firmware revisions
may differ — in particular, nothing here confirms that the 46-byte data block
is a fixed size.

## Contributing

Useful additions, roughly in order of value:

- **Captures during a fault or active balancing.** The balancer and protection
  bitmasks read zero in all traffic collected so far, so their bit assignments
  are untested.
- **Confirmation on other models**, especially different capacities or a
  different cell count.
- **Whether sending a GT06 login ACK raises the telemetry rate.** The modules
  emit a constant stream of logins with incrementing serials, which looks like
  connect-retry behaviour; telemetry only arrives every 2–6 minutes per
  battery. `build_frame()` will construct a valid ACK. Untested — see the
  warning in PROTOCOL.md before trying it.
- **The trailer algorithm**, if anyone recognises it.

When contributing captures, scrub them: login payloads embed the module's MAC
address and the WiFi SSID it joined. Passthrough payloads carry no identity —
the device ID appears only in the topic.

## Safety

This is read-only reverse engineering of telemetry your own batteries are
already broadcasting. Decoding it is harmless.

Publishing *to* these topics is not the same thing. They are an input to a BMS
managing a large lithium battery, and an unrecognised frame is not something to
try casually. Nothing in this repo writes to a battery.

## License

MIT
