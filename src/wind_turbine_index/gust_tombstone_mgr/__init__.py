"""M3: Gale/gust slot tombstone manager and segment eviction compactor."""

from .contracts import EvictionOutcome, GustTombstone
from .service import GustTombstoneMgrService

__all__ = [
    "GustTombstone",
    "EvictionOutcome",
    "GustTombstoneMgrService",
]
