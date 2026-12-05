"""RailGuard — consist-protection, refunds, and luggage seal handover."""

from .service import RailService, ServiceError
from .store import JsonStore, StoreError
from .solver_types import SolverError
from .refund import RefundService, RefundError, TerminalClient
from .luggage import LuggageService, LuggageError

__all__ = ["RailService", "ServiceError", "JsonStore", "StoreError",
           "SolverError", "RefundService", "RefundError", "TerminalClient",
           "LuggageService", "LuggageError"]
__version__ = "1.2.0"
