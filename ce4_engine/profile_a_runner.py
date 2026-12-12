"""First-Class Profile A (Metered API Lane) Runner & Circuit Breaker.

Hardened:
- Fails CLOSED by default: `explicit_owner_opt_in: bool = False`.
- Hard per-task USD spend cap (`budget_usd`), checked BEFORE and AFTER each turn.
- Retries strictly on `METERED_API_FAILOVER_HTTP_STATUSES` (429/5xx); NEVER on 400/401/403.
- Includes real `httpx` JSON transport helper alongside injectable transport seam.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import httpx

from ce4_core.launch_invariants import (
    METERED_API_FAILOVER_HTTP_STATUSES,
    enforce_no_silent_paid_failover,
)


class ProfileABudgetExceeded(RuntimeError):
    """Raised when a metered Profile A task reaches or exceeds its per-task USD budget."""


class ProfileATransportError(RuntimeError):
    """Raised on non-retryable HTTP errors (400/401/403) or exhausted retry circuit breaker."""

    def __init__(self, message: str, *, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class ApiTurnResponse:
    status_code: int
    body: dict[str, Any]
    cost_usd: Decimal


def make_httpx_transport(
    *,
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str] | None = None,
    timeout_seconds: float = 30.0,
) -> Callable[[int], ApiTurnResponse]:
    """Real HTTP transport for Profile A metered API calls (parses X-Cost-USD or JSON cost_usd)."""

    def _call(_attempt: int) -> ApiTurnResponse:
        with httpx.Client(timeout=timeout_seconds) as client:
            resp = client.post(url, json=payload, headers=headers or {})
        try:
            body = resp.json()
        except Exception:
            body = {"raw": resp.text}
        cost_raw = resp.headers.get("X-Cost-USD") or body.get("cost_usd", "0")
        return ApiTurnResponse(
            status_code=resp.status_code,
            body=body if isinstance(body, dict) else {"data": body},
            cost_usd=Decimal(str(cost_raw)),
        )

    return _call


@dataclass
class ProfileASession:
    task_id: str
    model: str
    budget_usd: Decimal
    source_profile: str = "A"
    explicit_owner_opt_in: bool = False
    max_retries: int = 2
    spent_usd: Decimal = field(default_factory=lambda: Decimal("0"))
    attempts: int = 0

    def __post_init__(self) -> None:
        if self.budget_usd <= Decimal("0"):
            raise ValueError(f"Profile A budget_usd must be > 0, got {self.budget_usd}")
        enforce_no_silent_paid_failover(
            source_profile=self.source_profile,
            target_profile="A",
            explicit_owner_opt_in=self.explicit_owner_opt_in,
        )

    def call_turn(
        self,
        transport: Callable[[int], ApiTurnResponse],
    ) -> ApiTurnResponse:
        """Execute one metered API turn with hard budget cap and 429/5xx-only circuit breaker."""
        if self.spent_usd >= self.budget_usd:
            raise ProfileABudgetExceeded(
                f"task {self.task_id} exhausted Profile A budget ({self.spent_usd} >= {self.budget_usd} USD)"
            )

        last_status = 0
        for attempt in range(self.max_retries + 1):
            self.attempts += 1
            resp = transport(attempt)
            last_status = resp.status_code
            self.spent_usd += resp.cost_usd
            if self.spent_usd > self.budget_usd:
                raise ProfileABudgetExceeded(
                    f"task {self.task_id} crossed Profile A cap ({self.spent_usd} > {self.budget_usd} USD)"
                )
            if 200 <= resp.status_code < 300:
                return resp
            if resp.status_code in METERED_API_FAILOVER_HTTP_STATUSES:
                if attempt < self.max_retries:
                    continue
                raise ProfileATransportError(
                    f"Profile A circuit breaker open after {attempt + 1} attempts (HTTP {resp.status_code})",
                    status_code=resp.status_code,
                )
            raise ProfileATransportError(
                f"non-retryable Profile A client/auth error HTTP {resp.status_code}",
                status_code=resp.status_code,
            )

        raise ProfileATransportError(f"Profile A failed with HTTP {last_status}", status_code=last_status)
