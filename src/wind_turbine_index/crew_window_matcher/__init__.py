"""M5: Crew-vessel maintenance window matcher with online softmax and batch invariance."""

from .contracts import CrewDispatchRequest, DispatchEvalSummary, DispatchMatchOutcome, MatchedTurbineSlot
from .service import CrewWindowMatcherService

__all__ = [
    "CrewDispatchRequest",
    "MatchedTurbineSlot",
    "DispatchMatchOutcome",
    "DispatchEvalSummary",
    "CrewWindowMatcherService",
]
