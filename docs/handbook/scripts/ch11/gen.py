import struct
from collections import Counter

from cap import parse, recs
from common import (
    F,
    frame_end,
    l4pay,
    msg_rows,
    num,
    pad_row,
    rel,
    soup_rows,
    tcp_all,
    val_alpha,
    w,
)
from lib import R, cks, eth_rows, ip_rows, macv, table, tcp_rows

from sw.proto.fields.sgx_titan_ouch import PROTOCOL as OP
from sw.proto.fields.soupbintcp import PROTOCOL as SP

# ---------------- runs table
starts = [109, 568, 603, 865, 898, 992, 1124]
bounds = [*starts, len(recs)]
L = [
    r"\begin{tabular}{@{}rrrrrrrl@{}}",
    r"\toprule Run & Start (s) & First frame & ARP & ICMP & TCP & Feed & Order session \\ \midrule",
]
for k, (a, b) in enumerate(zip(starts, bounds[1:], strict=True), 1):
    c = Counter()
    port = None
    syn = 0
    fin = 0
    for i in range(a, b):
        d = parse(F(i))
        c[d["kind"]] += 1
        if d["kind"] == "TCP":
            port = d["sp"] if d["sp"] != 4000 else d["dp"]
            syn += d["fl"] == 2
            fin += bool(d["fl"] & 1)
    sess = "none" if not port else f"port {port:d}, {syn:d} SYN, {fin:d} FIN"
    L.append(
        "{:d} & {:.1f} & {:d} & {:d} & {:d} & {:d} & {:d} & {} \\\\".format(
            k, rel(a), a, c["ARP"], c["ICMP"], c["TCP"], c["UDP"], sess
        )
    )
L.append(r"\bottomrule\end{tabular}")
w("runs", "\n".join(L))


# ---------------- ARP
def arp_rows(i):
    f = F(i)
    rows = eth_rows(f)
    op = int.from_bytes(f[20:22], "big")
    rows += [
        (14, 2, "Hardware type", "1 (Ethernet)"),
        (16, 2, "Protocol type", "0x0800 (IPv4)"),
        (18, 1, "Hardware length", "6"),
        (19, 1, "Protocol length", "4"),
        (20, 2, "Operation", "{:d} ({})".format(op, "request" if op == 1 else "reply")),
        (22, 6, "Sender MAC", macv(f[22:28])),
        (28, 4, "Sender IP", ".".join(map(str, f[28:32]))),
        (32, 6, "Target MAC", macv(f[32:38])),
        (38, 4, "Target IP", ".".join(map(str, f[38:42]))),
    ]
    if len(f) > 42:
        rows.append((42, len(f) - 42, "Ethernet padding", "zero fill to 60 bytes"))
    return rows


w(
    "arp1",
    table(
        F(1124),
        arp_rows(1124),
        f"ARP request from the card (frame 1124, t = {rel(1124):.6f} s).",
        "tab:cap-arp-req",
    ),
)
w(
    "arp2",
    table(
        F(1125),
        arp_rows(1125),
        f"The exchange's ARP reply (frame 1125, {(recs[1125].time_ns - recs[1124].time_ns) / 1e3:.1f} $\\mu$s later).",
        "tab:cap-arp-rep",
    ),
)
w(
    "arp3",
    table(
        F(1132), arp_rows(1132), "ARP request from the exchange (frame 1132).", "tab:cap-arp-xreq"
    ),
)
w(
    "arp4",
    table(
        F(1133),
        arp_rows(1133),
        f"The card's ARP reply (frame 1133, {(recs[1133].time_ns - recs[1132].time_ns) / 1e6:.0f} ms after the request).",
        "tab:cap-arp-crep",
    ),
)
num(
    "arp 1124->1125 us",
    (recs[1125].time_ns - recs[1124].time_ns) / 1e3,
    "1132->1133 ms",
    (recs[1133].time_ns - recs[1132].time_ns) / 1e6,
)


# ---------------- ICMP
def icmp_rows(i):
    f = F(i)
    e = frame_end(i)
    ic = f[34:e]
    ok = cks(ic) == 0xFFFF
    typ = ic[0]
    rows = eth_rows(f) + ip_rows(f)
    rows += [
        (34, 1, "Type", "{:d} (echo {})".format(typ, "request" if typ == 8 else "reply")),
        (35, 1, "Code", "0"),
        (
            36,
            2,
            "Checksum",
            "0x{:04x} ({})".format(int.from_bytes(ic[2:4], "big"), "verifies" if ok else "bad"),
        ),
        (
            38,
            2,
            "Identifier",
            "0x{:04x} ({:d})".format(
                int.from_bytes(ic[4:6], "big"), int.from_bytes(ic[4:6], "big")
            ),
        ),
        (40, 2, "Sequence", "{:d}".format(int.from_bytes(ic[6:8], "big"))),
    ]
    data = f[42:e]
    if i in (1126, 1127):
        rows.append((42, len(data), "Data", f'"{data.decode()}" ({len(data):d} bytes)'))
    else:
        rows += [
            (42, 8, "Data: timestamp", "sender's clock, 8 bytes"),
            (50, 8, "Data: timestamp 2", "microseconds, 8 bytes"),
            (
                58,
                len(data) - 16,
                "Data: pattern",
                f"0x10, 0x11, ... 0x37 ({len(data) - 16:d} bytes)",
            ),
        ]
    return rows + pad_row(i)


for i, nm, cap in (
    (1126, "icmp1", "ICMP echo request from the card (frame 1126)."),
    (1127, "icmp2", "The exchange's echo reply (frame 1127)."),
    (1134, "icmp3", "Echo request from the exchange's \\texttt{ping} (frame 1134)."),
    (1135, "icmp4", "The card host's reply (frame 1135)."),
):
    w(nm, table(F(i), icmp_rows(i), cap, "tab:cap-" + nm))
num(
    "icmp 1126->1127 us",
    (recs[1127].time_ns - recs[1126].time_ns) / 1e3,
    "1134->1135 ms",
    (recs[1135].time_ns - recs[1134].time_ns) / 1e6,
)
# ---------------- TCP handshake
w(
    "syn",
    table(
        F(1140), tcp_all(1140, []), f"The SYN (frame 1140, t = {rel(1140):.6f} s).", "tab:cap-syn"
    ),
)
w(
    "synack",
    table(
        F(1141),
        tcp_all(1141, []),
        f"The SYN-ACK (frame 1141, {(recs[1141].time_ns - recs[1140].time_ns) / 1e3:.1f} $\\mu$s later).",
        "tab:cap-synack",
    ),
)
w(
    "ack3",
    table(
        F(1142),
        tcp_all(1142, []),
        f"The third ACK (frame 1142, {(recs[1142].time_ns - recs[1141].time_ns) / 1e6:.0f} ms after the SYN-ACK).",
        "tab:cap-ack3",
    ),
)
num(
    "syn->synack us",
    (recs[1141].time_ns - recs[1140].time_ns) / 1e3,
    "synack->ack ms",
    (recs[1142].time_ns - recs[1141].time_ns) / 1e6,
)


# ---------------- login
def soup_msg_rows(i, start=None):
    f = F(i)
    p = l4pay(i)
    body = f[p + 2 : p + 2 + int.from_bytes(f[p : p + 2], "big")]
    return soup_rows(p, f[p:]), body


f = F(1143)
p = l4pay(1143)
rows = list(soup_rows(p, f[p:]))
body = f[p + 2 : p + 2 + int.from_bytes(f[p : p + 2], "big")]
lr = SP.message("login_request")
for fl in lr.fields:
    raw = body[fl.offset : fl.end]
    v = (
        val_alpha(raw)
        if fl.kind.value == "alpha"
        else f"{fl.decode(body):d} (right-justified, space padded)"
    )
    rows.append((p + 2 + fl.offset - 1, fl.size, fl.name, v))
# the type byte sits at body[0]; fields offsets count from type at 0 so p+2+offset is correct
rows = soup_rows(p, f[p:]) + [
    (
        p + 2 + fl.offset,
        fl.size,
        fl.name,
        (
            val_alpha(body[fl.offset : fl.end])
            if fl.kind.value == "alpha"
            else f"{fl.decode(body):d} (right-justified, space padded)"
        ),
    )
    for fl in lr.fields
]
w("login", table(f, tcp_all(1143, rows), "SoupBinTCP login request (frame 1143).", "tab:cap-login"))
# login accepted: first 33 bytes of frame 1145
f = F(1145)
p = l4pay(1145)
body = f[p + 2 : p + 2 + int.from_bytes(f[p : p + 2], "big")]
la = SP.message("login_accepted")
rows = soup_rows(p, f[p:]) + [
    (
        p + 2 + fl.offset,
        fl.size,
        fl.name,
        (
            val_alpha(body[fl.offset : fl.end])
            if fl.kind.value == "alpha"
            else f"{fl.decode(body):d} (right-justified, space padded)"
        ),
    )
    for fl in la.fields
]
end = p + 2 + len(body)
rows.append(
    (
        end,
        len(f) - end,
        "Replayed sequenced data",
        R(f"{len(f) - end:d} bytes: replayed sequenced packets, see \\cref{{sec:cap-replay}}"),
    )
)
w(
    "accepted",
    table(
        f,
        tcp_all(1145, [])[:0] + eth_rows(f) + ip_rows(f) + tcp_rows(f)[0] + rows,
        "Login accepted (frame 1145): headers and the first SoupBinTCP packet.",
        "tab:cap-accepted",
    ),
)
num(
    "login 1143->1145 ms",
    (recs[1145].time_ns - recs[1143].time_ns) / 1e3,
    "us; 1144 ack us",
    (recs[1144].time_ns - recs[1143].time_ns) / 1e3,
)


# ---------------- order frames
def order_rows(i):
    f = F(i)
    p = l4pay(i)
    n = int.from_bytes(f[p : p + 2], "big")
    body = f[p + 2 : p + 2 + n]
    rows = soup_rows(p, f[p:])
    rows[-1] = (p + 2, 1, "Packet type", '"U" (unsequenced data)')
    rows.append((p + 3, 1, None, None))
    rows.pop()
    ou = body[1:]
    name = {"O": "enter_order", "X": "cancel_order"}[chr(ou[0])]
    rows += msg_rows(p + 3, ou, OP, name)
    return rows


def tokfield(i):
    f = F(i)
    p = l4pay(i)
    return f[p + 4 : p + 18].decode()


for i, nm, cap in (
    (1156, "ord-host", "Enter Order sent by the host before the hand-off (frame 1156)."),
    (1173, "ord-card", "Enter Order stamped by the card (frame 1173)."),
):
    rows = tcp_all(i, order_rows(i))
    # fix the OUCH token row
    w(nm, table(F(i), rows, cap, "tab:cap-" + nm))
# ---------------- stamp comparison
cmp_rows = []
base_seq = 2745376081
xbase = 2478317413
for i in (1156, 1169, 1173, 1176, 1196):
    f = F(i)
    d = parse(f)
    ipid = struct.unpack("!H", f[18:20])[0]
    ipc = struct.unpack("!H", f[24:26])[0]
    tc = struct.unpack("!H", f[50:52])[0]
    ip_ok = cks(f[14:34]) == 0xFFFF
    seg = f[34 : frame_end(i)]
    ps = f[26:34] + struct.pack("!BBH", 0, 6, len(seg))
    t_ok = cks(ps + seg) == 0xFFFF
    cmp_rows.append(
        (
            i,
            rel(i) - rel(1124),
            tokfield(i),
            d["seq"] - base_seq,
            d["ack"] - xbase,
            ipid,
            ipc,
            tc,
            ip_ok and t_ok,
        )
    )
L = [
    r"\begin{tabular}{@{}rrlrrrllc@{}}",
    r"\toprule Frame & Run time (s) & Order token & Seq (rel.) & Ack (rel.) & IP ID & IP cksum & TCP cksum & Verifies \\ \midrule",
]
for r in cmp_rows:
    L.append(
        r"{:d} & {:.3f} & \texttt{{{}}} & {:d} & {:d} & {:d} & \texttt{{0x{:04x}}} & \texttt{{0x{:04x}}} & {} \\".format(
            r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], "yes" if r[8] else "no"
        )
    )
L.append(r"\bottomrule\end{tabular}")
w("stampcmp", "\n".join(L))
# checksum arithmetic for 1173
i = 1173
f = F(i)
e = frame_end(i)
ipw = [int.from_bytes(f[14 + k : 16 + k], "big") for k in range(0, 20, 2)]
ipsum_no = sum(ipw[:5] + ipw[6:])
L = []
tot = ipsum_no


def fold(t):
    return (t & 0xFFFF) + (t >> 16)


s1 = fold(ipsum_no)
s1 = fold(s1)
num(
    "ip words",
    [hex(x) for x in ipw],
    "sum excl cksum",
    hex(ipsum_no),
    "folded",
    hex(s1),
    "cks",
    hex(~s1 & 0xFFFF),
)
# template for stamping: zero IP ID, seq and ack; the token is the host's own (sent with_token=False)
tmpl = bytearray(f)
tmpl[18:20] = b"\0\0"
tmpl[38:46] = b"\0" * 8
tmpl[24:26] = b"\0\0"
tmpl[50:52] = b"\0\0"
ip_t = ~cks(bytes(tmpl[14:34])) & 0xFFFF
seg_t = bytes(tmpl[34:e])
ps = bytes(tmpl[26:34]) + struct.pack("!BBH", 0, 6, len(seg_t))
tcp_t = ~cks(ps + seg_t) & 0xFFFF
ipid = struct.unpack("!H", f[18:20])[0]


def addw(c, words):
    t = (~c & 0xFFFF) + sum(words)
    while t >> 16:
        t = (t & 0xFFFF) + (t >> 16)
    return ~t & 0xFFFF


ip_s = addw(ip_t, [ipid])
seq = struct.unpack("!I", f[38:42])[0]
ack = struct.unpack("!I", f[42:46])[0]
tokw = [int.from_bytes(f[58 + k : 60 + k], "big") for k in range(0, 14, 2)]
twords = [seq >> 16, seq & 0xFFFF, ack >> 16, ack & 0xFFFF]
tcp_s = addw(tcp_t, twords)
num(
    "template ip cks",
    hex(ip_t),
    "stamped via add",
    hex(ip_s),
    "actual",
    hex(struct.unpack("!H", f[24:26])[0]),
)
num(
    "template tcp cks",
    hex(tcp_t),
    "sum added",
    hex(sum(twords)),
    "stamped via add",
    hex(tcp_s),
    "actual",
    hex(struct.unpack("!H", f[50:52])[0]),
)
num("tokw", [hex(x) for x in tokw], "seq", hex(seq), "ack", hex(ack), "ipid", hex(ipid))
# full-sum arithmetic for TCP
seg = f[34:e]
pseudo = f[26:34] + struct.pack("!BBH", 0, 6, len(seg))
ph = sum(int.from_bytes(pseudo[k : k + 2], "big") for k in range(0, 12, 2))
hdr = seg[:20]
hw = sum(int.from_bytes(hdr[k : k + 2], "big") for k in range(0, 20, 2) if k != 16)
pw = seg[20:]
pw += b"\0" * (len(pw) % 2)
pws = sum(int.from_bytes(pw[k : k + 2], "big") for k in range(0, len(pw), 2))
tot = ph + hw + pws
num(
    "pseudo",
    hex(ph),
    "hdr",
    hex(hw),
    "payload",
    hex(pws),
    "total",
    hex(tot),
    "fold",
    hex(fold(fold(tot))),
    "cks",
    hex(~fold(fold(tot)) & 0xFFFF),
    "seglen",
    len(seg),
)
# timings
num(
    "orders: 1156 at",
    rel(1156),
    "1158 reply",
    rel(1158),
    "gap us",
    (recs[1158].time_ns - recs[1156].time_ns) / 1e3,
)
num(
    "stamped order gaps ms",
    [(recs[b].time_ns - recs[a].time_ns) / 1e6 for a, b in ((1169, 1173), (1173, 1176))],
)
num(
    "exch reply to stamped us",
    [
        (recs[b].time_ns - recs[a].time_ns) / 1e3
        for a, b in ((1169, 1171), (1173, 1174), (1176, 1177))
    ],
)


# replies
def reply_rows(i, kind):
    f = F(i)
    p = l4pay(i)
    n = int.from_bytes(f[p : p + 2], "big")
    body = f[p + 2 : p + 2 + n]
    rows = soup_rows(p, f[p:])
    rows[-1] = (p + 2, 1, "Packet type", '"S" (sequenced data)')
    ou = body[1:]
    name = {"A": "order_accepted", "C": "order_canceled"}[chr(ou[0])]
    rows += msg_rows(p + 3, ou, OP, name)
    return rows


w(
    "acc",
    table(
        F(1171),
        tcp_all(1171, reply_rows(1171, "A")),
        "Order Accepted for the first card-stamped order (frame 1171).",
        "tab:cap-acc",
    ),
)
w(
    "canc",
    table(
        F(1201),
        tcp_all(1201, order_rows(1201)),
        "Cancel Order from the host, after the take-back (frame 1201).",
        "tab:cap-canc",
    ),
)
w(
    "cancd",
    table(
        F(1202),
        tcp_all(1202, reply_rows(1202, "C")),
        "The exchange's Order Canceled (frame 1202).",
        "tab:cap-cancd",
    ),
)
num("cancel->canceled us", (recs[1202].time_ns - recs[1201].time_ns) / 1e3)


def hb_rows(i):
    f = F(i)
    p = l4pay(i)
    typ = chr(f[p + 2])
    nm = {
        "H": '"H" (server heartbeat)',
        "R": '"R" (client heartbeat)',
        "O": '"O" (logout request)',
    }[typ]
    return [(p, 2, "Packet length", "1 (type byte only)"), (p + 2, 1, "Packet type", nm)]


for i, nm, cap in (
    (1147, "hbs", "Server heartbeat (frame 1147)."),
    (1153, "hbc", "Client heartbeat (frame 1153)."),
    (1224, "logout", "Logout request (frame 1224)."),
):
    w(nm, table(F(i), tcp_all(i, hb_rows(i)), cap, "tab:cap-" + nm))
hbs = [
    i
    for i in range(1124, len(recs))
    if parse(F(i))["kind"] == "TCP"
    and parse(F(i))["sp"] == 4000
    and frame_end(i) - l4pay(i) == 3
    and F(i)[l4pay(i) + 2] == 0x48
]
hbc = [
    i
    for i in range(1124, len(recs))
    if parse(F(i))["kind"] == "TCP"
    and parse(F(i))["sp"] == 45221
    and F(i)[l4pay(i) + 2 : l4pay(i) + 3] == b"R"
    and frame_end(i) - l4pay(i) == 3
]
num("hb server", [(i, round(rel(i) - rel(1124), 3)) for i in hbs])
num("hb client", [(i, round(rel(i) - rel(1124), 3)) for i in hbc])
