"""A tiny shop used by the tests."""
from .cart import Cart
from .pricing import *  # noqa: F403

__all__ = ["Cart", "total"]
