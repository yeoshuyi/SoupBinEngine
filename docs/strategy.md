# Strategies

A strategy decides what the card trades on; the card does the trading. `sw/strategy` gives it
the market as the host sees it and puts the rule sets it returns on the block through
[t2tctl](t2tctl.md). The strategy's speed is not on the hot path. It moves limits between
triggers; the card fires on the feed by itself, a few hundred nanoseconds after a message.

## The API

```python
class Strategy(Protocol):
    def on_update(self, update: Update, market: MarketBook) -> RuleSet | None: ...
    def on_fill(self, fill: Fill, order_book_id: int) -> RuleSet | None: ...
```

- `on_update` gets every update of the host's book (`sw.book.market.MarketBook`, built from the copy of
  the feed the card mirrors to the host).
- `on_fill` gets every fill of the card's orders, from the order session.

Either can return a new `RuleSet`, or None to keep the current one.

`Runner` connects a strategy to a `Controller`:
- It validates each rule set against the card as it is at the moment: a function gives the
  `Card`, since the flows the card owns change with hand-offs. A refused set is kept in
  `refused` with the reasons, and the card carries on with the last set applied.
- It applies the rest with `keep_spent`, so moving a limit never hands back credits the card
  has spent.
- It passes the updates on to the controller, so rules marked `rearm` get their credits back
  when a book returns to continuous trading.

## The example: `BboLifter`

For each book it trades, the lifter arms one rule. The rule buys any new offer (an ITCH Add
Order on the sell side) at or under the BBO mid less an edge, with an IOC order at that limit. It
re-centres when the top of the book moves. A book's `orders` budget is the rule's credits, so
the card stops after sending that many orders, however often the limit moves. The rule re-arms
when the book returns to continuous trading, which starts a new budget. A book's `mode` is the
rule's: `speculative` by default, or `confirmed`, which suits a busy book (a speculative fire
that fails its rule is poisoned, and the poison limiter then holds the fires that would match).

## The loop in mock mode

`sw/strategy/test_strategy.py` runs the whole loop in one process with the lab exchange
(`tools/mock_titan/lab.py`) and the NIC model with its tick-to-trade block:
1. A market maker quotes 998 / 1002, and the strategy arms a limit of 1000.
2. A seller offers at 999.
3. The card model fires on the Add Order and lifts it.
4. The exchange fills it.
5. The order session files the card's order from the Accepted and sees the execution.
6. The credit drops.

With a budget of two, a third seller rests on the book. The test also checks:
- the tokens the exchange saw are exactly the card's;
- the host's books equal the exchange's, level by level;
- host orders on the card take their own tokens, even when the trigger fires in between;
- only the trigger's orders move the card's counter;
- a rejected trigger order is filed as the trigger's, and both sides of a self-trade are filed.
