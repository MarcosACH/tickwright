---
name: codebase-design
description: Shared vocabulary for designing deep modules. Use when the user wants to design or improve a module's interface, find deepening opportunities, decide where a seam goes, make code more testable or AI-navigable, or when another skill needs the deep-module vocabulary.
---

# Codebase design

Design **deep modules**: a lot of behaviour behind a small interface, placed at a clean seam, testable through that interface. Use this language and these principles wherever code is being designed or restructured. The aim is payoff for callers, locality for maintainers, and testability for everyone.

## Glossary

Use these terms exactly: don't substitute "component," "service," "API," or "boundary." Consistent language is the whole point.

**Module**: anything with an interface and an implementation. Deliberately scale-agnostic: a function, class, package, or tier-spanning slice. _Avoid_: unit, component, service.

**Interface**: everything a caller must know to use the module correctly. That includes the type signature, but also invariants, ordering constraints, error modes, required configuration, and performance characteristics. _Avoid_: API, signature (too narrow, they refer only to the type-level surface).

**Implementation**: what's inside a module, its body of code. Distinct from **Adapter**. A thing can be a small adapter with a large implementation (a Postgres repo). It can also be a large adapter with a small implementation (an in-memory fake). Reach for "adapter" when the seam is the topic. Reach for "implementation" otherwise.

**Depth**: payoff at the interface. The amount of behaviour a caller (or test) can exercise per unit of interface they have to learn. A module is **deep** when a large amount of behaviour sits behind a small interface. It is **shallow** when the interface is nearly as complex as the implementation.

**Seam** _(Michael Feathers)_: a place where you can alter behaviour without editing in that place. It is the *location* at which a module's interface lives. Where to put the seam is its own design decision, distinct from what goes behind it. _Avoid_: boundary (overloaded with DDD's bounded context).

**Adapter**: a concrete thing that satisfies an interface at a seam. Describes *role* (what slot it fills), not substance (what's inside).

**Payoff**: what callers get from depth. More capability per unit of interface they learn. One implementation pays back across N call sites and M tests.

**Locality**: what maintainers get from depth. Change, bugs, knowledge, and verification concentrate in one place rather than spreading across callers. Fix once, fixed everywhere.

## Deep vs shallow

**Deep module** = small interface + a lot of behaviour:

```
┌─────────────────────┐
│   Small Interface   │  ← Few methods, simple params
├─────────────────────┤
│                     │
│  Deep Implementation│  ← Complex logic hidden
│                     │
└─────────────────────┘
```

**Shallow module** = large interface + little behaviour (avoid):

```
┌─────────────────────────────────┐
│       Large Interface           │  ← Many methods, complex params
├─────────────────────────────────┤
│  Thin Implementation            │  ← Just passes through
└─────────────────────────────────┘
```

When designing an interface, ask:

- Can I reduce the number of methods?
- Can I simplify the parameters?
- Can I hide more complexity inside?

## Principles

- **Depth is a property of the interface, not the implementation.** A deep module can be internally composed of small, mockable, swappable parts. They just aren't part of the interface. A module can have **internal seams** (private to its implementation, used by its own tests) as well as the **external seam** at its interface.
- **The deletion test.** Imagine deleting the module. If complexity vanishes, it was a pass-through. If complexity reappears across N callers, it was earning its keep.
- **The interface is the test surface.** Callers and tests cross the same seam. If you want to test *past* the interface, the module is probably the wrong shape.
- **One adapter means a hypothetical seam. Two adapters means a real one.** Don't introduce a seam unless something actually varies across it.

## Designing for testability

Good interfaces make testing natural:

1. **Accept dependencies, don't create them.**

   ```python
   # Testable: any Clock works (LiveClock in production, ManualClock in tests)
   class Reconciler:
       def __init__(self, *, exchange: Exchange, clock: Clock) -> None: ...


   # Hard to test: concrete types, no seam to swap
   class Reconciler:
       def __init__(self) -> None:
           self._exchange = HyperliquidExchange()
           self._clock = LiveClock()
   ```

   Accept them as Protocols. This is how ADR-0005 works. Engine code never calls `time.time()` or `asyncio.sleep` directly. The injected `Clock` owns all time, so tests advance a `ManualClock` instead of sleeping.

2. **Return results, don't produce side effects.**

   ```python
   # Testable: assert on the return value
   def size_order(signal: Signal, tick: MarketTick) -> Decimal: ...


   # Hard to test: build mutable state, then read it back
   def apply_sizing(signal: Signal, tick: MarketTick, order: MutableOrder) -> None:
       order.quantity = ...
   ```

3. **Small surface area.** Fewer methods = fewer tests needed. Fewer params = simpler test setup.

   - Fewer Protocol methods = fewer fake methods to write.
   - Keyword-only params (`def __init__(self, *, ...)`) make test setup explain itself.
   - Prefer one Protocol per role (`Clock`, `Exchange`, `Store`) over one that does everything.

4. **Use owned types, not primitives.** Use `NewType` for identities and frozen dataclasses for values. Then mypy catches a mix-up, and validation has one home.

   ```python
   # Any str passes, so a symbol can be sent as a cloid
   def get_order(cloid: str) -> Order: ...


   # A mix-up is a type error
   Cloid = NewType("Cloid", str)


   def get_order(cloid: Cloid) -> Order: ...
   ```

   Events are frozen dataclasses (ADR-0025). Money is `Decimal`, never `float` (ADR-0029). Use `Literal` or `Enum` for closed sets such as order side, not a bare `str`.

## Relationships

- A **Module** has exactly one **Interface** (the surface it presents to callers and tests).
- **Depth** is a property of a **Module**, measured against its **Interface**.
- A **Seam** is where a **Module**'s **Interface** lives.
- An **Adapter** sits at a **Seam** and satisfies the **Interface**.
- **Depth** produces **Payoff** for callers and **Locality** for maintainers.

## Rejected framings

- **Depth as ratio of implementation-lines to interface-lines** (Ousterhout): rewards padding the implementation. We use depth-as-payoff instead.
- **"Interface" as a Python `Protocol` or a class's public methods**: too narrow. Interface here includes every fact a caller must know.
- **"Boundary"**: overloaded with DDD's bounded context. Say **seam** or **interface**.

## Going deeper

- **Deepening a cluster given its dependencies**, see [DEEPENING.md](DEEPENING.md): dependency categories, seam discipline, and replace-don't-layer testing.
- **Exploring alternative interfaces**, see [DESIGN-IT-TWICE.md](DESIGN-IT-TWICE.md). Spin up parallel sub-agents to design the interface several radically different ways. Then compare on depth, locality, and seam placement.

This skill is adapted from `codebase-design` in `mattpocock/skills`. Its MIT notice is in [LICENSE](LICENSE).
