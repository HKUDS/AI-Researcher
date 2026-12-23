from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .core import MetaChain as MetaChain
    from .types import Agent as Agent
    from .types import Response as Response

__all__ = ["MetaChain", "Agent", "Response"]


def __getattr__(name: str):
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = import_module(".core" if name == "MetaChain" else ".types", __name__)
    value = getattr(module, name)
    globals()[name] = value
    return value
