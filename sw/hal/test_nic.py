"""Tests of the NIC driver against the mock card."""

from __future__ import annotations

import pytest

from sw.hal.csr import BusError, WordBus
from sw.hal.flows import RETX_SLOT_BYTES, RETX_SLOTS, Flow, FlowTag
from sw.hal.match import Entry, Fields, Key
from sw.hal.mock_flows import MockFlowTable
from sw.hal.mock_nic import MockNic, SentFrame
from sw.hal.nic import (
    HEADER_BYTES,
    INDEX_WRAP,
    NEAR_END_PMA,
    RETX_BASE,
    SLOT_BYTES,
    SLOTS,
    SYSMON_BASE,
    FrameHeader,
    Nic,
    NicError,
    Ring,
    Traffic,
    window,
)
from sw.hal.regmaps.nic import BLOCK
from sw.pktio import udp

FEED = udp.Datagram(
    src_mac=bytes.fromhex("020000000001"),
    dst_mac=udp.multicast_mac("239.129.2.3"),
    src_ip="10.0.0.1",
    dst_ip="239.129.2.3",
    src_port=50000,
    dst_port=31001,
    payload=b"feed" * 10,
)
FEED_ENTRY = Entry(
    Key(Fields(ip_proto=17, dst_port=31001), Fields(ip_proto=0xFF, dst_port=0xFFFF)),
    sinks=0b10,
)


def frame(n: int, length: int = 64) -> bytes:
    return bytes([n & 0xFF, n >> 8 & 0xFF]) + bytes((n + i) & 0xFF for i in range(length - 2))


def test_header_round_trip() -> None:
    h = FrameHeader(
        length=1514,
        bad=True,
        poison=True,
        port=1,
        ts_sof=(1 << 64) - 3,
        flow=9,
        ctr=True,
        stamp=True,
    )
    assert FrameHeader.unpack(h.pack()) == h
    assert FrameHeader(60, port=1).pack() == 60 | 1 << 18


def test_a_bus_that_is_not_a_nic_is_refused() -> None:
    class Zeros(WordBus):
        def read32(self, address: int) -> int:
            return 0

        def write32(self, address: int, value: int) -> None:
            raise AssertionError("nothing may be written to an unknown card")

    with pytest.raises(NicError, match="not a NIC"):
        Nic(Zeros())


def test_the_driver_waits_for_the_ring_reset_to_finish() -> None:
    class Resetting(MockNic):
        def __init__(self, polls: int) -> None:
            super().__init__()
            self.polls = polls

        def _status(self) -> int:
            self.polls -= 1
            return super()._status() | (1 << 24 if self.polls >= 0 else 0)

    Nic(Resetting(polls=5))
    with pytest.raises(NicError, match="stay in reset"):
        Nic(Resetting(polls=10_000))


def test_the_retransmit_window_is_not_read_while_the_rings_stay_in_reset() -> None:
    """The window crosses into the line clock; with that clock stopped a read would never end."""

    class Stopped(MockNic):
        stopped = False

        def _status(self) -> int:
            return super()._status() | (1 << 24 if self.stopped else 0)

        def read32(self, address: int) -> int:
            ring = address >= RETX_BASE or address == BLOCK.register("retx_head").address(0)
            assert not (self.stopped and ring), "the ring is read before the check"
            return super().read32(address)

    card = Stopped(flows=1)
    nic = Nic(card)
    card.stopped = True
    with pytest.raises(NicError, match="stay in reset"):
        nic.retx_frames()


def test_near_end_loopback_returns_frames_intact_and_in_order() -> None:
    card = MockNic()
    nic = Nic(card)
    nic.set_loopback(1, NEAR_END_PMA)
    frames = [frame(i, 60 + i * 37 % 1400) for i in range(10)]
    assert nic.send(1, frames) == 10
    got = nic.receive(1)
    assert [f.data for f in got] == frames
    assert all(f.port == 1 and not f.bad for f in got)
    stamps = [f.ts_sof for f in got]
    assert stamps == sorted(stamps) and len(set(stamps)) == 10, "start times rise"
    assert nic.receive(1) == [] and nic.rx_waiting(1) == 0


def test_cable_and_poison() -> None:
    card = MockNic()
    card.cable = {0: 1, 1: 0}
    nic = Nic(card)
    assert nic.send(0, [frame(1)], poison=True) == 1
    (got,) = nic.receive(1)
    assert got.data == frame(1) and got.bad, "a poisoned frame arrives with a bad FCS"
    assert nic.receive(0) == []


def test_without_loopback_frames_go_to_the_wire() -> None:
    card = MockNic()
    nic = Nic(card)
    nic.send(0, [frame(1), frame(2)])
    assert card.wire[0] == [SentFrame(frame(1), False), SentFrame(frame(2), False)]


def test_indices_wrap_through_many_rings() -> None:
    card = MockNic()
    nic = Nic(card)
    nic.set_loopback(0, NEAR_END_PMA)
    sent, got = [], []
    for batch in range(9):  # 9 x 50 frames: the indices wrap at 128 three times
        frames = [frame(50 * batch + i, 60 + i) for i in range(50)]
        assert nic.send(0, frames) == 50
        sent += frames
        got += [f.data for f in nic.receive(0)]
    assert got == sent
    assert nic.regs.read("rx_tail", 0) == len(sent) % INDEX_WRAP


def test_a_full_receive_ring_drops_and_counts() -> None:
    card = MockNic()
    nic = Nic(card)
    for i in range(SLOTS + 6):
        card.arrive(0, frame(i))
    assert nic.rx_waiting(0) == SLOTS
    assert nic.counters(0).rx_drops == 6
    assert [f.data for f in nic.receive(0, limit=10)] == [frame(i) for i in range(10)]
    card.arrive(0, frame(999))
    rest = nic.receive(0)
    assert [f.data for f in rest] == [frame(i) for i in range(10, SLOTS)] + [frame(999)]


def test_oversize_frames_are_dropped_and_counted() -> None:
    card = MockNic()
    nic = Nic(card)
    card.arrive(0, frame(1, SLOT_BYTES + 1))
    card.arrive(0, frame(2, SLOT_BYTES))
    assert [len(f.data) for f in nic.receive(0)] == [SLOT_BYTES]
    assert nic.counters(0).rx_oversize == 1


def test_send_refuses_frames_that_do_not_fit_a_slot() -> None:
    nic = Nic(MockNic())
    for bad in (b"", frame(0, SLOT_BYTES + 1)):
        with pytest.raises(ValueError, match="does not fit"):
            nic.send(0, [bad])


def test_a_bad_length_slot_is_skipped_and_counted() -> None:
    card = MockNic()
    nic = Nic(card)
    card.write_words(window(0, Ring.TX_HEADER), [0, 0, 0, 0])  # length 0
    nic.regs.write("tx_head", 1, 0)
    assert card.wire[0] == [] and nic.counters(0).tx_bad == 1
    assert nic.regs.read("tx_tail", 0) == 1


def test_a_new_driver_carries_on_from_the_card_indices() -> None:
    card = MockNic()
    first = Nic(card)
    first.set_loopback(0, NEAR_END_PMA)
    first.send(0, [frame(i) for i in range(5)])
    assert [f.data for f in first.receive(0, limit=2)] == [frame(0), frame(1)]
    second = Nic(card)
    assert [f.data for f in second.receive(0)] == [frame(i) for i in range(2, 5)]
    second.send(0, [frame(9)])
    assert [f.data for f in second.receive(0)] == [frame(9)]


def test_match_table_round_trip_and_routing() -> None:
    card = MockNic()
    nic = Nic(card)
    mac = Entry(
        Key(Fields(dst_mac=0x0200_0000_00AA, ethertype=0x88B5), Fields(dst_mac=(1 << 48) - 1)),
        sinks=0b11,
        mirror=True,
    )
    nic.set_match(1, 0, FEED_ENTRY)
    nic.set_match(1, 2, mac)
    table = nic.match_table(1)
    assert table[0] == FEED_ENTRY and table[2] == mac
    assert not table[1].key.enable and not table[3].key.enable
    assert all(not e.key.enable for e in nic.match_table(0)), "port 0's table is separate"

    feed = udp.build(FEED)
    card.arrive(1, feed)
    card.arrive(0, feed)
    assert card.hot[1] == [feed] and nic.receive(1) == [], "market data to the hot path only"
    assert len(nic.receive(0)) == 1, "port 0 has no entry: everything to the host"

    nic.set_match(1, 0, Entry(FEED_ENTRY.key, sinks=0b10, mirror=True))
    card.arrive(1, feed)
    assert len(card.hot[1]) == 2 and [f.data for f in nic.receive(1)] == [feed], "mirrored"

    nic.set_match(1, 0, None)
    assert not nic.match_table(1)[0].key.enable
    card.arrive(1, feed)
    assert len(card.hot[1]) == 2 and len(nic.receive(1)) == 1


def test_link_status_and_controls() -> None:
    card = MockNic()
    nic = Nic(card)
    assert nic.link().up(0) and nic.link().up(1)
    card.block_lock[1] = False
    link = nic.link()
    assert link.up(0) and not link.up(1)
    card.arrive(1, frame(1))
    assert nic.rx_waiting(1) == 0, "no lock, no frames"

    ctrl = nic.regs.block.register("ctrl")
    assert ctrl.field("preempt_en").get(nic.regs.read("ctrl")) == 1, "reset value"
    nic.set_preempt(False)
    nic.set_loopback(0, 4)
    word = nic.regs.read("ctrl")
    assert ctrl.field("preempt_en").get(word) == 0
    assert ctrl.field("sfp0_loopback").get(word) == 4
    nic.reset_transceivers()
    assert ctrl.field("gt_reset").get(nic.regs.read("ctrl")) == 0, "reset pulsed, then released"
    nic.clear_overflows()


def test_bus_errors_match_the_address_map() -> None:
    card = MockNic()
    for address in (0x3FC, window(0, Ring.RX_HEADER) + SLOTS * HEADER_BYTES, 9 * 0x20000, 0x2):
        with pytest.raises(BusError):
            card.read32(address)
    assert card.read32(0x400) == card.read32(0), "the register block repeats up to the DRP"
    assert card.read32(SYSMON_BASE + 0x400) == card.read32(SYSMON_BASE), "the DRP repeats too"
    assert card.read32(window(0, Ring.TX_DATA)) == 0, "transmit rings read 0"


def test_a_held_port_fills_its_transmit_ring() -> None:
    card = MockNic()
    nic = Nic(card)
    card.hold_tx[0] = True
    assert nic.send(0, [frame(i) for i in range(SLOTS + 5)]) == SLOTS
    assert nic.tx_free(0) == 0 and nic.send(0, [frame(0)]) == 0
    card.release_tx(0)
    assert [f.data for f in card.wire[0]] == [frame(i) for i in range(SLOTS)]
    assert nic.tx_free(0) == SLOTS


def test_a_tag_for_a_flow_the_card_lacks_is_refused() -> None:
    nic = Nic(MockNic())  # built without flows: a table of 0
    with pytest.raises(ValueError, match="the card has 0"):
        nic.send(0, [frame(1)], tags=[FlowTag(0)])
    with pytest.raises(ValueError, match="one tag"):
        nic.send(0, [frame(1)], tags=[])
    assert nic.send(0, [frame(1)], tags=[None]) == 1


def test_traffic_counts_frames_and_bytes_each_way() -> None:
    card = MockNic()
    card.cable = {0: 1, 1: 0}
    nic = Nic(card)
    nic.send(0, [frame(1, 100), frame(2, 64)])
    nic.send(0, [frame(3, 80)], poison=True)
    assert nic.traffic(0) == Traffic(0, 0, 0, 3, 244, 1)
    assert nic.traffic(1) == Traffic(3, 244, 1, 0, 0, 0), "the bad frame counts, as an FCS error"


def test_a_byte_counter_is_read_whole_across_a_carry() -> None:
    class Carrying(MockNic):
        """rx_bytes of port 0 carries into its high half between the first two reads."""

        def __init__(self) -> None:
            super().__init__()
            self.reads = 0

        def read32(self, address: int) -> int:
            if address == BLOCK.register("rx_bytes_hi").address(0):
                self.reads += 1
                return 0 if self.reads == 1 else 1
            if address == BLOCK.register("rx_bytes_lo").address(0):
                return 0xFFFFFFF0 if self.reads == 1 else 0x10
            return super().read32(address)

    traffic = Nic(Carrying()).traffic(0)
    assert traffic is not None and traffic.rx_bytes == 1 << 32 | 0x10


def test_a_counter_that_never_holds_still_is_an_error() -> None:
    class Racing(MockNic):
        def __init__(self) -> None:
            super().__init__()
            self.reads = 0

        def read32(self, address: int) -> int:
            if address == BLOCK.register("tx_bytes_hi").address(1):
                self.reads += 1
                return self.reads
            return super().read32(address)

    with pytest.raises(NicError, match="tx_bytes of port 1"):
        Nic(Racing()).traffic(1)


def test_sysmon_readings_in_degrees_and_volts() -> None:
    card = MockNic()
    card.drp[0x00] = 0x8000
    sysmon = Nic(card).sysmon()
    assert sysmon is not None
    assert round(sysmon.temperature_c, 2) == round(0x8000 * 509.3140064 / 65536 - 280.2308787, 2)
    assert (round(sysmon.vccint_v, 3), round(sysmon.vccaux_v, 3)) == (0.85, 1.8)
    card.write32(SYSMON_BASE + 4 * 0x41, 0x1_2000)
    assert card.drp[0x41] == 0x2000, "DRP registers are 16 bits"


def test_a_bitstream_without_telemetry_reads_none() -> None:
    class Old(MockNic):
        def read32(self, address: int) -> int:
            if address == BLOCK.register("version").address():
                return 0x00010000
            return super().read32(address)

    nic = Nic(Old())
    assert not nic.has_telemetry
    assert nic.traffic(0) is None and nic.sysmon() is None


class CountingBus(MockNic):
    """Counts the reads of the first word of each retransmit slot."""

    def __init__(self) -> None:
        super().__init__(flows=1)
        self.slot_reads = 0
        s = Flow(local_ip=1, remote_ip=2, local_port=3, remote_port=4, seq=0, ack=0, ip_id=0)
        flows = Nic(self).flows()
        flows.set_up(0, s)
        flows.give(0)

    def read32(self, address: int) -> int:
        offset = address - RETX_BASE
        if 0 <= offset < RETX_SLOTS * RETX_SLOT_BYTES and offset % RETX_SLOT_BYTES == 0:
            self.slot_reads += 1
        return super().read32(address)

    def keep(self, n: int) -> None:
        """`n` hot frames into the ring, one byte of payload each."""
        for _ in range(n):
            self.send_hot(0, bytes(16) + (41).to_bytes(2, "big") + bytes(36 + 1), ctr=False)


def test_each_retransmit_slot_is_read_from_the_card_once() -> None:
    card = CountingBus()
    nic = Nic(card)
    card.keep(3)
    first = nic.retx_frames(0)
    assert first == nic.retx_frames(0) and len(first[1]) == 3 and card.slot_reads == 3
    card.keep(2)
    assert nic.retx_frames(3)[1] == nic.retx_frames(0)[1][3:] and card.slot_reads == 5
    card.keep(RETX_SLOTS)  # all of them overwritten
    head, frames = nic.retx_frames(0)
    assert head == 5 + RETX_SLOTS and len(frames) == RETX_SLOTS - 1
    assert card.slot_reads == 5 + RETX_SLOTS - 1
    nic.retx_frames(0)
    assert card.slot_reads == 5 + RETX_SLOTS - 1


def test_a_reset_of_the_ring_drops_the_cached_frames() -> None:
    card = CountingBus()
    nic = Nic(card)
    card.keep(3)
    nic.retx_frames(0)
    reset = MockFlowTable(1)
    reset.flows = card.flow_table.flows
    card.flow_table = reset
    card.keep(1)
    head, frames = nic.retx_frames(0)
    assert (head, len(frames), card.slot_reads) == (1, 1, 4) and nic.retx_head() == 1
    with pytest.raises(NicError, match="reset"):
        nic.retx_frames(3)


def test_tx_done_follows_what_the_card_has_taken() -> None:
    card = MockNic()
    nic = Nic(card)
    assert nic.tx_done(0, nic.tx_mark(0))
    for _ in range(2):  # past the ring indices' wrap
        assert nic.send(0, [frame(1)] * SLOTS) == SLOTS
    card.hold_tx[0] = True
    assert nic.send(0, [frame(2)] * 3) == 3
    mark = nic.tx_mark(0)
    assert mark == 2 * SLOTS + 3
    assert nic.tx_done(0, mark - 3) and not nic.tx_done(0, mark - 2)
    card.release_tx(0)
    assert nic.tx_done(0, mark)
    assert Nic(card).tx_mark(0) == 0, "a new driver counts from its start"


class OverwritingBus(CountingBus):
    """Writes `burst` more frames as the header of slot `at` is read, once."""

    def __init__(self) -> None:
        self.at, self.burst = -1, 0  # before the base class reads the bus
        super().__init__()

    def read32(self, address: int) -> int:
        if self.burst and address == RETX_BASE + self.at * RETX_SLOT_BYTES:
            burst, self.burst = self.burst, 0
            self.keep(burst)
        return super().read32(address)


def test_a_frame_overwritten_while_it_is_read_is_neither_returned_nor_kept() -> None:
    card = OverwritingBus()
    nic = Nic(card)
    card.keep(RETX_SLOTS - 1)
    card.at, card.burst = 0, 2  # slot 0 gets frame 128 just before frame 0 is read from it
    head, frames = nic.retx_frames(0)
    assert head == RETX_SLOTS - 1 and len(frames) == RETX_SLOTS - 3, "frames 0 and 1 are gone"
    assert sorted(nic._retx_cache) == list(range(2, head)), "nothing torn was kept"


def test_cached_frames_are_returned_even_if_their_slots_are_rewritten_during_a_read() -> None:
    card = OverwritingBus()
    nic = Nic(card)
    card.keep(RETX_SLOTS - 1)
    _, cached = nic.retx_frames(0)
    card.keep(1)
    card.at, card.burst = RETX_SLOTS - 1, 3  # as the one new frame is read
    head, frames = nic.retx_frames(0)
    assert head == RETX_SLOTS and frames[:-1] == cached[1:], "frames 1 to 3 are still known"
    assert len(frames) == RETX_SLOTS - 1
