"""Receive ring transactions, including the wrap between the last slot and slot zero."""

from io import BytesIO
from unittest.mock import call, patch

import pytest

from sw.hal.csr import BusError
from sw.hal.mock_nic import MockNic
from sw.hal.mock_xdma import BurstMock
from sw.hal.nic import DMA_REGIONS, HEADER_BYTES, SLOT_BYTES, SLOTS, Nic, NicError, Ring, window
from sw.hal.regmaps.nic import BLOCK
from sw.hal.xdma import XdmaBus
from tools.card_replay.journal import RecordingBus


@pytest.mark.parametrize("first", [0, SLOTS - 2])
def test_batch(first: int) -> None:
    card = MockNic()
    nic = Nic(card)
    for _ in range(first):
        card.arrive(0, b"x")
    nic.receive(0)
    frames = [b"a" * 61, b"b" * SLOT_BYTES, b"c" * 67, b"d" * 8, b"later"]
    for i, frame in enumerate(frames):
        card.arrive(0, frame, bad=i == 2)
    with (
        patch.object(card, "read_words", wraps=card.read_words) as runs,
        patch.object(card, "read32", wraps=card.read32) as reads,
        patch.object(card, "write32", wraps=card.write32) as writes,
    ):
        got = nic.receive(0, limit=4)
    assert [f.data for f in got] == frames[:4]
    assert [f.bad for f in got] == [False, False, True, False]
    assert [f.ts_sof for f in got] == sorted({f.ts_sof for f in got})
    assert reads.call_args_list.count(call(BLOCK.register("rx_head").address())) == 1
    writes.assert_called_once_with(BLOCK.register("rx_tail").address(), first + 4)
    base = window(0, Ring.RX_DATA)
    headers = window(0, Ring.RX_HEADER)
    expected = (
        [call(headers + first * HEADER_BYTES, 8), call(headers, 8)]
        if first
        else [call(headers, 16)]
    )
    for i, lanes in enumerate([16, SLOT_BYTES // 4, 18, 2]):
        expected.append(call(base + (first + i) % SLOTS * SLOT_BYTES, lanes))
    assert runs.call_args_list == expected
    assert [f.data for f in nic.receive(0)] == [b"later"]


@pytest.mark.parametrize("recording", [False, True])
def test_dma_wrap(recording: bool) -> None:
    card = BurstMock()
    bus = XdmaBus(card, DMA_REGIONS)
    nic = Nic(RecordingBus(bus, BytesIO()) if recording else bus)
    first = SLOTS - 2
    for _ in range(first):
        card.arrive(0, b"padding")
    nic.receive(0)
    frames = [b"a" * 61, b"b" * SLOT_BYTES, b"c" * 67, b"d" * 8]
    for frame in frames:
        card.arrive(0, frame)
    with (
        patch.object(card, "dma_read", wraps=card.dma_read) as dma,
        patch.object(bus, "read_bytes", wraps=bus.read_bytes) as data,
    ):
        assert [f.data for f in nic.receive(0)] == frames
    base = window(0, Ring.RX_DATA)
    assert dma.call_args_list == [
        call(window(0, Ring.RX_HEADER), SLOTS * HEADER_BYTES),
        call(base + first * SLOT_BYTES, 2 * SLOT_BYTES),
        call(base, SLOT_BYTES + 8),
    ]
    assert data.call_count == 2


def test_bad_batch_keeps_tail() -> None:
    card = MockNic()
    nic = Nic(card)
    card.arrive(0, b"good")
    card.arrive(0, b"bad")
    card._rx_header[0][HEADER_BYTES // 4] = SLOT_BYTES + 1
    with pytest.raises(NicError, match="slot 1"):
        nic.receive(0)
    assert nic.rx_waiting(0) == 2


def test_dma_for_one_header_and_no_padding_on_bar() -> None:
    card = BurstMock()
    bus = XdmaBus(card, DMA_REGIONS)
    nic = Nic(bus)
    for _ in range(SLOTS - 1):
        card.arrive(0, b"padding")
    nic.receive(0)
    card.arrive(0, b"x" * 100)
    with patch.object(card, "dma_read", wraps=card.dma_read) as runs:
        assert nic.receive(0)[0].data == b"x" * 100
    assert runs.call_count == 2
    for _ in range(2):
        card.arrive(1, b"short")
    with (
        patch.object(bus, "read_words", wraps=bus.read_words) as reads,
        patch.object(bus, "read_bytes", wraps=bus.read_bytes) as data,
    ):
        assert [f.data for f in nic.receive(1)] == [b"short", b"short"]
    # Port 1's data is BAR-only: the headers in one run, then each frame without its padding.
    assert [c.args[1] for c in reads.call_args_list] == [8]
    assert [c.args[1] for c in data.call_args_list] == [2, 2]


def test_bulk_conversion_and_errors() -> None:
    card = BurstMock()
    bus = XdmaBus(card, DMA_REGIONS)
    card.arrive(0, bytes(range(256)))
    start = window(0, Ring.RX_DATA)
    assert bus.read_words(start, 64) == card.read_words(start, 64)
    assert bus.read_words(start + 4, 1) == [0x07060504]
    with (
        patch.object(card, "dma_read", side_effect=OSError("broken")),
        pytest.raises(BusError, match="broken"),
    ):
        bus.read_words(start, 64)
    with (
        patch.object(card, "dma_read", return_value=b""),
        pytest.raises(BusError, match="DMA"),
    ):
        bus.read_words(start, 64)


def test_read_bytes_checks_the_transfer_length() -> None:
    card = BurstMock()
    bus = XdmaBus(card, DMA_REGIONS)
    card.arrive(0, bytes(range(256)))
    assert bus.read_bytes(window(0, Ring.RX_DATA), 64) == bytes(range(256))
    with (
        patch.object(card, "dma_read", return_value=b"\0" * 10),
        pytest.raises(BusError, match="10 of 256"),
    ):
        bus.read_bytes(window(0, Ring.RX_DATA), 64)
