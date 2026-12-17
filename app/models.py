"""Pydantic models serving as both domain entities and API schemas."""
from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field, computed_field


class LicenceClass(str, Enum):
    LMV = "LMV"
    HMV = "HMV"


class TruckStatus(str, Enum):
    AVAILABLE = "available"
    MAINTENANCE = "maintenance"


class Priority(str, Enum):
    STANDARD = "standard"
    EXPRESS = "express"


class AssignmentStatus(str, Enum):
    ACTIVE = "active"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class DepotCode(str, Enum):
    DEL = "DEL"
    BOM = "BOM"
    BLR = "BLR"
    HYD = "HYD"


class Driver(BaseModel):
    driver_id: str
    name: str
    licence_class: LicenceClass
    hazmat_certified: bool
    depot: DepotCode
    hours_driven_today: float = Field(ge=0.0, le=24.0, allow_inf_nan=False)
    on_duty: bool
    rating: float = Field(ge=1.0, le=5.0, allow_inf_nan=False)
    current_order_id: Optional[str] = None

    @computed_field
    @property
    def remaining_hours_today(self) -> float:
        return round(max(0.0, 9.0 - self.hours_driven_today), 2)

    @computed_field
    @property
    def available_for_assignment(self) -> bool:
        return self.on_duty and self.current_order_id is None


class Truck(BaseModel):
    truck_id: str
    type: str
    capacity_kg: float = Field(gt=0.0, allow_inf_nan=False)
    capacity_m3: float = Field(gt=0.0, allow_inf_nan=False)
    gvw_kg: float = Field(gt=0.0, allow_inf_nan=False)
    refrigerated: bool
    hazmat_approved: bool
    depot: DepotCode
    status: TruckStatus
    current_order_id: Optional[str] = None

    @computed_field
    @property
    def available_for_assignment(self) -> bool:
        return self.status == TruckStatus.AVAILABLE and self.current_order_id is None


class OrderIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    order_id: str = Field(..., min_length=1, max_length=64)
    customer: str = Field(..., min_length=1, max_length=128)
    pickup_lat: float = Field(..., ge=-90.0, le=90.0, allow_inf_nan=False)
    pickup_lon: float = Field(..., ge=-180.0, le=180.0, allow_inf_nan=False)
    drop_lat: float = Field(..., ge=-90.0, le=90.0, allow_inf_nan=False)
    drop_lon: float = Field(..., ge=-180.0, le=180.0, allow_inf_nan=False)
    weight_kg: float = Field(..., gt=0.0, allow_inf_nan=False)
    volume_m3: float = Field(..., gt=0.0, allow_inf_nan=False)
    temp_controlled: bool = False
    hazmat: bool = False
    priority: Priority = Priority.STANDARD


class BatchRouteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    orders: List[Dict[str, Any]] = Field(..., min_length=1, max_length=500)


class BlockingRule(BaseModel):
    rule_number: int
    rule_code: str
    depot: Optional[str] = None
    reason: str


class ScoreBreakdown(BaseModel):
    total_score: float
    capacity_fit: float
    resource_conservation: float
    driver_rating: float
    depot_proximity: float
    workload_balance: float
    candidates_evaluated: int


class Assignment(BaseModel):
    order_id: str
    customer: str
    status: AssignmentStatus
    depot: DepotCode
    driver: Driver
    truck: Truck
    depot_to_pickup_km: float
    pickup_to_drop_km: float
    distance_km: float
    estimated_hours: float
    reason: str
    score_breakdown: ScoreBreakdown
    idempotent_replay: bool = False
    created_at: datetime
    updated_at: datetime
    completed_at: Optional[datetime] = None
    cancelled_at: Optional[datetime] = None


class UnroutableResponse(BaseModel):
    order_id: str
    status: str = "unroutable"
    code: str = "UNROUTABLE_ORDER"
    summary: str
    blocking_rules: List[BlockingRule]


class BatchOrderResult(BaseModel):
    input_index: int
    processing_rank: Optional[int] = None
    order_id: Optional[str] = None
    outcome: str  # routed | replayed | unroutable | conflict | invalid
    assignment: Optional[Assignment] = None
    blocking_rules: List[BlockingRule] = Field(default_factory=list)
    error: Optional[str] = None


class BatchRouteResponse(BaseModel):
    total_submitted: int
    routed_count: int
    replayed_count: int
    unroutable_count: int
    conflict_count: int
    invalid_count: int
    ordering_strategy: str
    results: List[BatchOrderResult]


class DataWarning(BaseModel):
    file: str
    row_number: int
    identifier: Optional[str] = None
    reason: str


class HealthResponse(BaseModel):
    status: str
    drivers_total: int
    drivers_available: int
    trucks_total: int
    trucks_available: int
    active_assignments: int
    data_load_warnings: List[DataWarning]