# Registers

Every control and status register is described once, in `csr/<block>.yaml`. `make gen` turns each
description into:

| Output | What it is |
|---|---|
| `rtl/csr/<block>_csr.sv` | AXI4-Lite register block, with one port per field |
| `sw/hal/regmaps/<block>.py` | The register map for host software (`BLOCK`) |
| `tb/csr/test_<block>_csr.py` | Its cocotb test: every register checked through AXI-Lite |

The generated files are committed, so Vivado, Verilator and reviewers see plain sources. `make
gen-check` (also run in CI) fails if any of them no longer matches its YAML, or if one is left over
after its YAML was removed.

## Describing a block

```yaml
block: eth_ll                 # file name must be eth_ll.yaml
description: What the block is for.
address_bits: 8               # the block decodes byte addresses 0 .. 2**8 - 1
registers:
  - name: ctrl
    offset: 0x10
    description: Generators and transceiver controls.
    fields:
      - {name: gen_enable, bits: [1, 0], access: rw, description: Generator enable per port.}
      - {name: gt_reset, bits: 31, access: rw}
  - name: rx_ok
    offset: 0x24
    count: 2                  # one copy per port, 0x10 apart
    stride: 0x10
    fields:
      - {name: value, bits: [31, 0], access: ro}
```

Bits are `[msb, lsb]` or a single bit number. Quote a flow-style description that contains a
comma.

| Access | Software | Hardware ports |
|---|---|---|
| `rw` | reads and writes (byte strobes honoured) | output with the value |
| `ro` | reads | input |
| `w1c` | reads; writing 1 clears a bit | output with the sticky value, `<port>_set` input |
| `wo` | writes (byte strobes honoured); reads 0 | output with the last written value, `<register>_wr` one-cycle strobe |
| `const` | reads | none; `param: true` makes it a module parameter (YAML value as default) |

A field's port is `<register>_<field>`, or just `<register>` for a register whose only field is
called `value`. Register copies (`count` > 1) give packed array ports, `[count-1:0][width-1:0]`.
Reads or writes of an address with no register answer SLVERR; writes to read-only registers are
ignored.

`<register>_wr` pulses on every write to the register, whichever bytes it strobes, in the same
cycle as the new field values appear. Logic that only needs a command bit should act on that bit
together with the strobe, so that a write which leaves the bit at 0 does nothing. A register
with no `wo` field gets the strobe too when it sets `strobe: true`. `hb_timeout` does this,
because a write restarts the watchdog even when it leaves the value as it was.

Names must give a module that compiles, so `make gen` rejects a block where two ports, parameters
or internal signals (`reg_*`, `wmask`, `wbits`, `wr_<register>` address hits) would share a name,
or where a port would be a SystemVerilog keyword. Field names `self`, `register`, `index` and
Python keywords are reserved by the Python API below.

## Using a block from Python

```python
from sw.hal.csr import CsrBlock
from sw.hal.regmaps.eth_ll import BLOCK

regs = CsrBlock(bus, BLOCK, base=0x0)  # bus: anything with read32() and write32()
regs.update("ctrl", gen_enable=0b11)  # read-modify-write of the read-write fields
ok = regs.read("rx_ok", index=1)
```

`update` keeps the other read-write fields and writes 0 to write-1-to-clear and write-only fields it
is not given, so it never clears a sticky bit by accident. A register with write-only fields pulses
its strobe on every write, so `update` refuses one unless at least one of those fields is given.
