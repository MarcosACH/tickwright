"""The typed application config (ADR-0021/0032).

``AppConfig`` is the pure model ``build_engine`` takes. It reads no environment.
``AppSettings`` adds env and ``.env`` reading for the CLI. Tests build
``AppConfig``, except the few that check the env reading itself.
"""

from collections import Counter
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from tickwright.adapters.bus import KafkaBusConfig
from tickwright.adapters.feed import ReplayFeedConfig
from tickwright.adapters.paper import PaperExchangeConfig
from tickwright.adapters.store import PostgresStoreConfig, SQLiteStoreConfig
from tickwright.domain import LeverageSpec, SymbolOwnership, reserved_id_refusal
from tickwright.engine.guard import NO_LIMITS, PreTradeLimits
from tickwright.engine.runner import EngineConfig
from tickwright.venues.hyperliquid import HyperliquidConfig


class StrategyConfig(BaseModel):
    """One hosted strategy: the class to import, its identity, its symbols, its settings.

    ``build_engine`` imports the class. Until then ``settings`` is unchecked. The
    class's own ``Settings`` model checks it (ADR-0061).
    """

    # An unknown field must refuse. Ignoring one, such as the old ``side``, would
    # boot a strategy without a setting it was given.
    model_config = ConfigDict(extra="forbid")

    strategy: str
    strategy_id: str
    symbols: list[str] = Field(min_length=1)
    settings: dict[str, Any] = Field(default_factory=dict)

    @field_validator("strategy")
    @classmethod
    def _path_must_be_module_colon_class(cls, path: str) -> str:
        # Shape only. The import step would give a bad shape a confusing error.
        module_name, colon, class_name = path.partition(":")
        if not (
            colon
            and class_name.isidentifier()
            and all(part.isidentifier() for part in module_name.split("."))
        ):
            raise ValueError(f"strategy must be 'module:Class', got {path!r}")
        return path

    @model_validator(mode="after")
    def _id_may_not_be_a_reserved_owner(self) -> Self:
        # ``StrategyHost.register`` refuses it too, for a strategy built without a
        # config (ADR-0043 §2, ADR-0054).
        refusal = reserved_id_refusal(self.strategy_id)
        if refusal is not None:
            raise ValueError(refusal)
        return self


class AppConfig(BaseModel):
    """Everything the composition root needs. Pure: reads no environment.

    Never make this a ``BaseSettings``. An exported ``TICKWRIGHT_*`` variable or a
    developer ``.env`` would then outrank the defaults, and could wire a live venue
    into a paper test (issue #71).
    """

    # ``extra``: a mistyped field must refuse, not be ignored.
    # ``hide_input_in_errors``: the CLI prints a refusal before log redaction
    # exists, so quoting the input could put a signing key on stderr.
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    # Which implementation each seam uses (ADR-0032). ``build.py`` matches on them.
    bus: Literal["in_memory", "kafka"] = "in_memory"
    store: Literal["sqlite", "postgres"] = "sqlite"
    exchange: Literal["paper", "hyperliquid"] = "paper"
    feed: Literal["replay", "hyperliquid"] = "replay"
    guard: Literal["real", "noop"] = "real"

    # The per-adapter configs (each defined in its adapter's package).
    sqlite: SQLiteStoreConfig = SQLiteStoreConfig()
    postgres: PostgresStoreConfig = PostgresStoreConfig()
    replay: ReplayFeedConfig | None = None
    hyperliquid: HyperliquidConfig = HyperliquidConfig()
    paper: PaperExchangeConfig = PaperExchangeConfig()
    kafka: KafkaBusConfig = KafkaBusConfig()

    strategies: list[StrategyConfig] = Field(default_factory=list)
    engine: EngineConfig = EngineConfig()

    leverage: dict[str, LeverageSpec] = Field(default_factory=dict)
    """Per-symbol leverage and margin mode, for paper and live (ADR-0044 §2).

    It holds only the symbols the operator named. ``resolve_leverage`` in
    ``build.py`` fills in the rest."""

    limits: PreTradeLimits = NO_LIMITS
    """The pre-trade caps the real guard enforces (ADR-0051). Off unless set."""

    @model_validator(mode="after")
    def _the_selected_feed_needs_its_config(self) -> Self:
        if self.feed == "replay" and self.replay is None:
            raise ValueError("feed='replay' needs a tick file: set TICKWRIGHT_REPLAY__PATH")
        if self.feed == "hyperliquid" and not self.hyperliquid.symbols:
            raise ValueError(
                "feed='hyperliquid' needs at least one symbol: set TICKWRIGHT_HYPERLIQUID__SYMBOLS"
            )
        if self.exchange == "hyperliquid" and self.hyperliquid.signing_key is None:
            raise ValueError(
                "exchange='hyperliquid' needs a signing key: "
                "set TICKWRIGHT_HYPERLIQUID__SIGNING_KEY"
            )
        if self.exchange == "paper" and self.paper.genesis_collateral is None:
            # Paper has no venue to ask for an opening balance (ADR-0042 §1). A
            # required field on ``PaperExchangeConfig`` would demand it from a live
            # run too, so the check is here.
            raise ValueError(
                "exchange='paper' needs a starting collateral: "
                "set TICKWRIGHT_PAPER__GENESIS_COLLATERAL"
            )
        return self

    @model_validator(mode="after")
    def _limits_need_the_real_guard(self) -> Self:
        if self.guard == "noop" and self.limits != NO_LIMITS:
            # A limit that is set but never enforced is worse than no limit
            # (ADR-0051), so the run does not start. Any limits block counts,
            # even an empty one, so a cap added later needs no edit here.
            raise ValueError(
                "limits need guard='real': set TICKWRIGHT_GUARD=real or remove TICKWRIGHT_LIMITS"
            )
        return self

    @model_validator(mode="after")
    def _no_two_strategies_may_share_one_id(self) -> Self:
        """Refuse duplicate ids, and name them all at once (ADR-0018).

        ``StrategyHost.register`` refuses them too, but by then the store and the
        venue exist. This must run before the symbol check below. Otherwise two
        ``alpha`` entries on one symbol read as ``alpha`` clashing with ``alpha``.
        """
        counts = Counter(strategy.strategy_id for strategy in self.strategies)
        duplicates = [strategy_id for strategy_id, count in counts.items() if count > 1]
        if duplicates:
            raise ValueError("duplicate strategy_id declared: " + ", ".join(duplicates))
        return self

    @model_validator(mode="after")
    def _no_two_strategies_may_declare_one_symbol(self) -> Self:
        """Refuse a symbol two strategies declare, and name every clash (ADR-0034).

        ``StrategyHost.register`` refuses it too, but by then a typo has already
        created a database file or a live signing exchange. A refused strategy
        claims nothing, so each clash is checked only against real owners.
        """
        ownership = SymbolOwnership()
        refusals: list[str] = []
        for strategy in self.strategies:
            symbols = tuple(strategy.symbols)
            refusal = ownership.refusal(strategy.strategy_id, symbols=symbols)
            if refusal is None:
                ownership = ownership.claim(strategy.strategy_id, symbols=symbols)
            else:
                refusals.append(refusal)
        if refusals:
            raise ValueError("\n".join(refusals))
        return self

    @property
    def traded_symbols(self) -> tuple[str, ...]:
        """The symbols the strategies declare, in order and without duplicates.

        This is what the process can place orders on. It is not the feed's symbol
        list, which may hold symbols nothing trades (ADR-0044 §3).
        """
        return tuple(
            dict.fromkeys(symbol for strategy in self.strategies for symbol in strategy.symbols)
        )

    @model_validator(mode="after")
    def _every_leverage_entry_must_name_a_traded_symbol(self) -> Self:
        """Refuse leverage for a symbol no strategy trades (ADR-0044 §3).

        It is almost always a typo. The operator would believe a symbol has the
        leverage they set, while it still runs at the ``1x`` default.
        """
        dead = sorted(set(self.leverage) - set(self.traded_symbols))
        if dead:
            raise ValueError(
                "leverage names symbols no configured strategy trades: "
                f"{', '.join(dead)} — set TICKWRIGHT_LEVERAGE to traded symbols only"
            )
        return self

    @model_validator(mode="after")
    def _every_limits_entry_must_name_a_traded_symbol(self) -> Self:
        # A typo in a symbol name leaves the traded symbol with no cap, and a
        # limit that is set but not enforced is worse than no limit (ADR-0051).
        dead = sorted(set(self.limits.symbols) - set(self.traded_symbols))
        if dead:
            raise ValueError(
                f"limits name symbols no configured strategy trades: {', '.join(dead)}. "
                "Set TICKWRIGHT_LIMITS to traded symbols only"
            )
        return self

    def secrets(self) -> tuple[str, ...]:
        """Every secret value this config carries, for log redaction (ADR-0020).

        Add any new secret field here, or the logs can print it.
        """
        key = self.hyperliquid.signing_key
        return (key.get_secret_value(),) if key is not None else ()


class AppSettings(AppConfig, BaseSettings):
    """``AppConfig`` read from the environment and ``.env``.

    Nested fields use ``__``, e.g. ``TICKWRIGHT_REPLAY__PATH=ticks.jsonl``. In
    ``src``, only ``app/cli.py`` may build it. It stays out of ``__all__``, so nothing
    else reads the environment by accident (issue #71).
    """

    model_config = SettingsConfigDict(
        env_prefix="TICKWRIGHT_",
        env_nested_delimiter="__",
        env_file=".env",
        env_file_encoding="utf-8",
    )
