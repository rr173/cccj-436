"""RailGuard — consist-protection service and post-journey refunds."""

from .service import RailService, ServiceError
from .store import JsonStore, StoreError
from .solver_types import SolverError
from .refund import RefundService, RefundError, TerminalClient

__all__ = ["RailService", "ServiceError", "JsonStore", "StoreError",
           "SolverError", "RefundService", "RefundError", "TerminalClient"]
__version__ = "1.1.0"
