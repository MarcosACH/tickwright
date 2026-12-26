# Deepening

How to deepen a cluster of shallow modules safely, given its dependencies. Assumes the vocabulary in [SKILL.md](SKILL.md): **module**, **interface**, **seam**, **adapter**.

## Dependency categories

When assessing a candidate for deepening, classify its dependencies. The category determines how the deepened module is tested across its seam.

### 1. In-process

Pure computation, in-memory state, no I/O. Always deepenable: merge the modules and test through the new interface directly. No adapter needed.

### 2. Local-substitutable

Dependencies that have local test stand-ins:

- In-process SQLite for Postgres. SQLite is also this repo's default durable store (ADR-0019), so the stand-in runs in production too.
- pytest's `tmp_path` for the filesystem.
- The `postgres` service in `docker-compose.yml` for a throwaway real Postgres. Tests reach it through `STORE_POSTGRES_DSN` ([Test tiers](../../../CONTRIBUTING.md#test-tiers)).

Deepenable if the stand-in exists. The deepened module is tested with the stand-in running in the test suite. The seam is internal, with no port at the module's external interface.

### 3. Remote but owned (ports & adapters)

Your own services across a network boundary (here, the Kafka broker). Define a **port** (interface) at the seam. The deep module owns the logic. The transport is injected as an **adapter**. Tests use an in-memory adapter (`InMemoryBus`). The networked adapter is `KafkaBus`.

Recommendation shape: *"Define a port at the seam. Implement a Kafka adapter for the network and an in-memory adapter for testing. The logic then sits in one deep module even though it's deployed across a network."*

### 4. True external (mock)

Third-party services you don't control (here, Hyperliquid or other venue). The deepened module takes the external dependency as an injected port. Tests provide a mock adapter.

## Seam discipline

- **One adapter means a hypothetical seam. Two adapters means a real one.** Don't introduce a port unless at least two adapters are justified (typically production + test). A single-adapter seam is just indirection.
- **Internal seams vs external seams.** A deep module can have internal seams (private to its implementation, used by its own tests) as well as the external seam at its interface. Don't expose internal seams through the interface just because tests use them.

## Testing strategy: replace, don't layer

- Old unit tests on shallow modules become waste once tests at the deepened module's interface exist. Delete them.
- Write new tests at the deepened module's interface. The **interface is the test surface**.
- Tests assert on observable outcomes through the interface, not internal state.
- Tests should survive internal refactors, since they describe behaviour, not implementation. If a test has to change when the implementation changes, it's testing past the interface.
