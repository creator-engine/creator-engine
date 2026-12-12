"""Minimal check registry for ce4_core checks."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

from ..reporting import CheckResult

CheckCallable = Callable[[Iterable[Path]], CheckResult]


@dataclass(frozen=True)
class CheckDefinition:
    name: str
    frs: tuple[str, ...]
    run: CheckCallable


_REGISTRY: dict[str, CheckDefinition] = {}


def register(name: str, frs: Iterable[str]):
    def _dec(fn: CheckCallable) -> CheckCallable:
        _REGISTRY[name] = CheckDefinition(name=name, frs=tuple(frs), run=fn)
        return fn

    return _dec


def registered_checks() -> dict[str, CheckDefinition]:
    return dict(sorted(_REGISTRY.items()))
