"""Names of the hardware ports and parameters that a register block exposes for its fields.

The SystemVerilog generator and the generic register testbench both use these, so they agree.
"""

from __future__ import annotations

from sw.hal.csr import Access, Block, Field, Register

# AXI4-Lite slave signals, in port order; each port is s_axil_<signal>.
AXIL_SIGNALS = (
    "awaddr",
    "awvalid",
    "awready",
    "wdata",
    "wstrb",
    "wvalid",
    "wready",
    "bresp",
    "bvalid",
    "bready",
    "araddr",
    "arvalid",
    "arready",
    "rdata",
    "rresp",
    "rvalid",
    "rready",
)
AXIL_PORTS = frozenset(f"s_axil_{s}" for s in AXIL_SIGNALS)
FIXED_PORTS = frozenset({"clk", "rst"}) | AXIL_PORTS
# Signals and instances the generated module declares besides its ports and hit wires.
INTERNAL_NAMES = frozenset(
    {
        "reg_wr",
        "reg_rd",
        "reg_werr",
        "reg_rerr",
        "reg_waddr",
        "reg_raddr",
        "reg_wdata",
        "reg_rdata",
        "reg_wstrb",
        "axil_i",
        "wmask",
        "wbits",
        "unused_ok",
    }
)
# IEEE 1800-2017 reserved words; a port named after one does not compile.
_SV_KEYWORD_TEXT = """
    accept_on alias always always_comb always_ff always_latch and assert assign assume automatic
    before begin bind bins binsof bit break buf bufif0 bufif1 byte case casex casez cell chandle
    checker class clocking cmos config const constraint context continue cover covergroup
    coverpoint cross deassign default defparam design disable dist do edge else end endcase
    endchecker endclass endclocking endconfig endfunction endgenerate endgroup endinterface
    endmodule endpackage endprimitive endprogram endproperty endspecify endsequence endtable
    endtask enum event eventually expect export extends extern final first_match for force foreach
    forever fork forkjoin function generate genvar global highz0 highz1 if iff ifnone ignore_bins
    illegal_bins implements implies import incdir include initial inout input inside instance int
    integer interconnect interface intersect join join_any join_none large let liblist library
    local localparam logic longint macromodule matches medium modport module nand negedge nettype
    new nexttime nmos nor noshowcancelled not notif0 notif1 null or output package packed parameter
    pmos posedge primitive priority program property protected pull0 pull1 pulldown pullup
    pulsestyle_ondetect pulsestyle_onevent pure rand randc randcase randsequence rcmos real
    realtime ref reg reject_on release repeat restrict return rnmos rpmos rtran rtranif0 rtranif1
    s_always s_eventually s_nexttime s_until s_until_with scalared sequence shortint shortreal
    showcancelled signed small soft solve specify specparam static string strong strong0 strong1
    struct super supply0 supply1 sync_accept_on sync_reject_on table tagged task this throughout
    time timeprecision timeunit tran tranif0 tranif1 tri tri0 tri1 triand trior trireg type typedef
    union unique unique0 unsigned until until_with untyped use uwire var vectored virtual void wait
    wait_order wand weak weak0 weak1 while wildcard wire with within wor xnor xor
"""
SV_KEYWORDS = frozenset(_SV_KEYWORD_TEXT.split())


def value_port(reg: Register, field: Field) -> str:
    """The port carrying a field's value: `<register>` for a lone field called `value`."""
    if len(reg.fields) == 1 and field.name == "value":
        return reg.name
    return f"{reg.name}_{field.name}"


def set_port(reg: Register, field: Field) -> str:
    """Input that sets bits of a write-1-to-clear field."""
    return f"{value_port(reg, field)}_set"


def strobe_port(reg: Register) -> str:
    """One-cycle pulse when software writes a register that has write-strobe fields."""
    return f"{reg.name}_wr"


def param_name(reg: Register, field: Field) -> str:
    """Module parameter of a `param: true` constant field."""
    return value_port(reg, field).upper()


def has_strobe(reg: Register) -> bool:
    return reg.strobe or any(f.access is Access.WO for f in reg.fields)


def is_written(reg: Register) -> bool:
    """Whether software writes change anything in the register (it then has address-hit wires)."""
    return any(f.access in (Access.RW, Access.W1C, Access.WO) for f in reg.fields)


def hit_wire(reg: Register, index: int) -> str:
    """Wire that is high while a write to copy `index` of the register lands."""
    suffix = f"_{index}" if reg.count > 1 else ""
    return f"wr_{reg.name}{suffix}"


def module_names(block: Block) -> list[str]:
    """Every identifier the generated module declares, repeats included."""
    names = [*sorted(FIXED_PORTS), *sorted(INTERNAL_NAMES), *port_names(block)]
    for reg in block.registers:
        if is_written(reg):
            names += [hit_wire(reg, i) for i in range(reg.count)]
        names += [param_name(reg, f) for f in reg.fields if f.param]
    return names


def port_names(block: Block) -> list[str]:
    """Every field port of the block, in declaration order."""
    names: list[str] = []
    for reg in block.registers:
        for field in reg.fields:
            if field.access is Access.CONST:
                continue
            names.append(value_port(reg, field))
            if field.access is Access.W1C:
                names.append(set_port(reg, field))
        if has_strobe(reg):
            names.append(strobe_port(reg))
    return names
