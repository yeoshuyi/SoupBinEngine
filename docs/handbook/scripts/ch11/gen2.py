import struct
from collections import Counter, defaultdict
from itertools import pairwise

from cap import parse, recs
from common import F, frame_end, l4pay, msg_rows, num, rel, w
from lib import OUT, cks, eth_rows, ip_rows, table

from sw.proto import moldudp64
from sw.proto.fields.sgx_titan_itch import PROTOCOL as IP_


def udp_rows(i):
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


def mold_rows(i):
    f = F(i)
    m = f[42 : frame_end(i)]
    rows = [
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


def feed_table(i, caption, label, expand=()):
    f = F(i)
    rows = eth_rows(f) + ip_rows(f) + udp_rows(i)
    mr = mold_rows(i)
    out = []
    for r in mr:
        if r[3] is None:
            body = f[r[0] : r[0] + r[1]]
            name = IP_.by_type(chr(body[0])).name
            # expand by sub-rows
            sr = msg_rows(r[0], body, IP_, name)
            out += sr
        else:
            out.append(r)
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
rows = eth_rows(f) + ip_rows(f) + udp_rows(0) + mold_rows(0)
# first message full: seconds, system event; directory summarized
sub = []
for r in rows:
    if r[3] is None and r[1] in (130, 29):
        sub.append((r[0], r[1], r[2], "see text"))
    elif r[3] is None:
        body = f[r[0] : r[0] + r[1]]
        sub += msg_rows(r[0], body, IP_, IP_.by_type(chr(body[0])).name)
    else:
        sub.append(r)
w("feed0", table(f, sub, "The first feed datagram: session start (frame 0).", "tab:cap-feed0"))
# R directory message rows for the text (frame 0, first R)
mm = f[62:]
n = int.from_bytes(mm[:2], "big")
k = 0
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
# stats
feeds = [i for i in range(len(recs)) if parse(F(i)).get("dp") == 31001]
num("feeds", len(feeds))
sz = Counter(len(F(i)) for i in feeds)
num("sizes", sorted(sz.items()))
gaps = [(recs[b].time_ns - recs[a].time_ns) / 1e6 for a, b in pairwise(feeds)]
num("feed gap ms min/max/median", min(gaps), max(gaps), sorted(gaps)[len(gaps) // 2])
seqs = []
tot = 0
types = Counter()
for i in feeds:
    p = moldudp64.Packet.decode(F(i)[42 : frame_end(i)])
    tot += len(p.messages)
    for m in p.messages:
        types[chr(m[0])] += 1
    seqs.append((p.sequence, len(p.messages)))
contig = all(a[0] + a[1] == b[0] for a, b in pairwise(seqs))
num("msgs", tot, "last seq", seqs[-1], "contiguous", contig, types)
num("feed ip", F(1)[14:34].hex(), "udp", F(1)[34:42].hex(), "ipcks ok", cks(F(1)[14:34]) == 0xFFFF)
fin = [i for i in feeds if i >= 1124]
num("final-run feeds", len(fin), "in 0..", rel(fin[0]), rel(fin[-1]))
# udp checksum field of feed
for i in (0, 1, 3):
    print(i, udp_rows(i)[3])


# ---- counts table
def classify(i):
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


def tally(lo, hi):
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


def cell(c, k):
    v = c.get(k)
    return (str(len(v)), str(min(v)), str(max(v))) if v else ("0", "--", "--")


ta = tb = 0
for k in order:
    a = cell(allc, k)
    b = cell(lastc, k)
    ta += int(a[0])
    tb += int(b[0])
    L.append("{} & {} & {} & {} & {} & {} & {} \\\\".format(k, *a, *b))
L.append(rf"\midrule Total & {ta:d} & & & {tb:d} & & \\")
L.append(r"\bottomrule\end{tabular}")
w("counts", "\n".join(L))
num("total", ta, tb)
# bytes per type
num("bytes all", sum(len(F(i)) for i in range(len(recs))), "feed", sum(len(F(i)) for i in feeds))
# ---- timeline data
bins = defaultdict(lambda: Counter())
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
b2 = defaultdict(Counter)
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
num(
    "last frame rel to T0",
    rel(len(recs) - 1),
    "run6 start",
    rel(1124),
    "span of last run",
    rel(len(recs) - 1) - rel(1124),
)
for a in (109, 568, 603, 865, 898, 992, 1124):
    num("run start", a, rel(a))

cardf = [i for i in range(1124, len(recs)) if F(i)[6:12] == bytes.fromhex("025342450002")]
g = [(recs[b].time_ns - recs[a].time_ns) / 1e6 for a, b in pairwise(cardf)]
g2 = sorted(x for x in g if x > 1)
num(
    "card frames",
    len(cardf),
    "gaps>1ms n",
    len(g2),
    "median",
    g2[len(g2) // 2],
    "min",
    g2[0],
    "max",
    g2[-1],
    "mean",
    sum(g2) / len(g2),
)
# icmp card-sent request spacing
num(
    "icmp card req gaps ms",
    [(recs[b].time_ns - recs[a].time_ns) / 1e6 for a, b in ((1126, 1128), (1128, 1130))],
)
num(
    "icmp exch req gaps ms",
    [(recs[b].time_ns - recs[a].time_ns) / 1e6 for a, b in ((1134, 1136), (1136, 1138))],
)
num(
    "ping replies",
    [
        (recs[b].time_ns - recs[a].time_ns) / 1e6
        for a, b in ((1134, 1135), (1136, 1137), (1138, 1139))
    ],
)
num(
    "card ping rtts us",
    [
        (recs[b].time_ns - recs[a].time_ns) / 1e3
        for a, b in ((1126, 1127), (1128, 1129), (1130, 1131))
    ],
)
num(
    "1006..1009",
    rel(1143) - rel(1140),
    "handshake total ms",
    (recs[1142].time_ns - recs[1140].time_ns) / 1e6,
)
num("fin seq", [(i, rel(i) - rel(1124)) for i in (1222, 1224, 1225, 1226, 1227, 1228, 1229, 1230)])
num(
    "frames after 660.3",
    [(i, round(rel(i) - rel(1124), 3), parse(F(i))["kind"]) for i in range(1090, len(recs))][:8],
)
num("frame1016..: 1147->1014 ms", (recs[1014].time_ns - recs[1147].time_ns) / 1e6)
