# Host software

Host software reaches the card through a single 32-bit bus interface. The same code runs against
the card, the RTL in simulation, or a Python model of the card, depending only on which bus it is
given.

```text
 sw/flow    TcpClient: ARP, handshake, retransmission; give_to_fpga / take_back (docs/flow.md)
 sw/pktio   FramePort (raw frames per port) ─── TapBridge (a port as a Linux interface)
 sw/hal     Nic: link, counters, match table, frame rings          (docs/nic.md)
            CsrBlock: registers by name, from the generated maps   (docs/registers.md)
            CsrBus ──┬── JtagBus    the board over JTAG, through a Vivado hardware session
                     ├── XdmaBus    the board over PCIe: BAR 0, and DMA for ring runs
                     ├── SimBus     the RTL, through cocotb's AXI-Lite (and AXI4 DMA) masters
                     └── MockNic    a Python model of the card
```

## The bus

`CsrBus` (`sw/hal/csr.py`) is word access at byte addresses: `read32`, `write32`, and runs of
consecutive words, `read_words` and `write_words`. A run is moved in ascending address order. That
order matters for the rings: a 64-bit data word or a 128-bit header lands when its top 32-bit lane
is written. A transport that can batch does a whole run in one exchange.

| Backend | Use | Notes |
|---|---|---|
| `JtagBus` (`sw/hal/jtag.py`) | The board, now | Runs a persistent Vivado Tcl session and drives the BSP's AXI helper. A run of words is one Tcl command. |
| `XdmaBus` (`sw/hal/xdma.py`) | The board over PCIe (`top_nic_pcie`) | The BSP's kernel-bypass driver: BAR 0 for words, XDMA bursts for ring runs. |
| `SimBus` (`sw/hal/sim.py`) | The RTL in cocotb | Runs blocking host code in a thread started with `cocotb.task.bridge`. Given an AXI4 master as well, it moves runs as DMA bursts, as `XdmaBus` does. |
| `MockNic` (`sw/hal/mock_nic.py`) | Host code without the card or a simulator | The NIC's address map in Python, line side included. |

An error response, or a transport that fails, raises `BusError`.

## The NIC driver

```python
from pathlib import Path

from sw.hal.jtag import JtagBus
from sw.hal.nic import Nic

with JtagBus.open(
    serial="<cable serial>", bitstream=Path("build/hw/nic_sync1_byp/top_nic.bit")
) as bus:
    nic = Nic(bus)  # checks the identity and the register map version
    print(nic.link().up(0), nic.counters(0))
    nic.send(1, [frame])  # queues what fits; returns how many
    for f in nic.receive(0):  # RxFrame: data, port, bad, ts_sof
        ...
```

`Nic` reads the ring indices the host owns (`tx_head`, `rx_tail`) from the card when it starts. A
restarted host therefore carries on where the last one stopped, neither repeating nor skipping
frames. Only one `Nic` may drive a card at a time.

`Nic.receive(port, limit)` samples the producer once, copies up to `limit` waiting frames in
arrival order and publishes the new tail once. On a DMA-capable window, short header reads
extend within header RAM to reach the DMA threshold. If the headers straddle slot zero, one
DMA read fetches the whole 1 KiB header RAM and the driver selects the two ends.

On port 0 a single DMA run covers adjacent 2 KiB slots through the last occupied word, with a
second run at wrap. The receiver slices each frame directly from the bytes returned by
`XdmaBus`. The recording journal passes through the bus's `bulk_reads` capability. On JTAG,
BAR-only windows and buses without this capability, the driver reads only the ready headers
in two runs at wrap and skips unused words between frames.

`tx_mark(port)` counts the frames this driver has handed over, and `tx_done(port, mark)` says
whether the card has taken that many from the transmit ring. `retx_head()` and `retx_frames(since)`
read the retransmit ring of a NIC with flows (docs/flow.md).

`set_match(port, index, entry)` writes a match table entry. It uses the classifier model in
`sw/hal/match.py`, which the testbenches also check the RTL against. The entry is disabled while
its fields change, so no frame meets a half-written entry.

## Without the card

`MockNic` answers the host exactly as the card does:
- the same reset values, indices, drops and counters;
- the same header bits;
- the same error responses.

`tb/nic/test_nic_core.py` keeps it honest by reading every register and error probe from both the
RTL and the mock and comparing the answers.

The line side is Python:
- `arrive(port, frame)` is a frame received on a cage. The match table routes it to the host ring
  and/or `hot[port]`.
- A frame the host sends lands in `wire[port]`. It loops back instead when the port is in near-end
  PMA loopback, or crosses to the other port when `cable` joins them.
- `hold_tx[port]` keeps frames in the transmit ring, so it can fill.

The mock does not model time. A frame is sent as soon as the host hands it over, and the
start-of-frame stamp is a counter that advances by each frame's time on the wire.

To benchmark the receive path, generate the [short feed](feed.md#replaying-pcap-files) and run

```bash
python -m tests.hw.bench_live_book --pcap build/feed/short.pcap
python -m tests.hw.bench_live_book --pcap build/feed/short.pcap --profile
```

The benchmark supplies DMA bytes from `MockNic` RAM and times the drain and book in the same
process, in batches of 32. It excludes pcap preparation and injection. The first pass uses one
data read per frame and the normal strategy updates. The second uses bulk reads and the live
checker, including its ten comparisons. Both must reproduce the reference book. Use the first
command for rates and the second for cumulative function times. PCIe transfer time, process
communication and the idle TCP session are outside this measurement.

On the short capture (5,638 frames), the median of three local runs with Python 3.12 was
2,479 frames/s before and 9,744 frames/s after. The drain alone took 0.373 s and 0.136 s
respectively. Profiling the original path showed the largest costs in ITCH field decoding,
best-level queries and rebuilding updates with the top-change flag. On the million-message
capture, a single full-book comparison took up to 146 ms. At 4,000 frames/s the ring holds
only 16 ms of arrivals, which is why the live driver runs the book in a separate process.

On the board, a DMA read through the BSP driver reaches about 170 MB/s at 16 KiB and more, and a
BAR read takes about 3 us. With the collector paused, `Nic.receive` drains 48,000 frames/s of
the 843-byte feed frames without a drop. The [board run](order_book.md#on-the-board) gives the
rest.

## On the simulator

The cocotb test of `nic_core` is driven by the host software itself:

```python
@cocotb.task.bridge
def host() -> None:
    nic = Nic(SimBus(master))  # master: cocotbext.axi AxiLiteMaster
    ...


await host()
```

The host code runs in a thread. Each bus access suspends that thread until the simulated AXI-Lite
transfer completes, and the simulation advances only while the host waits on the bus.

## A port as a network interface

`TapBridge` (`sw/pktio/tap.py`) moves frames between a Linux TAP device and a port's rings. Ping,
arping, tcpdump and the kernel's TCP stack then work on the card's ports. Create the interfaces
once, owned by your user, so neither the bridge nor Vivado needs root:

```bash
sudo ip tuntap add dev sbe0 mode tap user "$USER"
sudo ip tuntap add dev sbe1 mode tap user "$USER"
sudo ip link set sbe0 up && sudo ip link set sbe1 up
make nic-tap                         # load top_nic over JTAG and bridge both ports until Ctrl-C
python -m sw.pktio.tap --mock        # the same, against the mock card with its ports cabled
```

What the bridge does with each frame:
- From the card: a frame with a bad FCS is counted and not passed to the kernel.
- From the kernel: a frame larger than a 2 KB slot is counted and not sent.
- While the transmit ring is full, up to 256 frames from the kernel wait in order; any beyond that
  are counted and dropped.

Over JTAG, expect under 1 KB/s. The design's JTAG-to-AXI master is AXI-Lite, so every 32-bit word
is its own transaction, about 5 ms on the board: a 200-byte frame takes about 0.2 s to read. That
is enough for ping, ARP and TCP session setup, not for a market-data feed at full rate. A 64-slot
receive ring fills in seconds under the market maker's 20 Hz quotes, and frames are dropped at the
port until the host catches up. Line-rate traffic needs the PCIe host channel.

`tests/hw/port0_duplex.py` (`make hw-port0-duplex`) runs the whole port 0 path at that rate:
ARP and ping both ways, a SoupBinTCP login, the hand-off to a card flow and back, deliberate
poisons, and the host book against the exchange's. The exchange daemon runs on the partner NIC in
its namespace (see [exchange_sim.md](exchange_sim.md)). The log of the last board run is
[evidence/port0_duplex_jtag.log](evidence/port0_duplex_jtag.log).

## Over PCIe

`XdmaBus` drives `top_nic_pcie` through the BSP's kernel-bypass driver
([`bsp/sw/as02dma`](https://github.com/yeoshuyi/AS02MC04-BSP/tree/main/sw/as02dma)). The card is
bound to the kernel's generic `vfio-pci` driver, so there is no kernel module to build. The BSP's
README covers binding the card and the IOMMU. Its
[PCIe bring-up notes](https://github.com/yeoshuyi/AS02MC04-BSP/blob/v0.1.0/docs/pcie_bringup.md)
cover a card passed to a virtual machine: rescanning after each JTAG load, unplugging the card from
the guest first, no-IOMMU mode in a guest, and a closed root port memory window that makes every BAR
read return all ones.

The card enumerates as class 05/80/00 (other memory controller), so that no host driver claims it.
Proxmox's device picker hides that class by default. `pvesh get /nodes/<node>/hardware/pci
--pci-class-blacklist ""` lists it, and `qm set <vmid> -hostpci0 0000:01:00.0,pcie=1` (q35 machine)
passes it through without the picker.

Then:

```bash
make as02dma                          # the driver library, into build/as02dma
python -m sw.pktio.tap --pcie         # the TAP bridge over PCIe
```

```python
from sw.hal.nic import DMA_REGIONS, Nic
from sw.hal.xdma import XdmaBus

with XdmaBus.open(dma_regions=DMA_REGIONS) as bus:  # or XdmaBus.open("0000:01:00.0", ...)
    nic = Nic(bus)
```

Single words go over BAR 0. A run of words goes by DMA when all three hold:
- **It lies inside a ring window** (`DMA_REGIONS`). A DMA read fetches whole 32-byte beats, and the
  register block has unmapped holes, so registers stay on the BAR.
- **It lies below 512 KiB.** The BSP library reaches only that much card memory, the size of its
  example's. On the NIC's map that covers port 0's rings, where the feed and the order sessions
  arrive (docs/ports.md). Port 1's rings, the spare port, go over the BAR.
- **It is at least 16 words long.** A DMA transfer costs a few microseconds to set up, a BAR read
  about one.

`Nic.receive` reads all waiting headers as one or two runs, so a burst of frames costs one
transfer for the headers and one per frame for the data.

PCIe has no error response for a BAR read: a read the card refuses comes back as 0xFFFFFFFF. `Nic`
checks the card's identity when it starts. DMA errors raise `BusError`.

`sw/hal/test_xdma.py` runs the backend against the BSP's mock card. `tb/nic/test_nic_pcie_path.py`
runs the NIC driver against the RTL of the PCIe host path, with ring runs as DMA bursts.

The [hour-long console run](evidence/console_hw_host_rules.log) exercised the PCIe rings on
the board with the host executor. It did not measure peak throughput or verify DMA ordering
independently. `Nic.send` relies on XDMA writes reaching the card before the host publishes
the frame header and ring index over the BAR.

## The JTAG session

`JtagBus.open` takes care with the board:
- It starts Vivado (`scripts/vivado_env.sh` finds it), sources the BSP's board and AXI helpers, and
  opens the board.
- It uses only the JTAG cable named by `serial` or `$JTAG_SERIAL`. It never auto-detects, because
  auto-detection opens every cable on the hardware server.
- The BSP refuses a target that is not an XCKU3P.
- A bitstream is loaded over JTAG, which is volatile. The configuration flash is never written.

The session stays open, so each access costs one Tcl round trip rather than a Vivado start.
`sw/hal/test_jtag.py` checks the protocol with `tclsh` in Vivado's place: the BSP's real AXI helper
runs on fake hardware-manager commands.

## Capturing the tick-to-trade log with t2tlog

Run one reader per card. The controller's `drain()` and `t2tlog` share the same log tail.
On a card with the tick-to-trade block, use its PCI address or JTAG cable serial.

```sh
.venv/bin/python -m sw.apps.t2tlog drain run.bin --pci 0000:01:00.0 --duration 60
.venv/bin/python -m sw.apps.t2tlog drain sample.bin --jtag "$JTAG_SERIAL" --count 100
.venv/bin/python -m sw.apps.t2tlog show run.bin
.venv/bin/python -m sw.apps.t2tlog convert run.bin --csv run.csv --parquet run.parquet
```

`drain` polls the registers over BAR 0 or JTAG. The default `--mock` opens an empty model.
`--interval` sets the wait between polls in seconds (default 0.01). The first of `--duration`
(seconds), `--count` or Ctrl-C ends the capture. The reader finishes the current poll on Ctrl-C,
flushes each batch and leaves records beyond the count limit in the ring. It prints the number
written and the cumulative `LOG_DROP` counter at the start and end. When the ring fills, the
card drops new records and keeps trading.

A 16-byte header starts each file. It holds the eight bytes `T2TLOG\0\0` (two trailing zeros),
version 1 (u16), record size 64 (u16) and ring capacity in records (u32). Each record holds the
card's 16 u32 words in order. All integers are little-endian. Reusing a file appends to it if
the header and ring capacity match and the last record is complete.

`show` counts records by reason. `convert` writes either or both formats with one row per
record. Cycles are integers. Parquet stores `sequence`, `sof` and `quantity` as unsigned 64-bit
integers. The table maps the log record specification to the columns in each export.

| Log record specification | Card fields and export |
|---|---|
| Record type and reason bits | One `reason` name per outcome. No separate type or bit mask. |
| Local timestamp | No separate timestamp. |
| Ingress SOF | `sof`, the card cycle at ingress, at a host fire or at a disarm event. |
| Egress SOF | Absent. `fire` is a cycle offset from `sof` and can also appear on a stopped order. |
| MoldUDP64 sequence | `sequence` of the message. |
| ITCH type and Order Book ID | `msg_type` (character, empty without a message) and `order_book_id`. |
| ITCH seconds-low and nanoseconds | Absent. |
| Side and price | Side is absent. `price` is signed 32-bit. |
| Quantity and overflow flag | Full `quantity`, with no separate overflow flag. |
| Flow ID and TCP SEQ | `flow` and `tcp_seq`. For a link disarm, `flow` identifies the port. |
| Order Token counter | Absent. |
| Additional card fields | `entry` (CAM index), `confirmed` (send mode), `credit` (credits left), `order_end` (last order beat) and `verdict` (ingress FCS verdict). Both times count cycles from `sof`. |
