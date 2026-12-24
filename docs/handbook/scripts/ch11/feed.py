"""Write data/ch11-{feed0,feed1,feed3,dir,counts}.tex, ch11-tl.dat and ch11-tl2.dat: the feed tables and the traffic counts and timelines."""

import struct
from collections import Counter, defaultdict

from cap import parse, recs
from common import F, frame_end, l4pay, msg_rows, rel, w
from lib import OUT, Row, cks, eth_rows, ip_rows, table

from sw.proto.fields.sgx_titan_itch import PROTOCOL as IP_

# A MoldUDP64 message block has no value of its own: it is expanded into field rows.
MoldRow = tuple[int, int, str, str | None]


def udp_rows(i: int) -> list[Row]:
    f = F(i)
    u = f[34:]
    ln = int.from_bytes(u[4:6], "big")
    c = int.from_bytes(u[6:8], "big")
    seg = f[34 : 34 + ln]
    ps = f[26:34] + struct.pack("!BBH", 0, 17, ln)
    ok = cks(ps + seg) == 0xFFFF
    return [
        (34, 2, "Source port", str(int.from_bytes(u[0:2], "big"))),
        (36, 2, "Destination port", str(int.from_bytes(u[2:4], "big"))),
        (38, 2, "Length", str(ln)),
        (
            40,
            2,
            "Checksum",
            "0x{:04x}{}".format(c, " (verifies)" if ok else " (offloaded, see text)"),
        ),
    ]


def mold_rows(i: int) -> list[MoldRow]:
    f = F(i)
    m = f[42 : frame_end(i)]
    rows: list[MoldRow] = [
        (42, 10, "Session", f'"{m[:10].decode().rstrip()}"'),
        (52, 8, "Sequence number", "{:d}".format(int.from_bytes(m[10:18], "big"))),
        (60, 2, "Message count", "{:d}".format(int.from_bytes(m[18:20], "big"))),
    ]
    o = 62
    mm = m[20:]
    k = 0
    while mm:
        n = int.from_bytes(mm[:2], "big")
        body = mm[2 : 2 + n]
        rows.append((o, 2, f"Block {k:d} length", f"{n:d}"))
        nm = IP_.by_type(chr(body[0])).name
        rows.append((o + 2, n, f"Block {k:d}: {nm}", None))
        o += 2 + n
        mm = mm[2 + n :]
        k += 1
    return rows


def feed_table(i: int, caption: str, label: str) -> str:
    f = F(i)
    rows = eth_rows(f) + ip_rows(f) + udp_rows(i)
    mr = mold_rows(i)
    out: list[Row] = []
    for off, n, field, val in mr:
        if val is None:
            body = f[off : off + n]
            name = IP_.by_type(chr(body[0])).name
            # expand by sub-rows
            out += msg_rows(off, body, IP_, name)
        else:
            out.append((off, n, field, val))
    return table(f, rows + out, caption, label)


w(
    "feed1",
    feed_table(1, "MoldUDP64 datagram with two Add Order messages (frame 1).", "tab:cap-feed1"),
)
w(
    "feed3",
    feed_table(
        3,
        "MoldUDP64 datagram with a Seconds message, two Order Deletes and two Add Orders (frame 3).",
        "tab:cap-feed3",
    ),
)
# snapshot datagram: summary only
f = F(0)
rows: list[MoldRow] = [*eth_rows(f), *ip_rows(f), *udp_rows(0), *mold_rows(0)]
# first message full: seconds, system event; directory summarized
sub: list[Row] = []
for off, n, field, val in rows:
    if val is None and n in (130, 29):
        sub.append((off, n, field, "see text"))
    elif val is None:
        body = f[off : off + n]
        sub += msg_rows(off, body, IP_, IP_.by_type(chr(body[0])).name)
    else:
        sub.append((off, n, field, val))
w("feed0", table(f, sub, "The first feed datagram: session start (frame 0).", "tab:cap-feed0"))
# R directory message rows for the text (frame 0, first R)
mm = f[62:]
o = 62
msgs = []
while mm:
    n = int.from_bytes(mm[:2], "big")
    msgs.append((o + 2, mm[2 : 2 + n]))
    o += 2 + n
    mm = mm[2 + n :]
o, body = msgs[2]
w(
    "dir",
    table(
        f[o : o + len(body)],
        [(r[0] - o, r[1], r[2], r[3]) for r in msg_rows(o, body, IP_, "order_book_directory")],
        "Order Book Directory message for SIMA (frame 0, message 3), offsets from the message start.",
        "tab:cap-dir",
    ),
)


# ---- counts table
def classify(i: int) -> str:
    f = F(i)
    d = parse(f)
    k = d["kind"]
    if k == "UDP":
        return "MoldUDP64 feed datagram"
    if k == "ARP":
        return (
            "ARP request ({})".format(
                "card" if f[6:12] == bytes.fromhex("025342450002") else "exchange"
            )
            if d["op"] == 1
            else "ARP reply ({})".format(
                "card" if f[6:12] == bytes.fromhex("025342450002") else "exchange"
            )
        )
    if k == "ICMP":
        who = "card" if f[6:12] == bytes.fromhex("025342450002") else "exchange"
        return "ICMP echo {} ({})".format("request" if d["icmp"] == 8 else "reply", who)
    who = "card" if d["sp"] != 4000 else "exchange"
    pl = frame_end(i) - l4pay(i)
    fl = d["fl"]
    if fl & 2:
        return "TCP SYN{} ({})".format("-ACK" if fl & 16 else "", who)
    if fl & 1:
        return f"TCP FIN ({who})"
    if pl == 0:
        return f"TCP pure ACK ({who})"
    return f"TCP data ({who})"


def tally(lo: int, hi: int) -> dict[str, list[int]]:
    c = defaultdict(list)
    for i in range(lo, hi):
        c[classify(i)].append(len(F(i)))
    return c


allc = tally(0, len(recs))
lastc = tally(1124, len(recs))
order = [
    "MoldUDP64 feed datagram",
    "ARP request (card)",
    "ARP reply (exchange)",
    "ARP request (exchange)",
    "ARP reply (card)",
    "ICMP echo request (card)",
    "ICMP echo reply (exchange)",
    "ICMP echo request (exchange)",
    "ICMP echo reply (card)",
    "TCP SYN (card)",
    "TCP SYN-ACK (exchange)",
    "TCP pure ACK (card)",
    "TCP pure ACK (exchange)",
    "TCP data (card)",
    "TCP data (exchange)",
    "TCP FIN (card)",
    "TCP FIN (exchange)",
]
for k in allc:
    assert k in order, k
L = [
    r"\begin{tabular}{@{}lrrrrrr@{}}",
    r"\toprule & \multicolumn{3}{c}{Whole file} & \multicolumn{3}{c}{Logged run} \\ \cmidrule(lr){2-4}\cmidrule(lr){5-7}",
    r"Frame type & Frames & Min & Max & Frames & Min & Max \\ \midrule",
]


def cell(c: dict[str, list[int]], k: str) -> tuple[str, str, str]:
    v = c.get(k)
    return (str(len(v)), str(min(v)), str(max(v))) if v else ("0", "--", "--")


ta = tb = 0
for k in order:
    ca = cell(allc, k)
    cb = cell(lastc, k)
    ta += int(ca[0])
    tb += int(cb[0])
    L.append("{} & {} & {} & {} & {} & {} & {} \\\\".format(k, *ca, *cb))
L.append(rf"\midrule Total & {ta:d} & & & {tb:d} & & \\")
L.append(r"\bottomrule\end{tabular}")
w("counts", "\n".join(L))
# ---- timeline data
bins: defaultdict[int, Counter[str]] = defaultdict(Counter)
for i in range(len(recs)):
    d = parse(F(i))
    t = rel(i)
    b = int(t // 10)
    k = d["kind"]
    bins[b][
        "feed" if k == "UDP" else "arp" if k == "ARP" else "icmp" if k == "ICMP" else "tcp"
    ] += 1
nb = int(rel(len(recs) - 1) // 10) + 1
with open(OUT + "ch11-tl.dat", "w") as fh:
    fh.write("t feed arp icmp tcp\n")
    for b in range(nb):
        fh.write(
            "{:d} {:d} {:d} {:d} {:d}\n".format(
                b * 10 + 5, bins[b]["feed"], bins[b]["arp"], bins[b]["icmp"], bins[b]["tcp"]
            )
        )
# 0.5 s bins in the last run
b2: defaultdict[int, Counter[str]] = defaultdict(Counter)
for i in range(1124, len(recs)):
    d = parse(F(i))
    t = rel(i) - rel(1124)
    b = int(t // 1.0)
    k = d["kind"]
    key = (
        "feed"
        if k == "UDP"
        else "arp"
        if k == "ARP"
        else "icmp"
        if k == "ICMP"
        else ("tcpc" if d["sp"] != 4000 else "tcpx")
    )
    b2[b][key] += 1
n2 = int((rel(len(recs) - 1) - rel(1124)) // 1.0) + 1
with open(OUT + "ch11-tl2.dat", "w") as fh:
    fh.write(
        "t feed arp icmp tcpc tcpx\n"
        + "".join(
            "{:.1f} {:d} {:d} {:d} {:d} {:d}\n".format(
                b * 1.0 + 0.5,
                b2[b]["feed"],
                b2[b]["arp"],
                b2[b]["icmp"],
                b2[b]["tcpc"],
                b2[b]["tcpx"],
            )
            for b in range(n2)
        )
    )
