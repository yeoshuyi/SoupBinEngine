"""The exchange's market data: book events as ITCH messages in MoldUDP64 packets.

One MoldUDP64 session carries every instrument. The session opens with a system event, the
directory (`R`) and the state (`O`) of every instrument. A Seconds message goes out whenever the
second changes, and every other message carries its nanoseconds within the second. `flush()` packs
what is waiting into packets of at most the maximum UDP payload; `heartbeat()` is the empty packet
sent when nothing happens. Every message is kept, so a retransmission request can be answered.
"""

from __future__ import annotations

from sw.proto import itch
from sw.proto.model import Value
from sw.proto.moldudp64 import BLOCK, HEADER, MAX_PAYLOAD, Packet
from tools.mock_titan.engine import Added, Deleted, Event, Executed, InstrumentSpec

NS_PER_SECOND = 1_000_000_000
STATE_CONTINUOUS = "CONTINUOUS"


def directory(spec: InstrumentSpec) -> dict[str, Value]:
    return {
        "order_book_id": spec.order_book_id,
        "symbol": spec.symbol,
        "long_name": f"Simulated future {spec.symbol}"[:32],
        "isin": "",
        "financial_product": 3,
        "trading_currency": "USD",
        "decimals_in_price": spec.decimals,
        "decimals_in_nominal_value": 0,
        "odd_lot_size": 0,
        "round_lot_size": spec.round_lot,
        "block_lot_size": 0,
        "nominal_value": 0,
        "number_of_legs": 0,
        "underlying_order_book_id": 0,
        "strike_price": None,
        "expiration_date": 20271231,
        "decimals_in_strike_price": 0,
        "put_or_call": 0,
        "ranking_type": 1,
    }


class Publisher:
    def __init__(self, session: str) -> None:
        self.session = session
        self.history: list[bytes] = []  # every message, message n at index n - 1
        self._pending: list[bytes] = []
        self._sent = 0  # messages already packed into packets
        self._second: int | None = None

    @property
    def next_sequence(self) -> int:
        return self._sent + 1

    @property
    def sent_all(self) -> bool:
        """Every message is in a packet: the books stand at `next_sequence - 1`."""
        return not self._pending

    def _add(self, now_ns: int, name: str, values: dict[str, Value]) -> None:
        second = now_ns // NS_PER_SECOND
        if second != self._second:
            self._second = second
            self._queue(itch.encode("seconds", {"second": second}))
        self._queue(itch.encode(name, {"timestamp_ns": now_ns % NS_PER_SECOND, **values}))

    def _queue(self, message: bytes) -> None:
        self.history.append(message)
        self._pending.append(message)

    def start(self, now_ns: int, instruments: list[InstrumentSpec]) -> None:
        self._add(now_ns, "system_event", {"event_code": "O"})
        for spec in instruments:
            self._add(now_ns, "order_book_directory", directory(spec))
        for spec in instruments:
            values: dict[str, Value] = {
                "order_book_id": spec.order_book_id,
                "state_name": STATE_CONTINUOUS,
            }
            self._add(now_ns, "order_book_state", values)

    def on_events(self, events: list[Event]) -> None:
        for e in events:
            if isinstance(e, Added):
                self._add(
                    e.time_ns,
                    "add_order",
                    {
                        "order_id": e.order_id,
                        "order_book_id": e.order_book_id,
                        "side": e.side,
                        "order_book_position": e.position,
                        "quantity": e.quantity,
                        "price": e.price,
                        "order_attributes": 0,
                        "lot_type": 2,
                        "ranking_time": e.time_ns,
                    },
                )
            elif isinstance(e, Executed):
                self._add(
                    e.time_ns,
                    "order_executed",
                    {
                        "order_id": e.order_id,
                        "order_book_id": e.order_book_id,
                        "side": e.side,
                        "executed_quantity": e.quantity,
                        "match_id": e.match_id,
                        "combo_group_id": 0,
                        "reserved_1": "",
                        "reserved_2": "",
                    },
                )
            elif isinstance(e, Deleted):
                values: dict[str, Value] = {
                    "order_id": e.order_id,
                    "order_book_id": e.order_book_id,
                    "side": e.side,
                }
                self._add(e.time_ns, "order_delete", values)

    def flush(self) -> list[Packet]:
        """The waiting messages, packed into as few packets as fit."""
        packets: list[Packet] = []
        batch: list[bytes] = []
        size = HEADER.length
        for message in self._pending:
            need = BLOCK.length + len(message)
            if batch and size + need > MAX_PAYLOAD:
                packets.append(Packet(self.session, self.next_sequence, tuple(batch)))
                self._sent += len(batch)
                batch, size = [], HEADER.length
            batch.append(message)
            size += need
        if batch:
            packets.append(Packet(self.session, self.next_sequence, tuple(batch)))
            self._sent += len(batch)
        self._pending = []
        return packets

    def heartbeat(self) -> Packet:
        return Packet(self.session, self.next_sequence)

    def end(self, now_ns: int) -> list[Packet]:
        self._add(now_ns, "system_event", {"event_code": "C"})
        return [*self.flush(), Packet(self.session, self.next_sequence, end_of_session=True)]

    def retransmit(self, sequence: int, count: int) -> Packet:
        """Messages from `sequence` on, as many of `count` as were sent and fit one packet."""
        if sequence < 1 or count < 0 or sequence > self.next_sequence:
            raise ValueError(f"no messages at sequence {sequence}, count {count}")
        batch: list[bytes] = []
        size = HEADER.length
        for message in self.history[sequence - 1 : min(sequence - 1 + count, self._sent)]:
            if size + BLOCK.length + len(message) > MAX_PAYLOAD:
                break
            batch.append(message)
            size += BLOCK.length + len(message)
        return Packet(self.session, sequence, tuple(batch))
