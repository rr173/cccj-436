"""RailGuard — consist-protection service for passenger-crew staff."""

from .service import RailService, ServiceError
from .store import JsonStore, StoreError
from .solver_types import SolverError

__all__ = ["RailService", "ServiceError", "JsonStore", "StoreError",
           "SolverError"]
__version__ = "1.0.0"
