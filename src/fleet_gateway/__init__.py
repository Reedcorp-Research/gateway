"""Fleet Gateway package."""

from .app import create_app
from .errors import GatewayError

__all__ = ["GatewayError", "create_app"]
