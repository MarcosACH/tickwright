# ADR Format

ADRs live in `docs/adr/` and use sequential numbering: `0001-slug.md`, `0002-slug.md`, etc.

Create the `docs/adr/` directory lazily: only when the first ADR is needed.

## Template

```md
# {Short title of the decision}

{1-3 sentences: what's the context, what did we decide, and why.}
```

That's it. An ADR can be a single paragraph. The value is in recording *that* a decision was made and *why*, not in filling out sections.

## Optional sections

Only include these when they add genuine value. Most ADRs won't need them.

- **Considered Options**: only when the rejected alternatives are worth remembering
- **Consequences**: only when non-obvious downstream effects need to be called out

## When a decision changes

The code says _what_ the app does, and stays the source of truth for it. An ADR adds _why_. When the code moves on from an ADR, never rewrite or delete the ADR. Append an amendment block to the section it changes. Follow "Writing an amendment" in `docs/agents/adr-reading.md`.

## Numbering

Scan `docs/adr/` for the highest existing number and increment by one.

## When to offer an ADR

All three of these must be true:

1. **Hard to reverse**: the cost of changing your mind later is meaningful
2. **Surprising without context**: a future reader will look at the code and wonder "why on earth did they do it this way?"
3. **The result of a real trade-off**: there were genuine alternatives and you picked one for specific reasons

If a decision is easy to reverse, skip it: you'll just reverse it. If it's not surprising, nobody will wonder why. If there was no real alternative, there's nothing to record beyond "we did the obvious thing."

### What qualifies

- **Architectural shape.** "The whole pipeline runs in one `asyncio` process. The bus is a transport, not a topology." (ADR-0001)
- **Integration patterns between contexts.** "The bus is pub/sub only. Queries are direct method calls on a Protocol." (ADR-0004)
- **Technology choices that carry lock-in.** Database, message bus, exchange SDK, deployment target. Not every library: just the ones that would take a quarter to swap out.
- **Boundary and scope decisions.** "One process trades one account." (ADR-0038) The explicit no-s are as valuable as the yes-s.
- **Deliberate deviations from the obvious path.** "We're using manual SQL instead of an ORM because X." Anything where a reasonable reader would assume the opposite. These stop the next engineer from "fixing" something that was deliberate.
- **Constraints not visible in the code.** "Hyperliquid gives each address 10,000 requests, plus 1 per USDC traded." (ADR-0044)
- **Rejected alternatives when the rejection is non-obvious.** If you considered Kafka exactly-once transactions and picked at-least-once delivery for subtle reasons (ADR-0002), record it; otherwise someone will suggest them again in six months.
