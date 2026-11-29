"""Driver registry. A new site is a new module here, added to DRIVERS."""

from .base import Driver, LoginRequired, LoginState, ToolError, ToolSpec
from .educamos import EducamosDriver

DRIVERS: dict[str, type[Driver]] = {d.name: d for d in (EducamosDriver,)}

__all__ = ["DRIVERS", "Driver", "LoginRequired", "LoginState", "ToolError", "ToolSpec"]
