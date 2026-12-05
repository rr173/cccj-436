"""RailGuard — consist-protection, refunds, luggage, and meal catering."""

from .service import RailService, ServiceError
from .store import JsonStore, StoreError
from .solver_types import SolverError
from .refund import RefundService, RefundError, TerminalClient
from .luggage import LuggageService, LuggageError
from .meals import MealService, MealError

__all__ = ["RailService", "ServiceError", "JsonStore", "StoreError",
           "SolverError", "RefundService", "RefundError", "TerminalClient",
           "LuggageService", "LuggageError",
           "MealService", "MealError"]
__version__ = "1.3.0"
