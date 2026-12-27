"""The loss recovery scenario against the NIC model, its ports cabled: the reference run that an
RTL run must equal."""

from __future__ import annotations

from sw.apps.t2tsession.session import HOST_TOKENS, OrderStatus, token_text
from tb.lib.t2t_retx import run
from tb.lib.test_t2t_orders import model_lab


def test_every_lost_frame_is_recovered_and_every_order_taken_once() -> None:
    seen = run(model_lab())
    host = token_text(1 + HOST_TOKENS)
    fired = [token_text(n) for n in range(1, 7)]
    assert seen.tokens == {"CARD01": fired, "CARD02": [token_text(1), host]}
    assert [list(s) for s in seen.statuses] == [fired, [token_text(1), host]]
    assert all(status is OrderStatus.LIVE for s in seen.statuses for status in s.values())
    for replies, tokens in zip(seen.replies, seen.statuses, strict=True):
        assert replies == [("order_accepted", t) for t in tokens], "one answer each"
    for flow, ring in enumerate(seen.ring):
        assert seen.stream[flow] == [payload for _, payload in ring], "as the card committed it"
    assert [hot for hot, _ in seen.ring[1]] == [True, False]
    assert seen.lost == 4
    assert seen.duplicate_tokens == seen.malformed == seen.bad_frames == 0
