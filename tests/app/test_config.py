"""The config split (issue #71): a pure model, and one env-reading skin.

``AppConfig`` is the type tests build by default, and it
reads nothing ambient — neither a ``.env`` on the cwd nor an exported
``TICKWRIGHT_*`` var can reach it. ``AppSettings`` is the one class that does
read them. In ``src``, only ``app/cli.py`` builds it. The tests here that check
the env reading build it too. It resolves the pydantic-settings
precedence chain: kwargs > environment > ``.env`` > class default.
"""

import os
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from hyperliquid_fakes import TEST_SIGNING_KEY
from pydantic import SecretStr, ValidationError

from tickwright.adapters.feed import ReplayFeedConfig
from tickwright.adapters.paper import PaperExchangeConfig
from tickwright.app.config import AppConfig, AppSettings, StrategyConfig
from tickwright.domain import OPERATOR, UNATTRIBUTED, LeverageSpec, Side
from tickwright.engine.guard import RateCap
from tickwright.engine.ledger_reconcile import ValuationBand
from tickwright.venues.hyperliquid import HyperliquidConfig

_HOSTILE_ENV_FILE = (
    "TICKWRIGHT_FEED=hyperliquid\n"
    "TICKWRIGHT_EXCHANGE=hyperliquid\n"
    'TICKWRIGHT_HYPERLIQUID__SYMBOLS=["BTC"]\n'
    "TICKWRIGHT_HYPERLIQUID__SIGNING_KEY=0xdeadbeef\n"
)


def test_app_config_ignores_a_hostile_dotenv_and_exported_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pure model takes its class defaults, whatever the environment says.

    Both ambient sources outrank a class default in pydantic-settings, so this
    is the whole hermeticity contract for ``tests/app/``: a developer ``.env``
    selecting a live venue must not wire one into a test's paper engine.
    """
    (tmp_path / "ticks.jsonl").touch()
    (tmp_path / ".env").write_text(_HOSTILE_ENV_FILE)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TICKWRIGHT_FEED", "hyperliquid")
    monkeypatch.setenv("TICKWRIGHT_EXCHANGE", "hyperliquid")

    config = AppConfig(
        replay=ReplayFeedConfig(path=tmp_path / "ticks.jsonl"),
        paper=PaperExchangeConfig(genesis_collateral=Decimal("100000")),
    )

    assert config.feed == "replay"
    assert config.exchange == "paper"
    assert config.secrets() == ()


def test_app_config_rejects_an_unknown_field() -> None:
    """A mistyped field is a loud error, not a silently dropped keyword.

    ``AppConfig`` inherited ``extra="forbid"`` from ``BaseSettings`` and must
    not lose it on the way to being a pure ``BaseModel``: the helpers here
    build a config by keyword to poke one field at a time
    (``test_build_engine._config``), so a typo would otherwise be dropped and
    leave the test asserting against a default it never chose — the same
    silently-accepted config issue #71 is about, one layer down.

    ``replay`` is set so the typo is the only thing wrong with this config.
    Without it the model validator rejects the missing tick file anyway, and
    the assertion below passes on that error instead — ``ValidationError``
    renders the input dict, so even a match on the field name finds it there.
    """
    with pytest.raises(ValidationError, match=r"exchagne[\s\S]*Extra inputs are not permitted"):
        AppConfig(
            replay=ReplayFeedConfig(path=Path("ticks.jsonl")),
            exchagne="hyperliquid",  # type: ignore[call-arg]  # the subject
        )


def test_app_settings_resolves_the_documented_precedence_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """kwargs > environment > ``.env`` > class default, one field per rung.

    Every CLI run gets its config through this class, so its resolution
    order is worth pinning where it can be read.

    This test reads ambient state on purpose, so
    it must own *all* of it: every ``TICKWRIGHT_*`` var goes, and the test puts
    back only the rungs it is asserting on. Controlling just the vars it sets
    would leave the rest — ``feed`` and ``store`` below — reading whatever the
    developer or CI exported.
    """
    for name in [k for k in os.environ if k.startswith("TICKWRIGHT_")]:
        monkeypatch.delenv(name)
    (tmp_path / "ticks.jsonl").touch()
    (tmp_path / ".env").write_text(
        "TICKWRIGHT_REPLAY__PATH=ticks.jsonl\n"  # nested __ resolution
        "TICKWRIGHT_STORE=postgres\n"  # only here: beats the default
        "TICKWRIGHT_BUS=in_memory\n"  # also exported: loses to it
        "TICKWRIGHT_GUARD=noop\n"  # also a kwarg: loses to it
        "TICKWRIGHT_PAPER__GENESIS_COLLATERAL=100000\n"  # the paper venue demands it
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TICKWRIGHT_BUS", "kafka")
    monkeypatch.setenv("TICKWRIGHT_GUARD", "noop")

    settings = AppSettings(guard="real")

    assert settings.guard == "real"  # kwarg beats the environment
    assert settings.bus == "kafka"  # environment beats the .env file
    assert settings.store == "postgres"  # .env file beats the class default
    assert settings.feed == "replay"  # class default, unmentioned by either
    assert settings.replay is not None and settings.replay.path == Path("ticks.jsonl")


def test_the_documented_limits_line_loads_through_the_env_skin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ``.env.example`` limits line, uncommented, must set the cap it shows.

    The other tests build ``AppConfig`` and never read env vars, so they missed
    a documented line that pydantic-settings could not decode (#379). Like the
    precedence test above, this one owns all ambient state.
    """
    for name in [k for k in os.environ if k.startswith("TICKWRIGHT_")]:
        monkeypatch.delenv(name)
    example = Path(__file__).parents[2] / ".env.example"
    [documented] = [
        line.removeprefix("#")
        for line in example.read_text().splitlines()
        if line.startswith("#TICKWRIGHT_LIMITS")
    ]
    (tmp_path / "ticks.jsonl").touch()
    (tmp_path / ".env").write_text(
        "TICKWRIGHT_REPLAY__PATH=ticks.jsonl\n"
        "TICKWRIGHT_PAPER__GENESIS_COLLATERAL=100000\n"
        # A limits entry must name a traded symbol, so BTC needs a strategy.
        'TICKWRIGHT_STRATEGIES=[{"strategy": '
        '"tickwright.strategies.single_shot:SingleShotMarketStrategy", "strategy_id": "demo", '
        '"symbols": ["BTC"], "settings": {"side": "buy", "quantity": "0.5"}}]\n'
        f"{documented}\n"
    )
    monkeypatch.chdir(tmp_path)

    limits = AppSettings().limits

    assert limits.symbols["BTC"].max_order_size == Decimal("0.5")
    assert limits.symbols["BTC"].max_order_value == Decimal("25000")
    assert limits.symbols["BTC"].max_position == Decimal("2")
    assert limits.mark_max_age_seconds == 5
    assert limits.rate_cap == RateCap(max_orders=10, window_seconds=1)


def test_the_mark_stale_threshold_loads_through_the_env_skin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An operator sets it with an env var. build_engine hands config.engine to
    # the engine whole, so reaching it here reaches the watch (#717).
    for name in [k for k in os.environ if k.startswith("TICKWRIGHT_")]:
        monkeypatch.delenv(name)
    (tmp_path / "ticks.jsonl").touch()
    (tmp_path / ".env").write_text(
        "TICKWRIGHT_REPLAY__PATH=ticks.jsonl\nTICKWRIGHT_PAPER__GENESIS_COLLATERAL=100000\n"
    )
    monkeypatch.chdir(tmp_path)

    assert AppSettings().engine.mark_stale_after_seconds == 60.0
    monkeypatch.setenv("TICKWRIGHT_ENGINE__MARK_STALE_AFTER_SECONDS", "30")
    assert AppSettings().engine.mark_stale_after_seconds == 30.0


def test_a_paper_run_without_a_genesis_collateral_is_rejected_at_load(tmp_path: Path) -> None:
    """The engine supplies no collateral of its own: a paper run reads the
    number an operator stated, or it does not start (ADR-0042 §1)."""
    (tmp_path / "ticks.jsonl").touch()

    with pytest.raises(ValidationError, match="GENESIS_COLLATERAL"):
        AppConfig(replay=ReplayFeedConfig(path=tmp_path / "ticks.jsonl"))


def test_a_live_run_is_never_asked_for_the_paper_genesis_value(tmp_path: Path) -> None:
    """The demand is keyed on the ``exchange`` discriminant, which is why it
    cannot be a required *field* on the paper block: a partial ``paper`` section
    is the ordinary case, and a required field would fire during that block's
    own validation, before any validator can see the venue (ADR-0042 §1)."""
    config = AppConfig(
        exchange="hyperliquid",
        feed="hyperliquid",
        hyperliquid=HyperliquidConfig(symbols=["BTC"], signing_key=SecretStr("0xdeadbeef")),
        # One paper variable is enough to construct the block — the shape that
        # would trip a required field on a run that has no paper venue at all.
        paper=PaperExchangeConfig(fill_model="immediate"),
    )

    assert config.paper.genesis_collateral is None


def test_a_non_positive_paper_genesis_is_a_typo_not_a_scenario() -> None:
    """An account cannot be *created* owing money (ADR-0042 §1). This is input
    validation, not margin enforcement — derived free margin still goes
    negative freely at runtime."""
    with pytest.raises(ValidationError):
        PaperExchangeConfig(genesis_collateral=Decimal("0"))


@pytest.mark.parametrize("name", ["max_order_size", "max_order_value", "max_position"])
@pytest.mark.parametrize("cap", ["0", "-0.5"])
def test_a_non_positive_cap_is_refused_at_load(tmp_path: Path, name: str, cap: str) -> None:
    (tmp_path / "ticks.jsonl").touch()
    with pytest.raises(ValidationError, match=f"{name} must be positive"):
        AppConfig.model_validate(
            {
                "replay": ReplayFeedConfig(path=tmp_path / "ticks.jsonl"),
                "paper": PaperExchangeConfig(genesis_collateral=Decimal("100000")),
                "limits": {"symbols": {"BTC": {name: cap}}},
            }
        )


@pytest.mark.parametrize("age", ["0", "-1", "nan", "inf", "1e300", "1e-10"])
def test_a_mark_max_age_that_is_not_a_positive_number_is_refused_at_load(
    tmp_path: Path, age: str
) -> None:
    # Zero would call every mark stale and deny every market order under a
    # value cap. That is a typo, not a policy (ADR-0051). NaN and infinity
    # load as floats, but no age can be compared against them. 1e300 is
    # finite, but in nanoseconds it overflows to infinity. 1e-10 is under one
    # nanosecond, so it rounds to zero.
    (tmp_path / "ticks.jsonl").touch()
    with pytest.raises(ValidationError, match="mark_max_age_seconds must be a positive number"):
        AppConfig.model_validate(
            {
                "replay": ReplayFeedConfig(path=tmp_path / "ticks.jsonl"),
                "paper": PaperExchangeConfig(genesis_collateral=Decimal("100000")),
                "limits": {"mark_max_age_seconds": age},
            }
        )


@pytest.mark.parametrize(
    ("rate_cap", "missing"),
    [({"max_orders": 3}, "window_seconds"), ({"window_seconds": 1.0}, "max_orders")],
    ids=["only-n", "only-s"],
)
def test_a_rate_cap_with_only_one_of_its_two_settings_is_refused_at_load(
    tmp_path: Path, rate_cap: dict[str, float], missing: str
) -> None:
    # Half a rate cap cannot be enforced. Running without it would look like a
    # cap to the user while none is there (ADR-0051). The error names the
    # setting the user left out.
    (tmp_path / "ticks.jsonl").touch()
    with pytest.raises(ValidationError, match=rf"limits\.rate_cap\.{missing}\n  Field required"):
        AppConfig.model_validate(
            {
                "replay": ReplayFeedConfig(path=tmp_path / "ticks.jsonl"),
                "paper": PaperExchangeConfig(genesis_collateral=Decimal("100000")),
                "limits": {"rate_cap": rate_cap},
            }
        )


@pytest.mark.parametrize("orders", ["0", "-1"])
def test_a_rate_cap_of_zero_orders_or_fewer_is_refused_at_load(tmp_path: Path, orders: str) -> None:
    # Zero would deny every placement. That is a typo, not a policy (ADR-0051).
    (tmp_path / "ticks.jsonl").touch()
    with pytest.raises(ValidationError, match="max_orders must be positive"):
        AppConfig.model_validate(
            {
                "replay": ReplayFeedConfig(path=tmp_path / "ticks.jsonl"),
                "paper": PaperExchangeConfig(genesis_collateral=Decimal("100000")),
                "limits": {"rate_cap": {"max_orders": orders, "window_seconds": 1.0}},
            }
        )


@pytest.mark.parametrize("window", ["0", "-1", "nan", "inf", "1e300", "1e-10"])
def test_a_rate_cap_window_that_is_not_a_positive_number_is_refused_at_load(
    tmp_path: Path, window: str
) -> None:
    # The same float traps as the mark max age. The guard turns the window into
    # nanoseconds, so a bad one must stop the boot, not the first placement.
    (tmp_path / "ticks.jsonl").touch()
    with pytest.raises(ValidationError, match="window_seconds must be a positive number"):
        AppConfig.model_validate(
            {
                "replay": ReplayFeedConfig(path=tmp_path / "ticks.jsonl"),
                "paper": PaperExchangeConfig(genesis_collateral=Decimal("100000")),
                "limits": {"rate_cap": {"max_orders": 3, "window_seconds": window}},
            }
        )


@pytest.mark.parametrize("age", ["0", "-1", "nan", "inf", "1e300", "1e-10"])
def test_a_band_mark_max_age_that_is_not_a_positive_number_is_refused_at_load(
    tmp_path: Path, age: str
) -> None:
    # Zero or less would call every mark stale, so every Tier-2 alert on a held
    # symbol would be withheld with no error. 1e-10 rounds to zero nanoseconds,
    # so it does the same. NaN, infinity, and 1e300 would raise in the reconcile
    # pass instead of at boot.
    (tmp_path / "ticks.jsonl").touch()
    with pytest.raises(ValidationError, match="mark_max_age_seconds must be a positive number"):
        AppConfig.model_validate(
            {
                "replay": ReplayFeedConfig(path=tmp_path / "ticks.jsonl"),
                "paper": PaperExchangeConfig(genesis_collateral=Decimal("100000")),
                "engine": {"band": {"mark_max_age_seconds": age}},
            }
        )


@pytest.mark.parametrize(
    "name",
    [
        "startup_reconciliation_timeout_seconds",
        "shutdown_timeout_seconds",
        "mark_stale_after_seconds",
    ],
)
@pytest.mark.parametrize("seconds", ["0", "-1", "nan", "inf", "1e300", "1e-10"])
def test_an_engine_timeout_that_is_not_a_positive_number_is_refused_at_load(
    tmp_path: Path, name: str, seconds: str
) -> None:
    # A timeout of zero or less runs out at once, so boot or shutdown gives up
    # before it tries. These had no check at all. A stale threshold of zero
    # would call every mark stale on the first check (#717).
    (tmp_path / "ticks.jsonl").touch()
    with pytest.raises(ValidationError, match=f"{name} must be a positive number"):
        AppConfig.model_validate(
            {
                "replay": ReplayFeedConfig(path=tmp_path / "ticks.jsonl"),
                "paper": PaperExchangeConfig(genesis_collateral=Decimal("100000")),
                "engine": {name: seconds},
            }
        )


@pytest.mark.parametrize(
    "setting",
    [
        {"guard": "real", "limits": {"mark_max_age_seconds": "1e-9"}},
        {"engine": {"band": {"mark_max_age_seconds": "1e-9"}}},
        {"engine": {"startup_reconciliation_timeout_seconds": "1e-9"}},
        {"engine": {"shutdown_timeout_seconds": "1e-9"}},
        {"engine": {"reconcile": {"unreadable_grace_seconds": "1e-9"}}},
        {"engine": {"mark_stale_after_seconds": "1e-9"}},
    ],
    ids=["guard mark max age", "band mark max age", "startup", "shutdown", "reconcile", "stale"],
)
def test_a_seconds_setting_of_one_nanosecond_loads(tmp_path: Path, setting: dict[str, Any]) -> None:
    # .env.example promises that 1e-9 is the smallest value each of these takes.
    (tmp_path / "ticks.jsonl").touch()
    AppConfig.model_validate(
        {
            "replay": ReplayFeedConfig(path=tmp_path / "ticks.jsonl"),
            "paper": PaperExchangeConfig(genesis_collateral=Decimal("100000")),
            **setting,
        }
    )


@pytest.mark.parametrize(
    "symbol_limits",
    [{"max_order_size": "0.5"}, {}],
    ids=["a cap", "an empty entry"],
)
def test_limits_with_the_noop_guard_are_refused_at_load(
    tmp_path: Path, symbol_limits: dict[str, str]
) -> None:
    # The noop guard enforces nothing, so a cap set beside it would only look
    # like protection (ADR-0051). Any limits block counts, even an empty one.
    (tmp_path / "ticks.jsonl").touch()
    with pytest.raises(ValidationError, match="limits need guard='real'"):
        AppConfig.model_validate(
            {
                "replay": ReplayFeedConfig(path=tmp_path / "ticks.jsonl"),
                "paper": PaperExchangeConfig(genesis_collateral=Decimal("100000")),
                "guard": "noop",
                "limits": {"symbols": {"BTC": symbol_limits}},
            }
        )


def test_a_limits_entry_for_an_untraded_symbol_is_refused_at_load(tmp_path: Path) -> None:
    # A typo in the symbol name would leave the traded symbol with no cap, and
    # a limit that is set but not enforced is worse than no limit (ADR-0051).
    (tmp_path / "ticks.jsonl").touch()
    with pytest.raises(ValidationError, match="limits name symbols no configured strategy"):
        AppConfig.model_validate(
            {
                "replay": ReplayFeedConfig(path=tmp_path / "ticks.jsonl"),
                "paper": PaperExchangeConfig(genesis_collateral=Decimal("100000")),
                "strategies": [
                    StrategyConfig(
                        strategy="tickwright.strategies.single_shot:SingleShotMarketStrategy",
                        strategy_id="demo",
                        symbols=["BTC"],
                        settings={
                            "side": Side.BUY,
                            "quantity": Decimal("0.5"),
                        },
                    )
                ],
                "limits": {"symbols": {"XBT": {"max_order_size": "0.5"}}},
            }
        )


@pytest.mark.parametrize("label", ["Main", "paper-main", "a" * 33, ""])
def test_the_paper_account_label_is_slug_constrained(label: str) -> None:
    """No hyphen, so ``paper-<label>`` stays unambiguously two segments against
    a live id's three (ADR-0042 §5)."""
    with pytest.raises(ValidationError):
        PaperExchangeConfig(genesis_collateral=Decimal("1000"), account_label=label)


def test_a_leverage_entry_for_an_untraded_symbol_is_rejected_at_load(tmp_path: Path) -> None:
    """Dead config must not silently misrepresent the book (ADR-0044 §3).

    An entry only takes effect through a strategy that trades its symbol, so one
    naming a symbol no configured strategy declares is nearly always a typo —
    and the dangerous kind: the operator believes they set ``5x`` while the
    symbol they meant trades at the ``1x`` default. ``extra="forbid"`` already
    establishes that silently-ignored configuration is a bug here rather than a
    convenience.

    Rejected at *load*, before any component is built, so the composition root's
    resolution never meets a dead entry and neither path reaches ``start()``
    carrying one. **Every** offending key is named at once, so an operator who
    typo'd two symbols learns both on the first run rather than one per run.
    """
    (tmp_path / "ticks.jsonl").touch()

    with pytest.raises(ValidationError, match="ETH.*SOL|SOL.*ETH"):
        AppConfig(
            replay=ReplayFeedConfig(path=tmp_path / "ticks.jsonl"),
            paper=PaperExchangeConfig(genesis_collateral=Decimal("100000")),
            strategies=[
                StrategyConfig(
                    strategy="tickwright.strategies.single_shot:SingleShotMarketStrategy",
                    strategy_id="demo",
                    symbols=["BTC"],
                    settings={
                        "side": Side.BUY,
                        "quantity": Decimal("0.5"),
                    },
                )
            ],
            leverage={
                "BTC": LeverageSpec(mode="cross", leverage=5),
                "ETH": LeverageSpec(leverage=3),
                "SOL": LeverageSpec(leverage=2),
            },
        )


def test_the_traded_symbol_set_is_derived_once_for_both_readers(tmp_path: Path) -> None:
    """Two things ask "what does this process trade" and must not disagree.

    The dead-entry validator rejects a ``leverage`` key *outside* this set while
    the composition root's ``resolve_leverage`` completes ``leverage`` *over* it
    — the same set read for opposite purposes, so two comprehensions in two
    modules is exactly how one comes to admit a key the other drops. It is the
    strategy-declared set (ADR-0044 §3), deliberately not the feed's
    subscription list, which may carry context symbols nothing trades.

    In declaration order, and over distinct symbols because the model refuses
    anything else: ADR-0034's disjointness rule is a load-time validator, so a
    duplicate is unreachable here rather than deduped here.
    """
    (tmp_path / "ticks.jsonl").touch()

    config = AppConfig(
        replay=ReplayFeedConfig(path=tmp_path / "ticks.jsonl"),
        paper=PaperExchangeConfig(genesis_collateral=Decimal("100000")),
        hyperliquid=HyperliquidConfig(symbols=["BTC", "ETH", "SOL"]),
        strategies=[
            StrategyConfig(
                strategy="tickwright.strategies.single_shot:SingleShotMarketStrategy",
                strategy_id=strategy_id,
                symbols=[symbol],
                settings={
                    "side": Side.BUY,
                    "quantity": Decimal("0.5"),
                },
            )
            for strategy_id, symbol in (("eth", "ETH"), ("btc", "BTC"), ("sol", "SOL"))
        ],
    )

    assert config.traded_symbols == ("ETH", "BTC", "SOL")


def test_a_strategy_may_not_claim_the_reserved_unattributed_id() -> None:
    """``__unattributed__`` is the ledger's foreign-flow partition, not a name.

    The sentinel is what the store writes where the in-memory partition key is
    ``None`` (ADR-0043 §2), so a strategy legitimately called that would have
    its book merged with flow the engine never placed — silently, and on the
    key every Σ is folded over. Refused at config load, which is the earliest
    the id exists; ``StrategyHost.register`` refuses it again for the strategies
    that never come through a config.
    """
    with pytest.raises(ValidationError, match=UNATTRIBUTED):
        StrategyConfig(
            strategy="tickwright.strategies.single_shot:SingleShotMarketStrategy",
            strategy_id=UNATTRIBUTED,
            symbols=["BTC"],
            settings={
                "side": Side.BUY,
                "quantity": Decimal("0.5"),
            },
        )


def test_a_strategy_may_not_claim_the_reserved_operator_id() -> None:
    # Flatten orders are placed as __operator__ and skip the kill switch (ADR-0054). A strategy
    # with that id would get the same pass.
    with pytest.raises(ValidationError, match=f"{OPERATOR} is reserved for operator orders"):
        StrategyConfig(
            strategy="tickwright.strategies.single_shot:SingleShotMarketStrategy",
            strategy_id=OPERATOR,
            symbols=["BTC"],
            settings={
                "side": Side.BUY,
                "quantity": Decimal("0.5"),
            },
        )


@pytest.mark.parametrize(
    "path",
    ["my_strats.momentum", "my_strats.momentum:", ":Momentum", "my_strats:Outer:Inner"],
    ids=["no-colon", "no-class", "no-module", "two-colons"],
)
def test_a_strategy_path_must_be_module_colon_class(path: str) -> None:
    # Checked by shape alone, so the config still imports nothing (issue #71).
    with pytest.raises(ValidationError, match="must be 'module:Class'"):
        StrategyConfig(strategy=path, strategy_id="mom", symbols=["BTC"])


def test_two_strategies_may_not_declare_one_symbol(tmp_path: Path) -> None:
    """ADR-0034's disjointness rule, refused before anything is built.

    ``StrategyHost.register`` is where the rule is enforced for a strategy the
    composition root never saw, but a *configured* overlap is visible here — and
    ``build_engine`` opens the store, resolves leverage and constructs the venue
    before it reaches the registration loop, so leaving it to the host means a
    typo'd `TICKWRIGHT_STRATEGIES` creates a database file (or a live signing
    exchange) on its way to being refused. The same two-gate placement the
    reserved ``__unattributed__`` id already has: earliest where the value
    exists, last before it keys a ledger row.

    Every offender at once, like the leverage dead-entry check one validator
    over: an operator who overlapped two pairs learns both on this run.
    """
    (tmp_path / "ticks.jsonl").touch()

    def _strategy(strategy_id: str, symbol: str) -> StrategyConfig:
        return StrategyConfig(
            strategy="tickwright.strategies.single_shot:SingleShotMarketStrategy",
            strategy_id=strategy_id,
            symbols=[symbol],
            settings={
                "side": Side.BUY,
                "quantity": Decimal("0.5"),
            },
        )

    with pytest.raises(ValidationError) as refused:
        AppConfig(
            replay=ReplayFeedConfig(path=tmp_path / "ticks.jsonl"),
            paper=PaperExchangeConfig(genesis_collateral=Decimal("100000")),
            strategies=[
                _strategy("alpha", "BTC"),
                _strategy("beta", "BTC"),
                _strategy("gamma", "ETH"),
                _strategy("delta", "ETH"),
            ],
        )

    message = str(refused.value)
    assert "beta declares" in message and "BTC (owned by alpha)" in message
    assert "delta declares" in message and "ETH (owned by gamma)" in message
    assert "separate account" in message


def test_two_strategies_may_not_share_one_id(tmp_path: Path) -> None:
    """``StrategyHost``'s oldest fail-fast, mirrored where the ids are all visible.

    A duplicate ``strategy_id`` silently corrupts both strategies: ids key seqs,
    snapshots, ledger partitions and ``OrderEvent`` routing (ADR-0018). The
    registry has refused it since it existed, but only at registration — and
    ``build_engine`` opens the store, resolves leverage and constructs the venue
    before its registration loop, so the same typo that ADR-0034's disjointness
    rule now catches at load was still paying for a database file (or a live
    signing exchange) when the collision was in the id rather than the symbol.
    A ``StrategyConfig`` cannot see it alone; this is the smallest scope that
    can.

    Distinct symbols on purpose, so the refusal can only be about the id.
    """
    (tmp_path / "ticks.jsonl").touch()

    def _strategy(strategy_id: str, symbol: str) -> StrategyConfig:
        return StrategyConfig(
            strategy="tickwright.strategies.single_shot:SingleShotMarketStrategy",
            strategy_id=strategy_id,
            symbols=[symbol],
            settings={
                "side": Side.BUY,
                "quantity": Decimal("0.5"),
            },
        )

    with pytest.raises(ValidationError) as refused:
        AppConfig(
            replay=ReplayFeedConfig(path=tmp_path / "ticks.jsonl"),
            paper=PaperExchangeConfig(genesis_collateral=Decimal("100000")),
            strategies=[
                _strategy("alpha", "BTC"),
                _strategy("alpha", "ETH"),
                _strategy("beta", "SOL"),
                _strategy("beta", "DOGE"),
            ],
        )

    message = str(refused.value)
    assert "alpha" in message and "beta" in message
    assert "duplicate" in message


def test_a_duplicate_id_on_one_symbol_is_refused_as_a_duplicate_id(tmp_path: Path) -> None:
    """The doubly-faulty declaration is reported as the fault that explains it.

    ``[alpha/BTC, alpha/BTC]`` breaks both cross-strategy rules at once, and
    which one it is refused as is a decision rather than an accident: pydantic
    runs ``mode="after"`` validators in definition order, so the id check
    sitting above the disjointness check in ``config.py`` is the whole of the
    guarantee. Read through the disjointness wording the same config refuses as
    ``alpha`` colliding with ``alpha`` and prescribes a separate account for it,
    which is nonsense — there is one strategy, declared twice.

    The negative assertion is what actually pins the ordering; the positive one
    passes under either order, because a duplicate id is refused either way.
    Reordering the two validators, or landing a third between them, fails here.
    """
    (tmp_path / "ticks.jsonl").touch()

    def _strategy(strategy_id: str, symbol: str) -> StrategyConfig:
        return StrategyConfig(
            strategy="tickwright.strategies.single_shot:SingleShotMarketStrategy",
            strategy_id=strategy_id,
            symbols=[symbol],
            settings={
                "side": Side.BUY,
                "quantity": Decimal("0.5"),
            },
        )

    with pytest.raises(ValidationError) as refused:
        AppConfig(
            replay=ReplayFeedConfig(path=tmp_path / "ticks.jsonl"),
            paper=PaperExchangeConfig(genesis_collateral=Decimal("100000")),
            strategies=[_strategy("alpha", "BTC"), _strategy("alpha", "BTC")],
        )

    message = str(refused.value)
    assert "duplicate strategy_id declared: alpha" in message
    assert "owned by alpha" not in message
    assert "separate account" not in message


def test_the_alert_band_is_operator_settable_and_defaults_to_the_documented_terms(
    tmp_path: Path,
) -> None:
    """The Tier-2 alert band's three terms reach the engine from config
    (ADR-0040 §6), and what an unconfigured run gets is the documented pair
    plus its horizon.

    Settable because the terms are a property of the deployment rather than of
    the code: ``rtol`` is sized on one venue's measured mark skew (#142) and
    scales with the book it is applied to, so an operator whose alert channel
    fires every cycle has to be able to move it without a release.

    The defaults are asserted as literals rather than read off the class, which
    is the point of pinning them here: they are a *shipped promise* — 1 cent of
    rounding floor, 0.1% of notional, and a 10-second horizon past which a
    figure is not banded wider but dropped from the alert entirely — and a
    silent change to any of the three changes which cycles wake an operator.

    Nested by dict rather than by constructor, because that is the shape the
    env skin produces: ``TICKWRIGHT_ENGINE__BAND__RTOL`` arrives as a string in
    a nested mapping, and a case that handed in a built ``ValuationBand`` would
    assert on a path no operator uses.
    """
    (tmp_path / "ticks.jsonl").touch()
    replay = ReplayFeedConfig(path=tmp_path / "ticks.jsonl")
    paper = PaperExchangeConfig(genesis_collateral=Decimal("100000"))

    assert AppConfig(replay=replay, paper=paper).engine.band == ValuationBand(
        atol=Decimal("0.01"), rtol=Decimal("0.001"), mark_max_age_seconds=10.0
    )

    tuned = AppConfig(
        replay=replay,
        paper=paper,
        engine={"band": {"atol": "0.05", "rtol": "0.002", "mark_max_age_seconds": 30.0}},  # type: ignore[arg-type]
    )

    assert tuned.engine.band == ValuationBand(
        atol=Decimal("0.05"), rtol=Decimal("0.002"), mark_max_age_seconds=30.0
    )


def test_a_config_refusal_never_prints_any_part_of_the_signing_key() -> None:
    """The CLI prints a refusal to stderr before log redaction exists (ADR-0020).
    Pydantic quotes the input in the message, so the key's tail could reach it."""
    with pytest.raises(ValidationError) as refusal:
        AppConfig.model_validate(
            {
                "feed": "replay",
                "exchange": "hyperliquid",
                "hyperliquid": {"symbols": ["BTC"], "signing_key": TEST_SIGNING_KEY},
            }
        )

    message = str(refusal.value)
    key = TEST_SIGNING_KEY.removeprefix("0x")
    leaked = [key[i : i + 8] for i in range(len(key) - 7) if key[i : i + 8] in message]
    assert leaked == [], message
