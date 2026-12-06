"""Data contracts for wind turbine index parity reconciliation reports."""

from __future__ import annotations

import dataclasses
from typing import Any


@dataclasses.dataclass(frozen=True)
class ParityDiscrepancy:
    code: str
    turbine_id: str
    message: str


@dataclasses.dataclass(frozen=True)
class WindParityReport:
    report_key: str
    epoch_label: str
    snapshot_hash: str
    consistent: bool
    online_turbine_count: int
    evicted_count: int
    aggregate_mw: float
    matched_slots_checked: int
    discrepancies: tuple[ParityDiscrepancy, ...]
    checked_ts: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "report_key": self.report_key,
            "epoch_label": self.epoch_label,
            "snapshot_hash": self.snapshot_hash,
            "consistent": self.consistent,
            "online_turbine_count": self.online_turbine_count,
            "evicted_count": self.evicted_count,
            "aggregate_mw": self.aggregate_mw,
            "matched_slots_checked": self.matched_slots_checked,
            "discrepancies": [
                {"code": d.code, "turbine_id": d.turbine_id, "message": d.message}
                for d in self.discrepancies
            ],
            "checked_ts": self.checked_ts,
        }
