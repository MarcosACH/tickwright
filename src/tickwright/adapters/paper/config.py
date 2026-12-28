"""``PaperExchange`` config. Only the composition root reads it (ADR-0032)."""

from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field

from tickwright.domain import InstrumentSpec

from .fill_model import StochasticParams

DEFAULT_ACCOUNT_LABEL = "default"
"""The account label when the operator names none.

``PaperExchange``'s constructor uses it too. Two different defaults would open
two different ledgers (ADR-0042 §5)."""


class PaperExchangeConfig(BaseModel):
    """The paper venue's instruments, fill model and account (ADR-0012, ADR-0031).

    ``fill_model`` picks the model. Only ``stochastic`` reads ``seed`` and the
    ``stochastic`` knobs. At their defaults it fills like ``immediate``.
    """

    instrument_specs: dict[str, InstrumentSpec] = Field(default_factory=dict)
    """The instruments paper can trade. On live these come from the venue (ADR-0031).

    Empty is legal, because a run with no strategies is. But ``start()`` refuses a
    strategy-traded symbol that has no spec here (ADR-0044 §9).
    """

    fill_model: Literal["immediate", "stochastic"] = "immediate"
    seed: int = 0
    stochastic: StochasticParams = StochasticParams()

    genesis_collateral: Decimal | None = Field(default=None, gt=0)
    """The paper account's opening cash (ADR-0042 §1).

    ``None`` means unset. ``AppConfig`` refuses it when the paper venue is
    selected. It is not required here, because that would force a paper number
    onto a live run.

    ``gt=0`` checks the input only. Free margin can still go negative at runtime
    (ADR-0040 §7)."""

    account_label: str = Field(default=DEFAULT_ACCOUNT_LABEL, pattern=r"^[a-z0-9_]{1,32}$")
    """The label in the ``paper-<label>`` account id (ADR-0042 §5).

    It has no hyphen, so a paper id always has two parts and a live id three.
    Never derive it from the machine, such as the hostname, the user or the time.
    Two runs of one config must open the same account."""
