# CONTEXT.md Format

## Structure

```md
# {Context Name}

{One or two sentence description of what this context is and why it exists.}

## Language

**Order**:
{A one or two sentence description of the term}
_Avoid_: Trade, transaction

**Signal**:
An event a **Strategy** emits to express the intent to place or cancel an **Order**.
_Avoid_: Order request, command

**Operator**:
The person who runs the **Engine** process.
_Avoid_: User, admin
```

## Rules

- **Be opinionated.** When multiple words exist for the same concept, pick the best one and list the others under `_Avoid_`.
- **Keep definitions tight.** One or two sentences max. Define what it IS, not what it does.
- **Bold other glossary terms inside a definition.** When a definition mentions another term, write it as `**Order**`, and let the sentence around it say how the two relate.
- **Only include terms specific to this project's context.** General programming concepts (timeouts, error types, utility patterns) don't belong even if the project uses them extensively. Before adding a term, ask: is this a concept unique to this context, or a general programming concept? Only the former belongs.
- **Group terms under subheadings** when natural clusters emerge. If all terms belong to a single cohesive area, a flat list is fine.

## Single vs multi-context repos

**Single context (most repos):** One `CONTEXT.md` at the repo root.

**Multiple contexts:** A `CONTEXT-MAP.md` at the repo root lists the contexts, where they live, and how they relate to each other:

```md
# Context Map

## Contexts

- [Market data](./src/market_data/CONTEXT.md): reads the venue feed and publishes ticks
- [Execution](./src/execution/CONTEXT.md): places orders and tracks them to a final state
- [Accounting](./src/accounting/CONTEXT.md): keeps positions, fees and cash

## Relationships

- **Market data → Execution**: Market data emits `MarketTick` events; Execution consumes them to fill paper orders
- **Execution → Accounting**: Execution emits `OrderFilled` events; Accounting consumes them to update positions
- **Execution ↔ Accounting**: Shared types for `Side` and `InstrumentSpec`
```

The skill infers which structure applies:

- If `CONTEXT-MAP.md` exists, read it to find contexts
- If only a root `CONTEXT.md` exists, single context
- If neither exists, create a root `CONTEXT.md` lazily when the first term is resolved

When multiple contexts exist, infer which one the current topic relates to. If unclear, ask.
