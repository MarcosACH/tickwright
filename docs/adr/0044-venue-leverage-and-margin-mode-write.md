# Applying leverage & margin mode to the venue: one boot-time push, a refusal on held disagreement, and a config that never fights the operator

_Accepted via the D11 grilling session on decision ticket [#141](https://github.com/MarcosACH/tickwright/issues/141), part of the trade-economics map [#107](https://github.com/MarcosACH/tickwright/issues/107). Discharges the venue-write question **ADR-0040 §5** deferred ("the engine does not set leverage or mode on the venue as part of this surface … captured as a separate decision ticket") — and **amends ADR-0040 §5 twice**: the config block moves out of `PaperExchangeConfig`, and its claim that a leverage disagreement surfaces through `margin_used` is corrected (it is blind for isolated positions — and, per §10's #142 amendment, for any position held across the drift). **Extends ADR-0024** (startup step 4 gains the connect half its prose already promises) and **declares on the `Exchange` Protocol the `start()` ADR-0014 already assigns it**. Grounded in the `updateLeverage` surface captured verbatim by R3 ([#110](https://github.com/MarcosACH/tickwright/issues/110)). **Amended by [ADR-0046](./0046-account-abstraction-mode-and-account-grain-sources.md) §3**: an account-abstraction-mode gate runs **before** this ADR's push inside the same step 4, and nothing here executes until it passes — a wrong mode invalidates the margin model this ADR's checks reason from, so reporting leverage disagreements computed against it would be noise on top of an error._

ADR-0040 made the per-symbol leverage and margin mode the single source of truth for the margin
model on both paths, then stopped at the boundary: nothing pushed that truth to the venue, so a
live run computed margin, liquidation price and effective leverage from config while the venue
traded on whatever the operator had last set in its UI. That gap is not a reporting nicety — venue
leverage decides the collateral actually locked and the price at which a real position is actually
liquidated. This ADR fixes when the engine writes leverage and mode to the venue, what it does when
the two disagree, and which of the venue's account-management actions it declines to own.

## 1. One push, at boot, and never again

**`HyperliquidExchange` aligns the venue to config exactly once, during startup.** After that the
venue is left alone: a divergence is *alerted* (§10), never re-pushed.

Config wins at boot; the venue wins in-flight. The alternatives both fail on a specific case:

- **Never pushing** and letting the venue win everywhere would make config-authority (ADR-0040 §5)
  a fiction on live and leave the operator maintaining the same numbers in two places, with the
  model silently reporting whichever it was told.
- **Re-pushing on drift** each reconcile — continuous convergence — is the option that looks most
  principled and is the most dangerous. An operator who lowers leverage in the venue UI to de-risk
  a live position would have that change silently reverted within one reconcile cycle. The engine
  must not out-argue a human at the venue. It also spends the wrong budget: the venue's
  address-based rate limit starts at **10 000 requests and accrues at 1 per USDC traded**, so an
  unconditional per-cadence write would consume a low-volume account's lifetime allowance on
  bookkeeping. Verbatim from the venue's rate-limits page, §"Address-based limits" —
  https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/rate-limits-and-user-limits —
  *"Each address starts with an initial buffer of 10000 requests"*, *"The rate limiting logic allows
  1 request per 1 USDC traded cumulatively since address inception"*, and — the half that decides
  what counts against it — *"Note that this rate limit only applies to actions, not info requests."*
  Cited directly rather than through R3's note
  ([#110](https://github.com/MarcosACH/tickwright/issues/110)), which captured the
  margin/liquidation/mark surface and no rate-limit facts at all. The argument does not turn on the
  numbers anyway: the operator-authority reason stands alone, and a *cheaper* write budget would not
  make silently reverting a human's de-risking edit acceptable.
- **Pushing lazily before the first order** on a symbol would move a signed on-chain write onto the
  order path and leave reported margin wrong for any configured-but-not-yet-traded symbol.

Boot is the one moment the engine legitimately owns the account's configuration: nothing of ours is
in flight, the barrier (ADR-0024 step 5) has not yet let an order out, and the operator has just
started the process with the config in front of them.

## 2. The config moves out of the paper adapter: `AppConfig.leverage`

ADR-0040 §5 placed the per-symbol block in `PaperExchangeConfig`. That cannot stand, for a reason
independent of this ADR's push: the component that *consumes* it — `PortfolioProjection`
(ADR-0035, `engine`) — is venue-agnostic and needs it on **both** paths, and no live run may read
`config.paper`. ADR-0042 §1 already litigated that precise hazard for genesis collateral: a
`TICKWRIGHT_PAPER__*` variable must never govern a live run.

So the block becomes a **venue-agnostic top-level `AppConfig.leverage: dict[str, LeverageSpec]`** —
a peer of `strategies` and `engine`, not of the per-adapter configs. `LeverageSpec` is a frozen
`domain` value carrying the pair the venue action itself carries:

```python
@dataclass(frozen=True, slots=True, kw_only=True)
class LeverageSpec:
    mode: Literal["cross", "isolated"] = "isolated"
    leverage: int = 1
```

Mode and leverage are **one value, not two maps**, because `updateLeverage {asset, isCross,
leverage}` sets both in a single signed action: splitting them in config would invent a state
(mode set, leverage unset) the venue has no way to express. Defaults stay ADR-0040 §5's safest
pair — `1x` isolated — so an absent entry is a complete, conservative specification rather than a
hole.

**Naming.** `leverage` / `LeverageSpec`, not `margin` / `MarginSpec`, because `CONTEXT.md` already
binds **Margin** to the *reported collateral a position ties up* — an output of this surface,
**computed in both modes**: off the nominal leverage on a cross position (`notional / leverage`),
off the ingested collateral on an isolated one (`isolated_collateral + unrealized_pnl`). (This read
"a computed Tier-2 output" originally; ADR-0045 §9.5 replaced it with a computed/**ingested** split,
and [#142](https://github.com/MarcosACH/tickwright/issues/142) collapsed that split again — isolated
`margin_used` is recomputed each read exactly like cross — so the original gloss was right, and
§9.5's defect 5 is withdrawn there.) Naming an operator input with the word the glossary gives to a
reported output would be exactly the collision the glossary exists to prevent. The glossary's term
for what this block holds is **Leverage & Margin mode**, and the field takes its head noun.

**The composition root resolves the map before injecting it.** `AppConfig.leverage` is *sparse* —
it carries only the symbols the operator wrote — while §3's scope is every symbol the configured
strategies declare. So the root reads it once and resolves the two into a **complete**
`dict[str, LeverageSpec]` covering exactly the strategy-traded set, filling the `1x`/`isolated`
default for each symbol without an entry, then injects **that resolved map** into both consumers:
the `PortfolioProjection` (the model, both paths) and the `Exchange` (the push and the bounds check,
§7/§9).

Resolving here rather than in either consumer is load-bearing twice over. It keeps the model and the
venue reading the same numbers by construction — the two consumers cannot disagree about what an
unconfigured symbol means, which is the disagreement §3 exists to rule out. And it is the only
place both inputs are in scope: `strategies` and `leverage` are peer `AppConfig` fields, while an
`Exchange` knows nothing of strategies. The two symbol sets an adapter *does* hold are both the
wrong ones, and §3 rejects each for its own reason: `HyperliquidConfig.symbols` is the feed
subscription list, which can legitimately carry context symbols no strategy places against, and
`PaperExchangeConfig.instrument_specs` is paper's instrument *universe* — the `meta.universe`
analogue, config-sourced because the paper venue has no meta endpoint (ADR-0031) — which §9 reads
for `max_leverage` and which says nothing about what is traded. The adapter therefore iterates a
map it needs no strategy knowledge to interpret, which is also why this sync does not thicken it
(ADR-0015).

## 3. Scope: every strategy-traded symbol, including the ones nobody configured

The push covers **every symbol the configured strategies declare** — its `AppConfig.leverage` entry
where present, the `1x`/`isolated` default where absent.

Two scopes were rejected on sight. The venue's `meta.universe` (which `HyperliquidUniverse` holds
in full) is ~200 perps — 200 signed writes per boot for an engine that trades three of them. And
the feed's subscription list can legitimately include symbols carried for context that no strategy
places against. What the process can place orders on is what the strategies declare, and that is
the set whose leverage must be true.

The live question is the **strategy-traded symbol with no config entry**, and it is settled by which
way the two failures point:

- **Not pushing it** leaves the model computing at `1x`/isolated while the venue may sit at 20x
  cross. The report then shows full-notional margin and a distant liquidation price for a position
  that is in fact 20x leveraged — it **understates** real risk, the dangerous direction, caught only
  after the fact by a divergence alert.
- **Pushing the default to it** resets the venue to the pair ADR-0040 §5 chose *because* it is the
  safest, and the model matches reality. The surprise is a de-risking one.

Pushing the default also gives the divergence signal a clean meaning: after boot, any disagreement
is real drift, never a config gap.

**An entry for a symbol no configured strategy trades is rejected at startup**, with the offending
keys named — as an `AppConfig` cross-field validator over `strategies` × `leverage`, the shape
`config.py` already uses to validate `hyperliquid.symbols` against the selected feed, and
ADR-0042 §1 to demand genesis collateral when the exchange is paper. It fires at config load,
before any component is built, so §2's resolution never meets a dead entry and neither path reaches
`start()` carrying one. It is config that cannot take effect — nearly always a typo'd symbol — and
`AppConfig`'s existing `extra="forbid"` already establishes that silently-ignored configuration is
treated here as a bug, not a convenience.

## 4. One read splits the push three ways

Startup performs **one unsigned `clearinghouseState` read**, then treats each strategy-traded symbol
by what that read says:

| Venue state | Action |
|---|---|
| Open position, `leverage.{type, value}` equals config | **skip** — no write at all |
| **No** open position | **write** unconditionally |
| Open position, disagrees with config | **refuse to start** (§5) |

The split follows the only line that matters: **the risky symbols are exactly the ones holding a
position**, and `clearinghouseState.assetPositions` reports leverage for exactly those. A symbol
with no position has nothing to re-margin and nothing to reject on position grounds, so a blind
write is safe and needs no prior knowledge of its stored setting.

This deliberately avoids `activeAssetData` (`{type, user, coin}` → `leverage.{type, value, rawUsd}`),
the one endpoint that reports the setting for a position-less symbol. It would permit a fully
idempotent push, but it costs one info read per symbol instead of one per boot, and **its behaviour
for a symbol with no open position is not documented** — the design would rest on an unverified
premise to save writes that are already free of the address budget's meaningful cost — one boot's
worth of writes against §1's cited 10 000-request buffer. It stays a named option, reachable if the
blind write ever proves noisy. (Note the trade is not reads-for-writes at par: by §1's citation the
reads it would add cost nothing against that budget, so what the option actually buys is
idempotency, and what it costs is resting the design on an undocumented premise.)

**([#142](https://github.com/MarcosACH/tickwright/issues/142) verified the premise; the extension
point is now unblocked, and the decision to defer it is a cost trade rather than an unknown.**
Queried against a **flat** BTC on testnet, `activeAssetData` returned
`leverage: {type: "cross", value: 20}` — plus `rawUsd` when the symbol is isolated —
alongside `maxTradeSzs`, `availableToTrade` and `markPx`. It **does** report the setting with no
open position.

Two facts sharpen the trade this section declined. In its favour, confirming the note above against
the body's own "one info read per symbol" framing: `activeAssetData` is an **unsigned info
request**, so by §1's *actions-not-info* citation its price against the address budget is **zero**.
Against it: the pinned SDK's `Info` exposes **no `active_asset_data` method**, so it needs a raw
`Info.post("/info", …)`, where `Exchange.update_leverage(leverage, name, is_cross)` exists as a
typed call.

Nothing here reverses the decision — the blind write remains correct and simpler. But the idempotent
push is now a real option, and it is the natural home for the `EXCHANGE_LEVERAGE_UNCHANGED` event
§6's correction leaves without a source. The note above no longer prices it correctly: the
"undocumented premise" it charges the option for is **retired**, leaving the raw `Info.post` as the
whole of what the option costs.**)**

**The blind write is therefore only as fresh as that one read, and the gap is accepted rather than
closed.** §5's "never write for a held symbol" holds against the venue state the read returned, not
the state at the instant of the write. Two actors can open a position inside it, and the ordinary
one is **ours**. The barrier has not cleared and the feed starts last (ADR-0024), so this process
cannot *place* an order in the window — but that is not the same as no order *filling*: ADR-0024's
graceful stop **deliberately leaves resting `LIVE` orders on the venue**, to be re-adopted by
`cloid` on restart, so a limit order from the previous run sits on the book throughout step 4 and
can fill at any moment. That is not an anomaly; it is the supported, expected state after a clean
restart, and it is the likeliest way a symbol the read saw flat is held by the time we write to it.
The second actor is **foreign flow** — a manual venue-UI trade or a second process on the same
account (ADR-0038) — rarer, and already an ADR-0038 alerting condition rather than a supported mode.

The gap is accepted on two grounds that hold for **either** actor: the window is one startup step
wide, and **no amount of re-reading closes it** — `updateLeverage` offers no compare-and-set, so any
read-then-write stays racy, and a per-symbol re-check would buy a merely smaller window at exactly
the per-symbol cost the paragraph above just declined to pay. The residual risk is narrow and
stated: a position opened during those seconds — most likely by our own resting order filling — is
re-margined at boot instead of refused, in the one case §5 exists for (config and venue disagreeing
on that symbol; where they agree the write is a no-op either way). If
[#142](https://github.com/MarcosACH/tickwright/issues/142) finds the venue *rejects* a change on a
held position, the race closes on its own — the write fails and §6's taxonomy faults the boot,
which is the right outcome anyway.

**(Answered by [#142](https://github.com/MarcosACH/tickwright/issues/142) in three branches — and
the residual risk closes on a different one than this sentence expected.** A **leverage change** on
a held position is *accepted*, not rejected, so the route hoped for here does not open. What closes
the risk is the stronger fact §5's correction records: the accepted change **never re-margins** the
position. The re-margining this paragraph accepts as residual risk is not something the venue will
do — it governs future opens only. The two branches that *are* refusals narrow the window further,
and both fault the boot through §6 exactly as this sentence anticipated: a **mode switch** on a held
position is always rejected, and a **decrease** succeeds only when the locked collateral allows. So
the accepted read→write race is real but unreachable in its stated failure mode.**)**

**Whether a no-op `updateLeverage` succeeds or errors is undocumented** across the venue's own docs
and every SDK surface examined. The skip above removes the question for held symbols, but a
position-less symbol may well already carry the configured setting, so the failure taxonomy (§6)
must treat a no-change error as success. [#142](https://github.com/MarcosACH/tickwright/issues/142)
confirms the real response shape so that tolerance can be narrowed from "looks like no change" to
an exact match.

**(Answered by [#142](https://github.com/MarcosACH/tickwright/issues/142) — and the tolerance is
*removed*, not narrowed. Both sentences above are superseded; the rule to implement is §6's.** A
no-op returns the **identical** `{"status": "ok", "response": {"type": "default"}}` envelope as a
real change, so there is no "no-change error" for the taxonomy to treat as success and nothing to
tolerate: §6's split is the exact `ok` ⇒ success / `err` ⇒ fault, with no fuzzy match at any point.
The corollary is that the **write cannot distinguish a no-op from a change at all** — which is what
leaves `EXCHANGE_LEVERAGE_UNCHANGED` without a source unless the `activeAssetData` pre-read above is
taken (§6's correction).**)**

## 5. A held disagreement refuses to start — the venue twin of `StoreAccountMismatch`

**The engine never writes leverage or mode for a symbol that currently holds an open position.** If
config and venue disagree there, startup raises **`VenueLeverageMismatch`** — an
`InvariantViolation`, ADR-0014's second error class (fail-fast → `FAULTED` → the process exits),
named beside `StoreAccountMismatch` rather than folded into it because the two answer different
questions and the operator resolves them in different places — naming **every** disagreeing symbol
with both pairs, and the process faults before any order can be placed.

This is the same shape ADR-0042 §3 / ADR-0043 §8 already established for the durable store: when
declared config contradicts authoritative external state, **refuse rather than guess which side
wins**, and report every disagreement at once rather than one per restart. The store check answers
"is this my ledger?"; this one answers "is this the account I am modelling?".

Pushing instead was rejected on the venue's own words. Its documentation states that *"the leverage
of an existing position can be increased without closing the position. Leverage is only checked upon
opening a position."* (Verbatim from the [margining
page](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/margining), §"Initial Margin and
Leverage", cited directly rather than through R3's note
([#110](https://github.com/MarcosACH/tickwright/issues/110)) — that note captured the
`updateLeverage` *action shape*, not the leverage-change semantics this section turns on.) If
leverage is checked only at open, then changing it afterwards plausibly governs only future opens,
leaving the live position's actual locked margin as it was — so the push would not make the model
true anyway. And if the venue *does* recompute an open position's margin, the push has silently
re-margined a live position at boot. Both readings argue against writing; the refusal is correct
under either, which is why this ADR does not wait on
[#142](https://github.com/MarcosACH/tickwright/issues/142) to resolve which holds. The venue's
behaviour for a **leverage decrease** or a **mode switch** on a held position is likewise
undocumented — and irrelevant here, because we never attempt one.

**([#142](https://github.com/MarcosACH/tickwright/issues/142) resolved which reading holds: the
first, and the refusal is vindicated on the stronger of the two grounds.** Measured on a held
isolated position, `updateLeverage` at 5x → 10x → 3x left `rawUsd` at `−83.731933` and
`liquidationPx` at `42395.915443038` — **both unchanged**, and both **mark-invariant**, which is
what makes them the evidence here rather than merely consistent with it. `marginUsed` read
`45.858067` across the sequence and is *not* mark-invariant (§10's correction: it is
`isolated_collateral + unrealized_pnl`); against that sequence's locked collateral of `45.898067`
the reading implies a mark of 64795, one $1 BTC quantum above the `45.856067` recorded at mark
64794 in §8 and ADR-0041 §4.1 — the same position at a different instant, not a different margin.
A leverage change after open does **not** re-margin the live position; it governs future opens
only, exactly as *"leverage is only checked upon opening a position"* reads on its face. So a boot
push would not have made the model true, which is this paragraph's first reading.

The two behaviours called "undocumented and irrelevant here" were measured too, and they narrow
§4's accepted read→write race further than this ADR assumed:

- **mode switch on a held position: always rejected** — `"Cannot switch leverage type with open position."`
- **leverage decrease on a held position: conditionally allowed** — 10x → 3x succeeded; 3x → 1x was rejected for insufficient isolated margin
- **leverage increase on a held position: allowed**, as the venue documents

Combined with the no-re-margin result, **every branch of the race is safe**: a write that lands on a
position opened inside the window either succeeds without touching the position's margin, or fails
with a classifiable `err` that §6 faults on. The blind write **cannot silently re-margin a live
position** — the outcome §4 accepts as a residual risk is, on this venue, unreachable. The
uncertainty is removed rather than tolerated.**)**

The gate is quiet in normal operation: after a clean restart config and venue agree by construction
(this engine pushed them into agreement at the previous boot), so it fires only when config changed
while a position was open, or someone hand-edited the venue. Both are moments where stopping is the
service. The operator resolves it by closing the position or by matching config to the venue —
never by the engine picking one.

## 6. Failure policy: ADR-0024's barrier budget, reused

A failed push is **retried with backoff under the existing `startup_reconciliation_timeout`
budget, then `FAULTED` → non-zero exit → supervisor restart.**

The adapter's order-path failure vocabulary (`EXCHANGE_REQUEST_FAILED` for an `OSError`,
`EXCHANGE_ACTION_REJECTED` for a 200-OK `err` envelope) does not transfer: those name a fact and
step back because **reconciliation heals** what was ambiguous. Nothing heals a leverage push. But
it needs no policy of its own either — it runs in the same boot window as the startup barrier and
faces the same transient-blip reality, and ADR-0043 §6 already set the precedent of extending that
budget to a new boot-time venue read rather than minting a second timeout. A boot-time blip
resolves and we proceed; a sustained failure exits into the supervisor's backoff instead of
crash-looping.

Within that: a **no-change `err`** counts as success and emits
**`EXCHANGE_LEVERAGE_UNCHANGED`** (`exchange.leverage_unchanged`, joining ADR-0020's named-event
catalog beside the adapter's two existing write-path events), not a failure (§4); a
**rate-limit** rejection is transient and retried; anything else consumes the budget and faults.
Clearing startup with a venue we failed to align is not an available outcome — that is the state
the step exists to prevent.

**(Corrected by [#142](https://github.com/MarcosACH/tickwright/issues/142) — the tolerance is not
narrowed, it is removed.** This paragraph was written against an undocumented response shape and
hedged accordingly. Measured against the venue: a **no-op `updateLeverage` returns the identical
success envelope as a real change** — `{"status": "ok", "response": {"type": "default"}}`, verified
by pushing `cross/20x` onto a symbol already at `cross/20x`, and again for `isolated/1x`. **There is
no "no change" `err` at all.**

So the taxonomy is **exact**, with no fuzzy match to tolerate: `status == "ok"` ⇒ success;
`status == "err"` ⇒ classify and fault. And **`EXCHANGE_LEVERAGE_UNCHANGED` is unreachable from the
write** — the write cannot distinguish a no-op from a change. It must either be dropped, or
re-sourced from the pre-read now that §4's `activeAssetData` route is confirmed viable (see the §4
correction), where "already aligned" is knowable *before* writing. That choice belongs to whoever
implements §4's push.

The error envelope is `{"status": "err", "response": "<plain string>"}` — a **bare string**, and
returned as a **value, not raised**, so the adapter must inspect the envelope rather than rely on
exceptions. Three concrete strings observed, for this section's classification:

| observed `response` | cause | classify as |
|---|---|---|
| `"Invalid leverage value"` | leverage above `maxLeverage` | fault — a config bug §9 should already have caught |
| `"Isolated position does not have sufficient margin available to decrease leverage. To decrease leverage, add margin to the position."` | decrease on a held position with too little collateral | fault (§5's held-disagreement outcome) |
| `"Cannot switch leverage type with open position."` | mode switch on a held position | fault (§5's held-disagreement outcome) |

Note the venue enforces the leverage bound itself — but only on **live**, and only at the instant of
the write. That does not make §9's check redundant, and its reason is not earliness: **paper never
talks to the venue at all**, so without §9 it would accept an impossible leverage silently and
compute margin, liquidation price and effective leverage off it. §9's check runs in `start()` on
**both** paths, not at config load — `max_leverage` lives on the adapter-authored `InstrumentSpec`,
which is why it cannot be an `AppConfig` validator like §3's.**)**

**(Settled in [#180](https://github.com/MarcosACH/tickwright/issues/180)**, which implemented the
push and made the three choices the corrections above left open.

*`EXCHANGE_LEVERAGE_UNCHANGED` is re-sourced, not dropped* — emitted from the **skip** branch, per
symbol, which is the only place "already aligned" is knowable once the write cannot tell a no-op
from a change. Not from `activeAssetData`: §4's correction confirmed that route viable and this
slice still declined it, because the pre-read the push already makes for §5's held-disagreement
check answers the same question for the whole book in one request. There is deliberately **no**
counterpart naming a push that landed — the push runs once and never again, so the absence of this
name over a symbol in the book is what says the venue was moved.

*A rate limit is a transport failure, not an `err` to classify.* This section lists rate-limiting
under the envelope taxonomy, but the venue returns it as an HTTP error, so it arrives as the
`OSError` the retry branch already catches. The taxonomy is therefore exactly two-valued as the
correction states — `ok` ⇒ success, `err` ⇒ fault — and "a rate-limit rejection is transient and
retried" is satisfied one layer down.

*Two errors, not one.* `VenueLeverageMismatch` is §5's held disagreement — a fact the venue stated,
never retried. A call that never landed inside the budget is `VenueLeveragePushFailed` instead, on
the same line ADR-0046 §3 splits an unreadable mode from a refused one: nothing to compare, because
the venue never answered, and an operator sent to the venue UI would be fixing a leverage that may
already be right. The `err` envelope raises the same `VenueLeveragePushFailed` at once, quoting the
venue's sentence **unclassified** — all three strings tabled above are already the most actionable
thing anyone could say, and a taxonomy over them would be a second encoding of a venue fact, free to
fall behind the strings it matches on.**)**

**(A third spender since [#300](https://github.com/MarcosACH/tickwright/issues/300):** the
`userFundings` connect now runs at the end of the same `start()`, on the same deadline and under
the same `until_deadline` rule as the two guards. A refusal that outlives the budget is
`VenueSubscriptionUnreachable`. The decision and its reasons live in ADR-0024 step 4.**)**

## 7. The seam: `Exchange.start()`, at ADR-0024 step 4

The `Exchange` Protocol gains **`async def start(self) -> None`**, called by
`Engine._start_sequence` at step 4. `PaperExchange.start()` performs the §9 validation and no write;
`HyperliquidExchange.start()` validates, reads, and pushes. **This member is the *connect* half
only** — the adapter's long-lived half is `run()`, added by
[#226](https://github.com/MarcosACH/tickwright/issues/226) and explained at the end of this section.

This declares a method the architecture already assumed rather than inventing a seam. ADR-0014
names `Exchange` among the long-lived components with `async start()` / `async stop()`; the Protocol
simply never declared them. ADR-0024 step 4 already reads *"Connect the `Exchange` +
`ExecutionManager`"* while only the subscribe half exists in code. `stop()`, `state` and `health()`
stay undeclared until there is teardown to do — the adapter holds no persistent connection of its
own, posting per request.

**(`stop()` is now declared, on this section's own condition — the
[trade-economics module map](../module-maps/trade-economics-accounting-surface.md).** ADR-0037's
paper funding generator is a running `Clock`-driven task, which is teardown to do; the map gives it
one `exchange.stop` entry in the runner's `_teardown_steps`, ordered after `feed.stop` so the
generator stops before the bus drains. `state` and `health()` stay undeclared.
`HyperliquidExchange.stop()` is a no-op, the per-request posting rationale above being unchanged for
it.

**The teardown landed in [#174](https://github.com/MarcosACH/tickwright/issues/174)**, which is
where the generator arrived, with `PaperExchange` owning the task: `start()` spawned it and `stop()`
cancelled it and waited it out. The pair was declared one slice earlier
([#186](https://github.com/MarcosACH/tickwright/issues/186)) with nothing behind it, and the
lifecycle test landed with it predicted this exact arrival, asserting no task ran.

**[#226](https://github.com/MarcosACH/tickwright/issues/226) then moved the task off the adapter,
and `PaperExchange.stop()` is empty again — as this section originally had it.** An adapter that
owns a running task owns no way to *report* one that died: the loop's one failure mode is a ledger
write the store refuses, and killed by that it left the engine `RUNNING` and accruing nothing, with
the refusal reaching an operator only if something later asked for a stop. So the seam gained a
**third** member, `run()` — the supervised long-lived half, task-created inside the runner's
`TaskGroup` beside the feed, where a refusal aborts the group and faults the run *at* the refusal
(ADR-0024 containment). `start()` could not be it: this section's own step-4 call is awaited inline
and must return so the barrier can run at step 5.

That leaves the three verbs split by what each is for — `start()` connects and refuses (this
section), `run()` is the loop the engine supervises, `stop()` releases. Paper's `stop()` releasing
nothing is then the honest shape rather than a regression: an in-process venue holds no connection,
and the teardown this section wanted still happens — the runner cancels the supervised half in
`exchange.stop`'s slot, ahead of the bus drain, so the ordering claim above is unchanged. The
lifecycle test asserts **one** task while the supervised half runs, none surviving its cancellation,
and — the claim #226 added — **none at all** after `start()`. `HyperliquidExchange.run()` returns at
once, for the same reason its `stop()` is a no-op.**)**

**(Corrected by [#192](https://github.com/MarcosACH/tickwright/issues/192):** the live adapter now
holds a connection, the funding socket. `HyperliquidExchange.run()` ingests the venue's funding
payments for the whole run (ADR-0037). Its `stop()` closes that socket, so it is not a no-op.**)**

Doing it in `build_exchange` instead — which already runs `asyncio.run(fetch_instrument_specs(...))`
at composition, "the one read-once moment" — was rejected: it would put a **signed venue write** in
the composition root, and fire §5's refusal before `run_id` binding and observability init, unlike
its `StoreAccountMismatch` twin, which ADR-0043 §10 deliberately placed inside the sequence.

**Ordering, and why each end of it is load-bearing.** The store check stays first (step 2): it is
local, cheap, and can refuse before the engine has done work it would have to unwind. The venue
check and push land at step 4 — after the store is known to be ours, and **before** the step 5
barrier, so the barrier's own `clearinghouseState` read (ADR-0043 §6) observes an already-aligned
venue and the first reconcile cycle cannot manufacture a spurious divergence. Both refusals precede
the barrier, so neither can let an order out.

**That leaves two `clearinghouseState` reads one step apart, and they stay separate deliberately.**
Step 4's read decides the push (§4); step 5's materialises the account row (ADR-0043 §6). Sharing
one payload is *sound* — the row is `accountValue − Σ unrealized_pnl` (ADR-0042 §6), which the push
does not move — but it is not worth buying: the two reads live in different components either side
of a lifecycle boundary, so threading one payload from `Exchange.start()` into the barrier couples
them for the sake of a single info call. Neither read is scarce in the sense §1 is careful about:
both are **unsigned info reads**, and the address-based allowance §1 quotes *"only applies to
actions, not info requests"*. This is also not in tension with §4's rejection of `activeAssetData`:
that was a read scaling **per symbol**, where these are one per boot each, and the second one the
boot already made before this ADR existed.

**The push targets the account the ledger is bound to.** `updateLeverage` is signed through the same
active pool as orders, so when `HyperliquidConfig.vault_address` is set (ADR-0038's sub-account
primitive) the write carries it exactly as a placement does. Without this the engine could align one
account's leverage while trading another's — a silent, total decoupling of the model from reality.

## 8. `updateLeverage` only

The venue-write surface this ADR opens is **exactly one action**. `updateIsolatedMargin
{asset, isBuy, ntli}` and its `topUpIsolatedOnlyMargin` variant are a **named deferred extension
point**, for three reasons:

- **Paper cannot model it.** ADR-0040 §1 fixed paper's isolated collateral as static at open and
  deliberately excluded top-ups and withdrawals. Shipping the write would give live a capability
  with no paper twin, breaking ADR-0034's identical-compute grain in the one place this map has
  been most careful to hold it.
- **There is nothing to push *from*.** Leverage and mode are declarative state that config can
  mirror and a boot-time sync can converge. Isolated collateral is an imperative action with an
  amount and a direction — it has no steady-state value for config to declare.
- **Live already sees its effect.** ADR-0040 §3 ingests the isolated collateral as a position input,
  so a manual top-up is already reflected in reported margin, liquidation price and (per ADR-0041
  §4.1) effective leverage. The surface observes the action without owning it. (**Confirmed by
  [#142](https://github.com/MarcosACH/tickwright/issues/142)**, which drove a real
  `updateIsolatedMargin` of +20 USDC and watched all three move: `margin_used` `25.856067` →
  `45.856067`, `liquidation_price` `52522.4977` → `42395.9154`, `effective_leverage` `5.0119` →
  `2.8260`. The named field was wrong — the collateral is recovered as `marginUsed − unrealizedPnl`,
  not read off `rawUsd`, which measured **negative** — but the argument is unaffected.)

The extension point is reached if and only if the paper model gains dynamic isolated collateral;
exposing it as a `Strategy`-callable position-management action is further still, past this map's
report-only ceiling.

## 9. Bounds are validated on both paths, in `start()`

Every strategy-traded symbol must have an `InstrumentSpec`, and its configured leverage must satisfy
**`1 ≤ leverage ≤ spec.max_leverage`**. A violation raises once, naming every offending symbol with
its bound, and faults — identically on paper and on live.

This spends `InstrumentSpec.max_leverage` on the purpose ADR-0040 §4 introduced it for. Unlike
§3's dead-config rejection — which *is* an `AppConfig` validator, because both its inputs are
`AppConfig` fields — this one cannot be: `max_leverage` lives on the spec, which the **adapter**
authors — from the meta endpoint on live, from `PaperExchangeConfig.instrument_specs` on paper — so
the earliest point at which both paths hold it is `start()` itself. That splits the three checks by
what each one needs: config-only in the validator (§3), config × spec in `start()` (here), and
config × venue in `start()` on live alone (§4/§5).

Leaving it to the venue to reject was rejected: live would fail with a venue error message while
**paper would accept an impossible leverage silently** and compute margin, liquidation price and
effective leverage off it. A strategy would then behave one way in paper and fail at boot on
promotion — precisely the paper/live divergence ADR-0034's identical-compute grain exists to
prevent. Paper validating without writing is not an inconsistency; it is the venue-agnostic half of
the check running where the venue-specific half cannot.

## 10. Post-boot drift: a direct check, because `margin_used` is blind for isolated

Each reconcile compares the ingested `leverage.{type, value}` against config for every held symbol
and emits **`LEVERAGE_DIVERGENCE`** (`leverage.divergence`) **on an exact mismatch**, naming the
symbol, the configured pair and the venue pair. It rides the same alert sink as ADR-0040 §6's
`VALUATION_DIVERGENCE` and is **distinct from it**: that one reports a *computed* number drifting
from the venue's within a tolerance band, this one reports a discrete *operator setting* the engine
declines to re-impose. Exact match, no tolerance band — the pair is discrete, so ADR-0040 §6's
`max(atol, rtol·|venue|)` shape has nothing to measure. Alert-only, never heals, never re-pushes.

**This corrects ADR-0040 §5.** That section claims a live leverage disagreement "surfaces through
the resulting `margin_used` divergence (§6)". It does not, in the mode ADR-0040 §1 calls primary
and §5 makes the default: for an isolated position, a leverage or mode drift produces **no**
`margin_used` divergence at all. The indirect route is blind in the common case, so the direct check
is necessary, not merely sharper.

**(The conclusion is confirmed by [#142](https://github.com/MarcosACH/tickwright/issues/142); its
original premise was wrong and is replaced above.** This section argued the blindness from
ADR-0040 §3 making isolated `margin_used` "≡ the ingested `rawUsd` collateral — the same number on
both sides of the comparison". That premise fails twice: `rawUsd` is not the collateral (it measured
`−103.731933` against a collateral of `25.898067`), and isolated `margin_used` is **not** a static
ingested constant — it is `isolated_collateral + unrealized_pnl` and moves with the mark, so it now
sits *inside* §6's band alongside cross (see the ADR-0040 §3 and §6 corrections).

The blindness is nonetheless real, and for a sturdier reason: **a leverage change never re-margins
an open position** (§5's correction — measured across 5x → 10x → 3x with the **mark-invariant**
`rawUsd` and `liquidationPx` unmoved; `marginUsed` held across the sequence too, but it moves with
the mark, so it corroborates rather than carries this).
Neither term of `isolated_collateral + unrealized_pnl` depends on the leverage *setting* once the
position is open, so a drift in that setting is invisible in `margin_used` no matter which tier the
number belongs to.

**That replacement premise is wider than the conclusion this section's title and body draw from it.**
No-re-margining is stated without a mode, and applied to **cross** it says the same thing for the
window this check governs: the model computes `notional / config_leverage`, the venue's held cross
`marginUsed` keeps whatever leverage the position opened at, and after §4's boot push those are the
same number — so a venue-side drift landing *after* a position is open is invisible in cross
`margin_used` too. The indirect route keeps exactly one sighted case, and it is **cross-only**: a
drift landing *before* the position opens, where the venue prices the open off the drifted setting
while the model computes `notional / config_leverage`. That case does **not** exist for isolated,
because the model does not compute an isolated position's collateral on live at all — it **ingests**
it (ADR-0040 §3), so a pre-open drift is priced into the venue's collateral *and into ours*, and the
two sides still differ by mark skew alone. This section's original claim therefore stands unweakened
where it was made: for isolated the route is blind **unconditionally**, and the widening adds the
post-open half of the cross case rather than subtracting from the isolated one. (Paper does not
supply a counter-example: it computes the collateral from config at open, but has no venue to compare
against, so §6's band never fires there.) Marked as what it is — #142 measured a held **isolated**
position, so the cross half is inference from the venue's own *"leverage is only checked upon opening
a position"* (§5), not a measured fact. It is the safe direction to infer in: it makes the indirect
route weaker than this section assumed, never stronger. Whoever measures a held cross position should
widen the wording above; `LEVERAGE_DIVERGENCE` itself is unaffected either way, since it compares the
**setting** and already covers both modes on an exact match.

`LEVERAGE_DIVERGENCE` remains necessary.**)**

It is also nearly free: the reconcile pull already reads `clearinghouseState` for ADR-0040 §3's
liquidation-price read-through, so the comparison costs no additional venue call.

Escalating drift to a fault was rejected. It would hand a venue-side hand-edit the power to kill a
running engine mid-position, and this map's ceiling is report-only: the engine reports the
disagreement and keeps trading, exactly as it reports a negative free margin without acting on it
(ADR-0040 §7).

**(Landed in [#196](https://github.com/MarcosACH/tickwright/issues/196), which fixed five things this
section states an outcome for without stating a shape.**

The venue side is a **required field on `VenuePositionState`**, not a second `clearinghouseState`
read. The setting and the figures travel on one snapshot and only the figures move with the mark, so
carrying it costs nothing; §4's `held_leverage` stays a separate read even so, because the boot push
runs before any projection exists and wants the setting per held symbol without the full
normalization refusing the whole body over an account-grain figure it never reads. The field has
**no default**: a fabricated `1x`/`isolated` would let a snapshot claim a setting no venue was read
for, and against the commonest config that fabrication reads as *agreement*. The two readers share
their strictness through one `reported_leverage`, not through a returned shape.

"Every held symbol" resolves to the **venue's** position rows rather than the cycle's net fold,
which is the one place this check parts from the Tier-2 comparisons beside it. The subject is a
setting the venue stores against a position the venue holds, and it is stored for exactly those. A
symbol our ledger reads flat and the venue does not is already reported as a Tier-1 size finding,
and its leverage is live risk either way.

That range reaches past the **resolved book**, which is what the record's `declared` bit is for.
`leverage_for` answers a symbol no configured strategy trades with `DEFAULT_LEVERAGE`, so a leftover
or hand-opened position is compared against `1x`/`isolated`. Alerting it is right and the fallback is
not a fabrication: the Tier-1 size heal beside this finding books that row into the ledger, and
ADR-0040 §5's margin model then values it at exactly that pair — silence would hide a position the
engine computes at `1x` isolated while the venue holds it at `20x` cross. What would be wrong is the
*word*: `configured_mode`/`configured_leverage` read as a pair an operator chose, and for such a
symbol nobody chose one. So the alert carries one bit saying which, because the two are different
instructions — a declared drift is two settings that were both meant to apply and one of them moved,
an undeclared one is a position this run does not trade and never pushed a leverage for, and an
operator sent to reconcile a config that does not name the symbol is sent to the wrong file. The
distinction is `LeverageBook.declares`, deliberately a separate read rather than a widened
`for_symbol` return: no margin figure may ever branch on it, or a symbol configured to the default
would be worth a different amount than one that merely missed the book.

The finding is **not a `Divergence`** and is absent from `account.reconciled`'s tier counts. Every
member of that type is a number the two sides computed; this is a discrete pair an operator wrote.
Routed through the tuple it would take a tolerance with nothing to measure, a heal that must never
happen, and a place in the counts, where it would report the money line as disagreeing over a
setting the money line is unaffected by until the next position opens.

Config is read through `PortfolioProjection.leverage_for`, so the cycle gains **no collaborator** for
this — the resolved map is already behind a member it holds (ADR-0040 §5 as wired in #190).

And the refusal to re-push is **structural rather than observed**: `LedgerReconciliation` is
constructed against `domain.AccountAnchor`, whose two members are the snapshot read and the mode
verdict, so there is no venue write here to leave uncalled and mypy refuses the cycle that grows one.
The test pins the anchor's member set for that reason, an `updateLeverage` added there for a caller
elsewhere being the one way this could quietly acquire the revert.**)**

## Consequences

- **Additive across the board.** `Exchange` gains `start()` (paper's is a validation-only no-op);
  `AppConfig` gains `leverage` plus a cross-field validator rejecting dead entries (§3); `domain`
  gains `LeverageSpec` and the `VenueLeverageMismatch` `InvariantViolation`; ADR-0020's catalog
  gains `LEVERAGE_DIVERGENCE`, and `EXCHANGE_LEVERAGE_UNCHANGED` **only if** §4's deferred
  `activeAssetData` pre-read is taken — [#142](https://github.com/MarcosACH/tickwright/issues/142)
  found the write cannot distinguish a no-op from a change, leaving the event unreachable from it
  and dropped otherwise (§6's correction). No seam is broken and no existing field is removed.
- **The composition root gains one resolution step** (§2): sparse `AppConfig.leverage` × the
  strategy-declared symbols → a complete `dict[str, LeverageSpec]`, injected into both the
  `PortfolioProjection` and the `Exchange`. Neither consumer resolves defaults itself, so they
  cannot disagree about an unconfigured symbol, and the adapter needs no knowledge of strategies.
- **Amends ADR-0040 §5 twice** — the config block leaves `PaperExchangeConfig` for
  `AppConfig.leverage` (§2), and the `margin_used`-divergence claim is corrected: blind for isolated
  positions **unconditionally**, and — per §10's [#142](https://github.com/MarcosACH/tickwright/issues/142)
  amendment — blind for a **cross** position too once it is open, leaving the indirect route one
  cross-only sighted case (a drift landing before the open). Its "the engine does not set leverage or
  mode on the venue" sentence is superseded by this ADR, as that sentence anticipated.
- **Extends ADR-0024** — step 4 gains the connect half its prose already promised, and the
  barrier-failure policy covers the push (§6) rather than the push getting a policy of its own.
- **Two refusals now guard boot**, in a fixed order: `StoreAccountMismatch` (step 2, "is this my
  ledger?") then `VenueLeverageMismatch` (step 4, "is this the account I am modelling?"). Both
  precede the barrier, so neither can let an order out.
- **The blind write is fresh-as-of-one-read, by choice** (§4). A position can open inside the step-4
  read→write window — most often by **our own resting order from the previous run filling**
  (ADR-0024 leaves resting `LIVE` orders on the venue across a graceful stop, so this is the
  ordinary case, not an anomaly), and more rarely by foreign flow. The window is one startup step
  and no re-read closes it (`updateLeverage` has no compare-and-set), so it stays **accepted** —
  but [#142](https://github.com/MarcosACH/tickwright/issues/142) established that its stated
  failure mode is **unreachable** rather than merely narrow: a leverage change never re-margins an
  open position, so a write landing on one either succeeds without touching its margin, or fails
  with a classifiable `err` that §6 faults on (§5's correction). This bullet read that such a
  position "is re-margined rather than refused", and anticipated #142 closing the window outright
  "if the venue rejects changes on held positions" — the venue *accepts* them, and the risk closes
  on the no-re-margin fact instead.
- **The operator keeps the last word in-flight.** A venue-side change during a run stands and is
  alerted; only a deliberate restart re-imposes config. The cost is stated: a divergence can persist
  for the life of a run, and the reported margin and liquidation numbers for a held symbol are then
  the configured view, not the venue's.
- **Deferred, named extension points:** `updateIsolatedMargin` / `topUpIsolatedOnlyMargin` (§8), and
  an `activeAssetData`-based fully-idempotent push (§4).
- **Handed to [#142](https://github.com/MarcosACH/tickwright/issues/142) — and all four now
  answered**, none of them changing a decision above. What no documentation or SDK settled: the
  response to a no-op `updateLeverage` — it returns the **identical `ok` envelope** as a real
  change, so §6's tolerance is **removed**, not narrowed as this bullet originally read (§6);
  whether changing leverage recomputes an open position's `marginUsed` — it does **not**, the
  change governs future opens only (§5); whether a leverage decrease or mode switch on a held
  position is rejected — a **mode switch always**, a **decrease** only when the locked collateral
  is insufficient (§5); and whether `activeAssetData` reports leverage for a symbol with no open
  position — it **does**, and as an unsigned read (§4). Each answer is recorded in place at the
  section it bears on. The rate-limit taxonomy is **not** among them: §1 cites the buffer, the
  accrual and the actions-not-info scope directly at the venue's rate-limits page, so nothing
  there is outstanding.
