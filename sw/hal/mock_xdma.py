"""Read port zero's receive rings through the mock card's DMA interface."""

import struct

from sw.hal.mock_nic import MockNic
from sw.hal.nic import SLOT_BYTES, SLOTS, Ring, window


class BurstMock(MockNic):
    """Supply XDMA's byte reads from MockNic RAM, including the cost of decoding DMA words."""

    def dma_read(self, address: int, size: int) -> bytes:
        start = address - window(0, Ring.RX_DATA)
        if start >= 0 and start + size <= SLOTS * SLOT_BYTES:
            return bytes(self._rx_data[0][start : start + size])
        offset = (address - window(0, Ring.RX_HEADER)) // 4
        assert offset >= 0
        return struct.pack(f"<{size // 4}I", *self._rx_header[0][offset : offset + size // 4])
