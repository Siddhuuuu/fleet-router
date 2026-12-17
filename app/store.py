"""Defensive CSV loader and thread-safe in-memory fleet state store."""
from __future__ import annotations

import csv
import hashlib
import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from pydantic import ValidationError

from app.models import (
    Assignment,
    AssignmentStatus,
    BatchOrderResult,
    BatchRouteResponse,
    BlockingRule,
    DataWarning,
    DepotCode,
    Driver,
    LicenceClass,
    OrderIn,
    Truck,
    TruckStatus,
)
from app.routing import batch_sort_key, find_best_pair

logger = logging.getLogger(__name__)

REQUIRED_DRIVER_COLS = {
    "driver_id", "name", "licence_class", "hazmat_certified",
    "depot", "hours_driven_today", "on_duty", "rating",
}
REQUIRED_TRUCK_COLS = {
    "truck_id", "type", "capacity_kg", "capacity_m3",
    "gvw_kg", "refrigerated", "hazmat_approved", "depot", "status",
}


class AssignmentNotFoundError(Exception):
    def __init__(self, order_id: str) -> None:
        self.order_id = order_id
        super().__init__(f"Assignment for order '{order_id}' not found.")


class InvalidTransitionError(Exception):
    def __init__(self, order_id: str, status: AssignmentStatus, action: str) -> None:
        self.order_id = order_id
        self.status = status
        super().__init__(f"Cannot {action} order '{order_id}' with status '{status.value}'.")


class OrderConflictError(Exception):
    def __init__(self, order_id: str) -> None:
        self.order_id = order_id
        super().__init__(
            f"Order '{order_id}' already exists with a different payload. "
            "Use a unique order_id or retry with the exact original payload."
        )


def _parse_bool(raw: Optional[str], field: str) -> bool:
    val = (raw or "").strip().lower()
    if val == "true":
        return True
    if val == "false":
        return False
    raise ValueError(f"Invalid boolean '{raw}' for '{field}'")


def _require_non_empty(raw: Optional[str], field: str) -> str:
    val = (raw or "").strip()
    if not val:
        raise ValueError(f"Missing or empty '{field}'")
    return val


def _order_fingerprint(order: OrderIn) -> str:
    canonical = json.dumps(order.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def load_fleet_csvs(
    data_dir: Path,
) -> Tuple[Dict[str, Driver], Dict[str, Truck], List[DataWarning]]:
    """Load drivers.csv and trucks.csv defensively, quarantining bad or duplicate rows."""
    drivers: Dict[str, Driver] = {}
    trucks: Dict[str, Truck] = {}
    warnings: List[DataWarning] = []

    with (data_dir / "drivers.csv").open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        if not reader.fieldnames or not REQUIRED_DRIVER_COLS.issubset(set(reader.fieldnames)):
            missing = sorted(REQUIRED_DRIVER_COLS - set(reader.fieldnames or []))
            raise ValueError(f"drivers.csv missing columns: {missing}")

        for row_num, row in enumerate(reader, start=2):
            did = (row.get("driver_id") or "").strip()
            try:
                did = _require_non_empty(did, "driver_id")
                if did in drivers:
                    raise ValueError(f"Duplicate driver_id '{did}'")
                drivers[did] = Driver(
                    driver_id=did,
                    name=_require_non_empty(row.get("name"), "name"),
                    licence_class=LicenceClass(_require_non_empty(row.get("licence_class"), "licence_class").upper()),
                    hazmat_certified=_parse_bool(row.get("hazmat_certified"), "hazmat_certified"),
                    depot=DepotCode(_require_non_empty(row.get("depot"), "depot").upper()),
                    hours_driven_today=float(_require_non_empty(row.get("hours_driven_today"), "hours_driven_today")),
                    on_duty=_parse_bool(row.get("on_duty"), "on_duty"),
                    rating=float(_require_non_empty(row.get("rating"), "rating")),
                )
            except (ValueError, ValidationError) as exc:
                warnings.append(
                    DataWarning(file="drivers.csv", row_number=row_num, identifier=did or None, reason=str(exc))
                )
                logger.warning("Skipped drivers.csv row %d: %s", row_num, exc)

    with (data_dir / "trucks.csv").open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        if not reader.fieldnames or not REQUIRED_TRUCK_COLS.issubset(set(reader.fieldnames)):
            missing = sorted(REQUIRED_TRUCK_COLS - set(reader.fieldnames or []))
            raise ValueError(f"trucks.csv missing columns: {missing}")

        for row_num, row in enumerate(reader, start=2):
            tid = (row.get("truck_id") or "").strip()
            try:
                tid = _require_non_empty(tid, "truck_id")
                if tid in trucks:
                    raise ValueError(f"Duplicate truck_id '{tid}'")
                trucks[tid] = Truck(
                    truck_id=tid,
                    type=_require_non_empty(row.get("type"), "type").lower(),
                    capacity_kg=float(_require_non_empty(row.get("capacity_kg"), "capacity_kg")),
                    capacity_m3=float(_require_non_empty(row.get("capacity_m3"), "capacity_m3")),
                    gvw_kg=float(_require_non_empty(row.get("gvw_kg"), "gvw_kg")),
                    refrigerated=_parse_bool(row.get("refrigerated"), "refrigerated"),
                    hazmat_approved=_parse_bool(row.get("hazmat_approved"), "hazmat_approved"),
                    depot=DepotCode(_require_non_empty(row.get("depot"), "depot").upper()),
                    status=TruckStatus(_require_non_empty(row.get("status"), "status").lower()),
                )
            except (ValueError, ValidationError) as exc:
                warnings.append(
                    DataWarning(file="trucks.csv", row_number=row_num, identifier=tid or None, reason=str(exc))
                )
                logger.warning("Skipped trucks.csv row %d: %s", row_num, exc)

    return drivers, trucks, warnings


class FleetStore:
    """Thread-safe in-memory state store for drivers, trucks, assignments, and idempotency."""

    def __init__(self, data_dir: Path) -> None:
        self._lock = threading.Lock()
        self._drivers, self._trucks, self.warnings = load_fleet_csvs(data_dir)
        self._assignments: Dict[str, Assignment] = {}
        self._fingerprints: Dict[str, str] = {}

    def _snapshot(self, assignment: Assignment, *, replay: bool = False) -> Assignment:
        return assignment.model_copy(
            update={
                "driver": self._drivers[assignment.driver.driver_id].model_copy(),
                "truck": self._trucks[assignment.truck.truck_id].model_copy(),
                "idempotent_replay": replay,
            }
        )

    def list_drivers(
        self, *, available_only: bool = False, depot: Optional[DepotCode] = None
    ) -> List[Driver]:
        with self._lock:
            items = list(self._drivers.values())
            if available_only:
                items = [d for d in items if d.available_for_assignment]
            if depot is not None:
                items = [d for d in items if d.depot == depot]
            return [d.model_copy() for d in items]

    def list_trucks(
        self, *, available_only: bool = False, depot: Optional[DepotCode] = None
    ) -> List[Truck]:
        with self._lock:
            items = list(self._trucks.values())
            if available_only:
                items = [t for t in items if t.available_for_assignment]
            if depot is not None:
                items = [t for t in items if t.depot == depot]
            return [t.model_copy() for t in items]

    def list_assignments(
        self, *, status: Optional[AssignmentStatus] = None
    ) -> List[Assignment]:
        with self._lock:
            items = list(self._assignments.values())
            if status is not None:
                items = [a for a in items if a.status == status]
            return [self._snapshot(a) for a in items]

    def get_assignment(self, order_id: str) -> Assignment:
        with self._lock:
            assignment = self._assignments.get(order_id)
            if assignment is None:
                raise AssignmentNotFoundError(order_id)
            return self._snapshot(assignment)

    def route_order(
        self, order: OrderIn
    ) -> Tuple[str, Optional[Assignment], List[BlockingRule], str]:
        """Atomically route one order. Returns (outcome, assignment, blocking_rules, summary)."""
        fp = _order_fingerprint(order)

        with self._lock:
            existing = self._assignments.get(order.order_id)
            if existing is not None and existing.status in (
                AssignmentStatus.ACTIVE,
                AssignmentStatus.COMPLETED,
            ):
                if self._fingerprints.get(order.order_id) != fp:
                    raise OrderConflictError(order.order_id)
                return "replayed", self._snapshot(existing, replay=True), [], existing.reason

            decision = find_best_pair(
                order, list(self._drivers.values()), list(self._trucks.values())
            )
            if not decision.ok or decision.selected is None:
                return "unroutable", None, decision.blocking_rules, decision.summary

            best = decision.selected
            now = _utc_now()

            # Reserve both resources inside the same lock
            driver = self._drivers[best.driver.driver_id]
            truck = self._trucks[best.truck.truck_id]
            driver.current_order_id = order.order_id
            truck.current_order_id = order.order_id

            assignment = Assignment(
                order_id=order.order_id,
                customer=order.customer,
                status=AssignmentStatus.ACTIVE,
                depot=best.depot,
                driver=driver.model_copy(),
                truck=truck.model_copy(),
                depot_to_pickup_km=best.depot_to_pickup_km,
                pickup_to_drop_km=best.pickup_to_drop_km,
                distance_km=best.total_distance_km,
                estimated_hours=best.estimated_hours,
                reason=best.reason,
                score_breakdown=best.score_breakdown,
                created_at=now,
                updated_at=now,
            )
            self._assignments[order.order_id] = assignment
            self._fingerprints[order.order_id] = fp
            return "routed", assignment.model_copy(deep=True), [], best.reason

    def route_batch(self, raw_orders: List[Dict[str, Any]]) -> BatchRouteResponse:
        """Validate each order, sort valid ones by priority & scarcity, and route sequentially."""
        valid: List[Tuple[int, OrderIn]] = []
        results: Dict[int, BatchOrderResult] = {}

        for idx, raw in enumerate(raw_orders):
            raw_id = (
                str(raw.get("order_id"))
                if isinstance(raw, dict) and raw.get("order_id") is not None
                else None
            )
            try:
                valid.append((idx, OrderIn.model_validate(raw)))
            except ValidationError as exc:
                msg = "; ".join(
                    f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}"
                    for e in exc.errors()
                )
                results[idx] = BatchOrderResult(
                    input_index=idx, order_id=raw_id, outcome="invalid", error=msg
                )

        valid.sort(key=lambda pair: batch_sort_key(pair[1], pair[0]))

        counts = {
            "routed": 0,
            "replayed": 0,
            "unroutable": 0,
            "conflict": 0,
            "invalid": len(results),
        }
        for rank, (orig_idx, order) in enumerate(valid, start=1):
            try:
                outcome, assignment, blockers, summary = self.route_order(order)
            except OrderConflictError as exc:
                counts["conflict"] += 1
                results[orig_idx] = BatchOrderResult(
                    input_index=orig_idx,
                    processing_rank=rank,
                    order_id=order.order_id,
                    outcome="conflict",
                    error=str(exc),
                )
                continue

            counts[outcome] += 1
            results[orig_idx] = BatchOrderResult(
                input_index=orig_idx,
                processing_rank=rank,
                order_id=order.order_id,
                outcome=outcome,
                assignment=assignment,
                blocking_rules=blockers,
                error=summary if outcome == "unroutable" else None,
            )

        return BatchRouteResponse(
            total_submitted=len(raw_orders),
            routed_count=counts["routed"],
            replayed_count=counts["replayed"],
            unroutable_count=counts["unroutable"],
            conflict_count=counts["conflict"],
            invalid_count=counts["invalid"],
            ordering_strategy=(
                "express first -> specialized (reefer+hazmat > hazmat > reefer > plain) "
                "-> largest capacity footprint -> longest trip distance"
            ),
            results=[results[i] for i in range(len(raw_orders))],
        )

    def cancel_assignment(self, order_id: str) -> Assignment:
        with self._lock:
            assignment = self._assignments.get(order_id)
            if assignment is None:
                raise AssignmentNotFoundError(order_id)
            if assignment.status != AssignmentStatus.ACTIVE:
                raise InvalidTransitionError(order_id, assignment.status, "cancel")

            self._drivers[assignment.driver.driver_id].current_order_id = None
            self._trucks[assignment.truck.truck_id].current_order_id = None

            now = _utc_now()
            updated = assignment.model_copy(
                update={
                    "status": AssignmentStatus.CANCELLED,
                    "updated_at": now,
                    "cancelled_at": now,
                }
            )
            self._assignments[order_id] = updated
            return self._snapshot(updated)

    def complete_assignment(self, order_id: str) -> Assignment:
        with self._lock:
            assignment = self._assignments.get(order_id)
            if assignment is None:
                raise AssignmentNotFoundError(order_id)
            if assignment.status != AssignmentStatus.ACTIVE:
                raise InvalidTransitionError(order_id, assignment.status, "complete")

            driver = self._drivers[assignment.driver.driver_id]
            truck = self._trucks[assignment.truck.truck_id]
            driver.current_order_id = None
            truck.current_order_id = None
            driver.hours_driven_today = round(
                driver.hours_driven_today + assignment.estimated_hours, 2
            )

            now = _utc_now()
            updated = assignment.model_copy(
                update={
                    "status": AssignmentStatus.COMPLETED,
                    "updated_at": now,
                    "completed_at": now,
                }
            )
            self._assignments[order_id] = updated
            return self._snapshot(updated)