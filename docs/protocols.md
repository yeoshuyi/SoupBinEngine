# Protocol layouts

The exchange message layouts live in `proto/`, one YAML file per protocol. `make gen` produces
two files from each description.

| Output | What it is |
|---|---|
| `rtl/proto/<protocol>_pkg.sv` | A SystemVerilog package of offsets and sizes for the RTL |
| `sw/proto/fields/<protocol>.py` | The same layouts for host software (`PROTOCOL`) |

The RTL's field taps and parsers, the host codecs, the order book and the test models all read
these tables. The generated files are committed. `make gen-check` (also run in CI) fails if
any of them no longer matches its YAML.

| File | Protocol |
|---|---|
| `proto/moldudp64.yaml` | MoldUDP64 framing of the market-data feed, and re-requests |
| `proto/sgx_titan_itch.yaml` | SGX Titan market data (ITCH and the GLIMPSE end-of-snapshot message) |
| `proto/soupbintcp.yaml` | SoupBinTCP session layer of the order-entry connection |
| `proto/sgx_titan_ouch.yaml` | SGX Titan order entry (OUCH) |

## Status

Each file says whether its layouts have been checked against the exchange's specification:
- `status: unverified` (all four today): the layouts are the Genium INET baseline and the public
  MoldUDP64 and SoupBinTCP specifications. They are good enough to build and test against, but not
  to trade on.
- `status: verified`: every field has been checked against the document named in `source`, and the
  version is recorded in [specs/VERSIONS.md](specs/VERSIONS.md).

The RTL sees this as `VERIFIED` in each package, and host software as `PROTOCOL.status`.

## Describing a protocol

```yaml
protocol: sgx_titan_itch          # file name must be sgx_titan_itch.yaml
description: What the protocol carries.
status: unverified
source: The specification the layouts come from or are checked against.
messages:
  - name: add_order
    type: A                       # the type byte at offset 0
    description: A new visible order.
    fields:
      - {name: timestamp_ns, offset: 1, size: 4, kind: uint}
      - {name: order_id, offset: 5, size: 8, kind: uint}
      - {name: order_book_id, offset: 13, size: 4, kind: uint}
      - {name: side, offset: 17, size: 1, kind: alpha}
      - {name: order_book_position, offset: 18, size: 4, kind: uint}
      - {name: quantity, offset: 22, size: 8, kind: uint}
      - {name: price, offset: 30, size: 4, kind: int, none: 0x80000000}
      - {name: order_attributes, offset: 34, size: 2, kind: uint}
      - {name: lot_type, offset: 36, size: 1, kind: uint}
      - {name: ranking_time, offset: 37, size: 8, kind: uint}
```

- Offsets are bytes from the start of the message. A typed message has its type byte at 0, so its
  first field is at 1.
- The fields must cover the message in order with no gaps or overlaps. Unknown bytes get a
  `reserved_<n>` field, so every byte is accounted for and a typo in an offset is an error.
- Omit `type` for a header record. Set `variable: true` when a payload follows the fixed fields,
  as in SoupBinTCP's `sequenced_data`.
- Integers are big-endian.

| Kind | Encoding |
|---|---|
| `uint` | unsigned binary, 1 to 8 bytes |
| `int` | two's complement binary, 1 to 8 bytes |
| `alpha` | ASCII, left-justified, padded with spaces |
| `numeric` | ASCII decimal digits, right-justified, padded with spaces |

`none` gives the raw bit pattern that means "no value" (for example `0x80000000` for a price that
is not set). Python decodes it as `None`.

**Taps.** A protocol the hot path reads also lists its taps: the fields the RTL takes from each
typed message. A tap names the field it reads in each message, since the same value has different
names in different messages:

```yaml
taps:
  - {name: order_book_id, fields: [order_book_id]}
  - {name: quantity, fields: [quantity, executed_quantity]}
  - {name: price, fields: [price, trade_price]}
```

A message has at most one of a tap's fields, or none, and a tap's fields share one size of at most
8 bytes. There are at most 16 taps. With taps, at most 15 messages may have a type byte, since
`byte_tap` holds 16 offset sets and one is for any other type.

## What is generated

For every message the package has:
- `<MESSAGE>_TYPE` (if it has a type byte);
- `<MESSAGE>_LEN`, the fixed part including the type byte;
- `<MESSAGE>_<FIELD>_OFF` and `<MESSAGE>_<FIELD>_SIZE` for every field.

For example, `ADD_ORDER_ORDER_BOOK_ID_OFF = 13`. `make gen` rejects a description whose names would
give two constants the same name.

With taps, the package also holds `byte_tap`'s parameters:
- `TAP_N` (the taps) and `TAP_<TAP>` (each tap's index);
- `TAP_SETS`: one offset set per typed message, in YAML order, then one for any other type, which
  taps nothing;
- `TAP_TYPES[s]`, set s's type byte;
- `TAP_WIDTHS[i]`, tap i's size;
- `TAP_OFFS[s][i]`, tap i's offset in set s, or `16'hffff` where the message lacks it.

The Python module carries the same taps (`PROTOCOL.taps`), and `Tap.field(message)` gives a
message's field for a tap.

In Python, every message encodes and decodes through the field model:

```python
from sw.proto.fields.sgx_titan_itch import PROTOCOL as ITCH

add = ITCH.by_type("A")
values = add.decode(message_bytes)  # {"order_book_id": 1234, "price": None, ...}
raw = add.encode(values)
```

## Codecs

Host software builds on the tables:

| Module | What it does |
|---|---|
| `sw/proto/moldudp64.py` | `Packet` encodes and decodes a MoldUDP64 datagram (heartbeats, end of session); re-requests |
| `sw/proto/itch.py` | Decodes one ITCH message by its type byte, or encodes one |
| `sw/proto/soupbintcp.py` | Encodes and decodes SoupBinTCP packets; `PacketReader` splits a TCP stream into packets |
| `sw/proto/ouch.py` | Encodes and decodes OUCH messages |
| `sw/pktio/udp.py` | Builds and parses Ethernet/IPv4/UDP frames, checking both checksums |
| `sw/pktio/pcap.py` | Reads and writes pcap files (nanosecond timestamps) |

A decoded message keeps the layout's field names, and ignores bytes a later version of the
specification may have appended to a fixed message.

## Synthetic feed

The regular test suite uses synthetic data. The [nightly replays](feed.md#replaying-pcap-files)
can also use licensed captures kept on the runner. To generate a synthetic feed, run

```bash
python -m tools.synth_titan_feed --out feed.pcap --seed 1 --events 100000 \
    --gaps 3 --duplicates 2 --reorders 2 --heartbeats 5
```

- **Consistent market:** a handful of instruments with sparse Order Book IDs, a directory and
  trading state for each, then adds, executions (some at another price), deletes and trades.
  Executions and deletes always refer to live orders, and no book ever crosses.
- **Framing:** MoldUDP64 packets of random size (some filled to the 1472-byte maximum), so messages
  start on every byte lane of the 64-bit datapath. Each packet is sent as a UDP multicast frame.
- **Impairments on request:** sequence gaps, duplicate packets, out-of-order pairs and heartbeats.
  The feed always ends with an end-of-session packet.
- **Deterministic:** the same seed gives the same file.
