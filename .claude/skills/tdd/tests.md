# Good and bad tests

The examples are shortened from real tests. Helpers such as `_harness` and `_tick` live in the test
file they come from.

## Good tests

Run real code through public interfaces. Wire the real lightweight implementations, not mocks:
`InMemoryBus`, `SQLiteStore`, `PaperExchange`, `ManualClock` and `ReplayFeed`. See
[mocking.md](mocking.md) for when a mock is right.

```python
# GOOD: checks the outcome through the public interface
def test_a_market_order_fills_at_the_latest_tick() -> None:
    exchange, bus, clock, fills = _harness()  # real PaperExchange, InMemoryBus, ManualClock

    async def scenario() -> None:
        clock.advance_to(1_000)
        await bus.publish(_tick("42000"))
        await exchange.place(_market_order(qty="0.5"))

    asyncio.run(scenario())

    assert [fill.price for fill in fills] == [Decimal("42000")]
```

A good test uses the public API only, survives a refactor, and makes one logical assertion. Its name
says what happens, not how.

Rules for this repo (ADR-0022):

- **Never sleep.** Move time with `ManualClock.advance_to(...)`.
- **Use `Decimal` for money.** A float in a price or quantity assertion is a bug in the test.
- **Send duplicate events.** The bus delivers at least once. A behavior that handles events is not
  green until it survives a repeated one.
- **Use `hypothesis` for invariants.** ADR-0022 lists them.
- **Use `pytest.mark.parametrize`** instead of near-identical tests.

## Bad tests

**Tied to the implementation.** Signs of this:

- It mocks our own classes, or patches module internals.
- It asserts on call counts or call order of internal methods.
- It imports `_private` names from `src`.
- It checks raw SQL, log lines or file bytes instead of the interface.

```python
# BAD: reaches into the store's connection
def test_checkpoint_writes_a_row(store: SQLiteStore) -> None:
    store.checkpoint(order, ts_ns=1_000)
    assert store._conn.execute("SELECT state FROM orders").fetchone()


# GOOD: reads it back through the interface
def test_checkpointed_order_round_trips(store: SQLiteStore) -> None:
    store.checkpoint(order, ts_ns=1_000)
    loaded = store.get_order(order.cloid)
    assert loaded is not None
    assert loaded.state is OrderState.SUBMITTED
```

**Tautological.** The expected value repeats the code's own formula, so the test can never fail.

```python
# BAD: the same formula as the code
assert fill_fee(price=price, quantity=qty, maker=False, spec=spec) == price * qty * spec.taker_fee

# GOOD: 0.045% of a 25,000 notional, worked out by hand
fee = fill_fee(price=Decimal("50000"), quantity=Decimal("0.5"), maker=False, spec=spec)
assert fee == Decimal("11.25")
```

The same rule holds for `hypothesis`. Assert an invariant, such as "a duplicate fill changes
nothing". Never compare against a copy of the function.
