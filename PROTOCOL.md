# Eco-Worthy 48V LiFePO4 WiFi BMS — MQTT protocol

Reverse-engineered wire format for Eco-Worthy 48V LiFePO4 batteries fitted with
the WiFi BMS module. Under the rebrand these are JBD (Jiabaida) BMSes behind a
"BW03" WiFi module, which reports firmware strings like `JBD.BW03.01.011`.

The module publishes to the vendor's cloud MQTT broker at **`app.eco-worthy.com`**.
Add a DNS rewrite on your local resolver pointing that hostname at a local
Mosquitto instance, and the batteries publish to you instead — unauthenticated,
no cloud account, no changes to the batteries and no firmware modification.

The modules accept the redirect without complaint: they do not pin a
certificate, verify the broker, or require credentials. Plain MQTT on 1883.

Everything below was decoded from captured traffic and verified as described in
[Verification](#verification). Only one field remains unidentified.

---

## 1. Topics

```
/bms_wifi/<DEVICE_ID>/device/login          published on connect
/bms_wifi/<DEVICE_ID>/device/passthrough    telemetry
```

**The root has a leading slash.** Subscribing to `bms_wifi/#` silently matches
nothing. Use `/bms_wifi/#`.

`<DEVICE_ID>` is the module's MAC as hex. Note that the ID inside a login
*payload* is the topic's ID **plus one** — the usual BLE-vs-WiFi MAC offset on
ESP-class parts.

**Payloads are ASCII hex strings, not raw bytes.** A payload begins with the
characters `"7878"` (bytes `37 38 37 38`). This is easy to get wrong: an MQTT
client that hex-dumps binary produces identical-looking output either way, so
the two are indistinguishable unless you inspect the raw bytes. Decoders should
accept both.

---

## 2. Framing — GT06 / Concox

The module wraps everything in GT06, the Chinese GPS-tracker protocol widely
reused as a generic IoT envelope.

```
7878 | LL   | PP | ...body... | SSSS | CCCC | 0D0A     short form, 1-byte length
7979 | LLLL | PP | ...body... | SSSS | CCCC | 0D0A     long form,  2-byte length
```

| Field | Meaning |
|---|---|
| `LL` / `LLLL` | byte count after the length field, **excluding** the `0D0A` terminator |
| `PP` | protocol number — `0x01` login, `0x9C` passthrough |
| `SSSS` | packet serial, u16 BE. One counter shared by both packet types |
| `CCCC` | CRC-ITU / CRC-16-X.25 over `bytes[2:-4]` — reflected poly `0x8408`, init `0xFFFF`, xorout `0xFFFF` |

All multi-byte values are big-endian.

**Validate the CRC and drop packets that fail it.** A single flipped nibble
fails. Publishing a garbled decode into a monitoring system is worse than a gap
in the data.

---

## 3. Passthrough (`0x9C`) — telemetry

Body layout after the protocol byte:

```
03 II 51 0000 FFFF LLLL <data[LLLL]> TTTT
   ^^         ^^^^ ^^^^
   |          |    +-- data block length; 0x002E = 46 in all observed traffic
   |          +------- constant 0000 FFFF
   +------------------ pack index within the bank, 1-based
```

`TTTT` is a **2-byte trailer of unknown meaning** — the only field not
identified. It is not CRC-ITU, Modbus CRC, or CCITT-FFFF over the data block,
over length+data, or over the body. The outer CRC already covers integrity, so
it is safe to ignore.

### Data block field map

46 bytes, all big-endian. Offsets are within the data block.

| Off | Type | Field | Units / scaling |
|---:|---|---|---|
| 0 | u16 | Pack voltage | 10 mV |
| 2 | **i16** | Current | 10 mA, **signed**: + charging, − discharging |
| 4 | u16 | State of charge | % |
| 6 | u16 | State of health | % |
| 8 | u16 | Temperature 1 | 0.1 K → `(raw−2731)/10` °C |
| 10 | u16 | Max cell voltage | mV |
| 12 | u16 | Min cell voltage | mV |
| 14 | u16 | Temperature 2 | 0.1 K |
| 16 | u16 | Temperature 3 | 0.1 K |
| 18 | u16 | Temperature sensor count | — |
| 20 | u16 | Capacity remaining | **0.1 Ah** |
| 22 | u16 | Capacity full | **0.1 Ah** |
| 24 | u16 | Packs represented | 1, or N on the master |
| 26 | u16 | Pack bitmask | bit `index−1` set per pack present |
| 28 | u16 | Charge cycles | count (bank **mean** on the master) |
| 30 | u32 | Balancer bitmask | 0 = no cell balancing |
| 34 | u8, u8 | (pack, cell index) holding **max** cell voltage | cell number is 1-based |
| 36 | u8, u8 | (pack, cell index) holding **min** cell voltage | |
| 38 | u8, u8 | (pack, sensor index) holding **max** temperature | sensor number is 1-based |
| 40 | u8, u8 | (pack, sensor index) holding **min** temperature | |
| 42 | u32 | Protection / error bitmask | 0 = no faults |

Temperature 1 (offset 8) consistently runs ~1 °C warmer than the other two;
it is most likely the MOSFET sensor rather than a cell sensor.

### Traps

1. **Current is signed.** `0xFFEE` is −0.18 A, not 65518.
2. **Temperature is 0.1 Kelvin**, not Celsius and not 0.1 °C.
3. **Capacity is 0.1 Ah — not JBD's native 0.01 Ah.** Eco-Worthy rescaled it,
   presumably for headroom, since a large bank total would overflow a u16 at
   0.01 Ah. Assuming JBD's scaling makes every capacity read 10× low, and the
   `remaining ÷ full = SOC` check will *not* catch it — a ratio is
   scale-invariant.

### The `(pack, index)` pairs

Bytes 34–41 are four `(pack_id, index)` pairs naming **which pack, cell and
sensor** holds each extreme. On an individual battery all four pack IDs are its
own. On the master they differ, because each extreme comes from a different
battery in the bank.

This is the same idea as JBD's `min_voltage_cell` / `max_voltage_cell` and
`min_temperature_sensor` / `max_temperature_sensor` readouts.

These values are genuinely dynamic. When all cells sit within a few mV — normal
on the flat part of the LiFePO4 curve — the argmax flickers between cells from
one packet to the next. Do not mistake that for a decode error.

---

## 4. Bank masters

In a multi-battery bank, **one battery acts as master and reports bank
aggregates in place of its own values**:

| Field | On the master |
|---|---|
| Capacity remaining / full | **sum** across the bank |
| Current | **sum** across the bank |
| Charge cycles | **mean** across the bank |
| Packs represented (off 24) | pack count, e.g. 6 |
| Pack bitmask (off 26) | all member bits, e.g. `0x3F` for six |
| `(pack, index)` pairs | IDs of whichever packs hold the extremes |

Voltage and cell min/max remain pack-level or bank-level extremes; they are not
sums, since the packs are in parallel and sit at a common voltage.

**Consequences for any integration:**

- **Never sum the batteries** — the master already contains the total, so
  summing everything double-counts the whole bank.
- **The master reports no individual capacity or current of its own.** Those
  slots carry bank values, so one battery's individual telemetry is
  unavailable via this protocol.

Detect a master with `packs_represented > 1` rather than by hardcoding an index.

---

## 5. Login (`0x01`)

Body layout after the protocol byte:

```
0000 | <6-byte device id> | 0001 | 80 | 01 | <length-prefixed ASCII strings>
```

Each string is a single length byte followed by that many ASCII characters.
Three are present, in order:

| String | Example |
|---|---|
| Firmware / module id | `JBD.BW03.01.011` |
| Model | `ECO-LFP48100-3U-<suffix>` |
| WiFi SSID the module joined | *(site-specific)* |

The model string encodes the pack's nominal capacity — `…48100` is 48 V, 100 Ah
— which is what pins the 0.1 Ah capacity scale. Its suffix is the device ID as
it appears in the *payload* (topic ID + 1).

### Login acknowledgement

In real GT06, the server replies to a login with an ACK frame carrying the same
serial. An MQTT broker obviously does not.

The batteries publish telemetry regardless, so the ACK is not required. But
observed behaviour suggests it matters for *rate*: modules emit a continuous
stream of logins with an incrementing serial — far outnumbering telemetry
packets — which looks like connect-retry behaviour. Telemetry arrives only
about once per battery every 2–6 minutes.

Sending a proper ACK may quiet the retry loop and increase the telemetry rate.
This is **untested**. Be careful: these topics are an input to the BMS, and
publishing an unrecognised frame to a device that manages a large lithium
battery is not a good place to experiment blindly.

Set any `expire_after`-style staleness timeout well above the observed
interval — 10 minutes is a reasonable floor.

---

## 6. Verification

Field meanings were confirmed against an independent readout of the same
batteries (a [YamBMS](https://github.com/Sleeper85/esphome-yambms) setup reading
the same BMSes over BLE), sampled alongside live MQTT capture:

| Field | Result |
|---|---|
| Charge cycles | **exact match on all six batteries** (values spanning 58–73) |
| Temperature sensor indices | **exact on all 15 captured packets**, across four distinct index pairs |
| Min/max cell index | matches when freshly sampled; diverges only as the argmax drifts between captures |
| Capacity | 40.6 Ah decoded vs 40.98 Ah reported — confirms 0.1 Ah scaling (0.01 Ah would give 4.06 Ah) |
| Pack bitmask | powers of two per battery, all bits set on the master, popcount equals the pack count |

Structural cross-checks that hold within a single packet, useful as decoder
assertions:

1. **`min_cell_voltage × 16 = pack_voltage`** — confirms 16S and mV units.
2. **`remaining ÷ full = SOC`** — confirms which field is SOC. Scale-invariant,
   so it validates the ratio but *not* the capacity units.
3. **`popcount(pack_bitmask) = packs_represented`.**
4. **SOH stays pinned at 100 while SOC varies across packs** — a field that
   never moves across batteries at differing charge is health, not charge.

Note that 3.3 V/cell is **not** full. A fully charged 16S LiFePO4 pack sits
above 3.4 V/cell and 54 V; 3.30–3.32 V/cell is the flat mid-range plateau.

---

## 7. Open questions

- **The 2-byte trailer** after the data block. Algorithm unidentified.
- **Whether a login ACK changes the publish rate.** See above.
- **The balancer and protection bitmasks** read zero in all captured traffic,
  so the bit assignments are untested. JBD's own protocol defines 16 protection
  bit meanings and a per-cell balancing bitmap; those are the obvious starting
  point, but the layouts here already differ from JBD's, so do not assume they
  carry over. Capture during a genuine fault to confirm.
- **Bytes `0000 8001`** in the login body between the device ID and the string
  block. Constant across all observed modules.
- Whether `data length` is ever anything other than 46, e.g. on other Eco-Worthy
  models or firmware revisions.
