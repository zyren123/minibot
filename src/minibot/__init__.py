"""Minibot public package."""

from typing import TYPE_CHECKING, Any

__version__ = "0.1.0"

if TYPE_CHECKING:
    from .sdk import Minibot

__all__ = ["Minibot", "__version__"]


def __getattr__(name: str) -> Any:
    if name == "Minibot":
        from .sdk import Minibot

        globals()[name] = Minibot
        return Minibot
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(globals().keys() | set(__all__))
