# When to Mock

Mock at **system boundaries** only:

- External APIs (Hyperliquid HTTP and WebSocket)
- The Kafka client
- Databases (sometimes - prefer `SQLiteStore`)
- Time/randomness (inject `ManualClock` and a seeded `random.Random`)
- File system (sometimes - prefer `tmp_path`)

Don't mock:

- Your own classes/modules
- Internal collaborators
- Anything you control

## Designing for Mockability

At system boundaries, design interfaces that are easy to mock:

**1. Use dependency injection**

Pass external dependencies in rather than creating them internally:

```python
# Easy to mock
async def fetch_fills(url: str, user: str, *, post: PostJson) -> object:
    return await post(url, {"type": "userFills", "user": user})


# Hard to mock
async def fetch_fills(url: str, user: str) -> object:
    return await transport.post_json(url, {"type": "userFills", "user": user})
```

**2. Prefer SDK-style interfaces over generic fetchers**

Create specific functions for each external operation instead of one generic function with conditional logic. `VenueClient` is a made-up name, not a class in this repo:

```python
# GOOD: Each function is independently mockable
class VenueClient(Protocol):
    async def get_open_orders(self, user: str) -> object: ...
    async def get_fills(self, user: str) -> object: ...
    async def place(self, order: Order) -> object: ...


# BAD: Mocking requires conditional logic inside the mock
class VenueClient(Protocol):
    async def fetch(self, endpoint: str, payload: dict[str, object]) -> object: ...
```

The SDK approach means:
- Each mock returns one specific shape
- No conditional logic in test setup
- Easier to see which endpoints a test exercises
- Type safety per endpoint

Exception: the Hyperliquid adapter fakes the single `post` function, so signing and parsing run for real. Use `FakeExchangeApi`.
