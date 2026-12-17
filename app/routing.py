"""Pure, stateless routing engine: haversine, 8 hard rules, scoring, and batch priority."""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from app.models import (
    BlockingRule,
    DepotCode,
    Driver,
    LicenceClass,
    OrderIn,
    Priority,
    ScoreBreakdown,
    Truck,
)

EARTH_RADIUS_KM = 6371.0
AVG_SPEED_KMH = 40.0
HANDLING_HOURS = 0.5
MAX_DAILY_HOURS = 9.0
MAX_PICKUP_KM = 100.0
HMV_GVW_LIMIT_KG = 7500.0
EPS = 1e-9

DEPOT_COORDS: Dict[DepotCode, Tuple[float, float]] = {
    DepotCode.DEL: (28.6139, 77.2090),
    DepotCode.BOM: (19.0760, 72.8777),
    DepotCode.BLR: (12.9716, 77.5946),
    DepotCode.HYD: (17.3850, 78.4867),
}

# Scoring weights sum to 100 for each priority tier
WEIGHTS = {
    Priority.STANDARD: {
        "capacity_fit": 35.0,
        "resource_conservation": 25.0,
        "driver_rating": 15.0,
        "depot_proximity": 15.0,
        "workload_balance": 10.0,
    },
    Priority.EXPRESS: {
        "capacity_fit": 25.0,
        "resource_conservation": 20.0,
        "driver_rating": 35.0,
        "depot_proximity": 10.0,
        "workload_balance": 10.0,
    },
}


@dataclass(frozen=True)
class Candidate:
    driver: Driver
    truck: Truck
    depot: DepotCode
    depot_to_pickup_km: float
    pickup_to_drop_km: float
    total_distance_km: float
    estimated_hours: float
    score_breakdown: ScoreBreakdown
    reason: str


@dataclass(frozen=True)
class RoutingDecision:
    selected: Optional[Candidate]
    blocking_rules: List[BlockingRule]
    summary: str

    @property
    def ok(self) -> bool:
        return self.selected is not None


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in km (Earth radius = 6,371 km)."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    a = min(1.0, max(0.0, a))
    return 2.0 * EARTH_RADIUS_KM * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))


def estimate_trip(depot: DepotCode, order: OrderIn) -> Tuple[float, float, float, float]:
    """Return (depot_to_pickup_km, pickup_to_drop_km, total_km, estimated_hours)."""
    d_lat, d_lon = DEPOT_COORDS[depot]
    d_pick = haversine_km(d_lat, d_lon, order.pickup_lat, order.pickup_lon)
    d_drop = haversine_km(order.pickup_lat, order.pickup_lon, order.drop_lat, order.drop_lon)
    total_km = d_pick + d_drop
    hours = (total_km / AVG_SPEED_KMH) + HANDLING_HOURS
    return d_pick, d_drop, total_km, hours


def _filter_trucks(
    depot: DepotCode, trucks: Sequence[Truck], order: OrderIn
) -> Tuple[List[Truck], Optional[BlockingRule]]:
    """Apply truck hard rules (1, 2, 3, 4a) and return eligible trucks or the blocking rule."""
    avail = [t for t in trucks if t.available_for_assignment]
    if not avail:
        return [], BlockingRule(
            rule_number=1,
            rule_code="NO_AVAILABLE_TRUCK",
            depot=depot.value,
            reason=f"Depot {depot.value} has no available trucks (all assigned or in maintenance).",
        )

    cap_ok = [
        t
        for t in avail
        if t.capacity_kg + EPS >= order.weight_kg and t.capacity_m3 + EPS >= order.volume_m3
    ]
    if not cap_ok:
        max_kg = max(t.capacity_kg for t in avail)
        max_m3 = max(t.capacity_m3 for t in avail)
        return [], BlockingRule(
            rule_number=2,
            rule_code="INSUFFICIENT_TRUCK_CAPACITY",
            depot=depot.value,
            reason=(
                f"Depot {depot.value} has no available truck for {order.weight_kg:.1f} kg / "
                f"{order.volume_m3:.1f} m3 (largest available: {max_kg:.1f} kg / {max_m3:.1f} m3)."
            ),
        )

    if order.temp_controlled:
        cap_ok = [t for t in cap_ok if t.refrigerated]
        if not cap_ok:
            return [], BlockingRule(
                rule_number=3,
                rule_code="NO_REFRIGERATED_TRUCK",
                depot=depot.value,
                reason=f"Order requires refrigeration, but depot {depot.value} has no available reefer with enough capacity.",
            )

    if order.hazmat:
        cap_ok = [t for t in cap_ok if t.hazmat_approved]
        if not cap_ok:
            return [], BlockingRule(
                rule_number=4,
                rule_code="NO_HAZMAT_TRUCK",
                depot=depot.value,
                reason=f"Order is hazmat, but depot {depot.value} has no available hazmat-approved truck meeting all requirements.",
            )

    return cap_ok, None


def _filter_drivers(
    depot: DepotCode,
    drivers: Sequence[Driver],
    order: OrderIn,
    est_hours: float,
    total_km: float,
) -> Tuple[List[Driver], Optional[BlockingRule]]:
    """Apply driver hard rules (1, 4b, 7) and return eligible drivers or the blocking rule."""
    avail = [d for d in drivers if d.available_for_assignment]
    if not avail:
        return [], BlockingRule(
            rule_number=1,
            rule_code="NO_AVAILABLE_DRIVER",
            depot=depot.value,
            reason=f"Depot {depot.value} has no on-duty unassigned drivers.",
        )

    if order.hazmat:
        avail = [d for d in avail if d.hazmat_certified]
        if not avail:
            return [], BlockingRule(
                rule_number=4,
                rule_code="NO_HAZMAT_DRIVER",
                depot=depot.value,
                reason=f"Order is hazmat, but depot {depot.value} has no available hazmat-certified drivers.",
            )

    hours_ok = [
        d for d in avail if d.hours_driven_today + est_hours <= MAX_DAILY_HOURS + EPS
    ]
    if not hours_ok:
        max_rem = max(max(0.0, MAX_DAILY_HOURS - d.hours_driven_today) for d in avail)
        return [], BlockingRule(
            rule_number=7,
            rule_code="DRIVER_HOURS_EXCEEDED",
            depot=depot.value,
            reason=(
                f"Trip from depot {depot.value} takes {est_hours:.2f}h ({total_km:.1f} km), "
                f"exceeding the {MAX_DAILY_HOURS:.0f}h daily limit for all eligible drivers "
                f"(max remaining: {max_rem:.2f}h)."
            ),
        )

    return hours_ok, None


def _score_pair(
    order: OrderIn,
    driver: Driver,
    truck: Truck,
    d_pick: float,
    est_hours: float,
    total_candidates: int,
) -> Tuple[ScoreBreakdown, str]:
    """Score a valid (driver, truck) pair on a 0-100 scale and explain the choice."""
    w = WEIGHTS[order.priority]

    # 1. Right-sizing: prefer high capacity utilization so big trucks aren't wasted on small parcels
    w_util = order.weight_kg / truck.capacity_kg
    v_util = order.volume_m3 / truck.capacity_m3
    capacity_pts = w["capacity_fit"] * min(1.0, max(w_util, v_util))

    # 2. Resource conservation: keep scarce specialized assets free for orders that need them.
    #    HMV driver scarcity applies whenever an HMV driver is used (not conditioned on truck GVW)
    #    so the scorer never upsizes a truck just to erase an HMV penalty.
    conservation = 1.0
    over_allocated: List[str] = []
    if truck.refrigerated and not order.temp_controlled:
        conservation -= 0.50
        over_allocated.append("refrigerated truck")
    if truck.hazmat_approved and not order.hazmat:
        conservation -= 0.25
        over_allocated.append("hazmat truck")
    if driver.hazmat_certified and not order.hazmat:
        conservation -= 0.35
        over_allocated.append("hazmat driver")
    if driver.licence_class == LicenceClass.HMV:
        conservation -= 0.15
        if truck.gvw_kg <= HMV_GVW_LIMIT_KG:
            over_allocated.append("HMV licence")
    conservation_pts = w["resource_conservation"] * max(0.0, conservation)

    # 3. Driver rating (normalized 1.0..5.0 -> 0..1)
    rating_pts = w["driver_rating"] * ((driver.rating - 1.0) / 4.0)

    # 4. Depot proximity (shorter empty deadhead to pickup is better)
    proximity_pts = w["depot_proximity"] * max(0.0, 1.0 - (d_pick / MAX_PICKUP_KM))

    # 5. Workload balance (prefer drivers with more remaining daily headroom)
    remaining_after = max(0.0, MAX_DAILY_HOURS - (driver.hours_driven_today + est_hours))
    balance_pts = w["workload_balance"] * (remaining_after / MAX_DAILY_HOURS)

    total = capacity_pts + conservation_pts + rating_pts + proximity_pts + balance_pts
    breakdown = ScoreBreakdown(
        total_score=round(total, 2),
        capacity_fit=round(capacity_pts, 2),
        resource_conservation=round(conservation_pts, 2),
        driver_rating=round(rating_pts, 2),
        depot_proximity=round(proximity_pts, 2),
        workload_balance=round(balance_pts, 2),
        candidates_evaluated=total_candidates,
    )

    reason_parts = [
        f"Assigned {truck.truck_id} ({truck.type}, {w_util * 100:.0f}% wt / {v_util * 100:.0f}% vol) "
        f"+ {driver.driver_id} ({driver.name}, rating {driver.rating:.1f}, {driver.licence_class.value}, "
        f"{driver.hours_driven_today:.1f}h driven) from {truck.depot.value} ({d_pick:.1f} km to pickup)."
    ]
    if order.priority == Priority.EXPRESS:
        reason_parts.append("Express order prioritized driver rating (35% weight).")
    if not over_allocated:
        reason_parts.append("No scarce specialized assets over-allocated.")
    else:
        reason_parts.append(f"Best trade-off despite using unneeded {', '.join(over_allocated)}.")
    reason_parts.append(f"Top of {total_candidates} valid pair(s) (score {breakdown.total_score:.2f}/100).")

    return breakdown, " ".join(reason_parts)


def find_best_pair(
    order: OrderIn,
    drivers: Sequence[Driver],
    trucks: Sequence[Truck],
) -> RoutingDecision:
    """Evaluate all 8 hard rules across depots and return the highest-scoring pair or blockers."""
    # Rule 8: Find depots within 100 km of pickup
    in_range: Dict[DepotCode, Tuple[float, float, float, float]] = {}
    nearest_depot: Optional[DepotCode] = None
    nearest_km = float("inf")

    for depot in DepotCode:
        trip = estimate_trip(depot, order)
        if trip[0] < nearest_km:
            nearest_km, nearest_depot = trip[0], depot
        if trip[0] <= MAX_PICKUP_KM + EPS:
            in_range[depot] = trip

    if not in_range:
        rule = BlockingRule(
            rule_number=8,
            rule_code="PICKUP_OUT_OF_RANGE",
            depot=nearest_depot.value if nearest_depot else None,
            reason=(
                f"Pickup is {nearest_km:.2f} km from nearest depot "
                f"{nearest_depot.value if nearest_depot else 'N/A'} (limit: {MAX_PICKUP_KM:.0f} km)."
            ),
        )
        return RoutingDecision(selected=None, blocking_rules=[rule], summary=rule.reason)

    valid_pairs: List[Tuple[Driver, Truck, DepotCode, float, float, float, float]] = []
    blockers: List[BlockingRule] = []

    # Rule 6 (same depot) is guaranteed by evaluating each depot independently
    for depot, (d_pick, d_drop, total_km, est_hours) in in_range.items():
        depot_trucks = [t for t in trucks if t.depot == depot]
        depot_drivers = [d for d in drivers if d.depot == depot]

        # Evaluate truck and driver sides independently so dispatchers see ALL blocking reasons
        ok_trucks, truck_blocker = _filter_trucks(depot, depot_trucks, order)
        ok_drivers, driver_blocker = _filter_drivers(
            depot, depot_drivers, order, est_hours, total_km
        )

        if truck_blocker:
            blockers.append(truck_blocker)
        if driver_blocker:
            blockers.append(driver_blocker)
        if not ok_trucks or not ok_drivers:
            continue

        # Rule 5: Trucks with GVW > 7,500 kg require an HMV driver
        depot_pairs = [
            (d, t, depot, d_pick, d_drop, total_km, est_hours)
            for t in ok_trucks
            for d in ok_drivers
            if t.gvw_kg <= HMV_GVW_LIMIT_KG or d.licence_class == LicenceClass.HMV
        ]
        if depot_pairs:
            valid_pairs.extend(depot_pairs)
        else:
            blockers.append(
                BlockingRule(
                    rule_number=5,
                    rule_code="NO_HMV_DRIVER",
                    depot=depot.value,
                    reason=(
                        f"Eligible truck(s) at depot {depot.value} exceed {HMV_GVW_LIMIT_KG:.0f} kg GVW "
                        f"and require an HMV licence, but no eligible driver with enough hours holds HMV."
                    ),
                )
            )

    if not valid_pairs:
        return RoutingDecision(
            selected=None,
            blocking_rules=blockers,
            summary=" | ".join(b.reason for b in blockers),
        )

    candidates: List[Candidate] = []
    for driver, truck, depot, d_pick, d_drop, total_km, est_hours in valid_pairs:
        breakdown, reason = _score_pair(
            order, driver, truck, d_pick, est_hours, len(valid_pairs)
        )
        candidates.append(
            Candidate(
                driver=driver,
                truck=truck,
                depot=depot,
                depot_to_pickup_km=round(d_pick, 2),
                pickup_to_drop_km=round(d_drop, 2),
                total_distance_km=round(total_km, 2),
                estimated_hours=round(est_hours, 2),
                score_breakdown=breakdown,
                reason=reason,
            )
        )

    # Deterministic tie-breakers: score desc -> rating desc -> hours asc -> deadhead asc -> capacity asc -> IDs
    candidates.sort(
        key=lambda c: (
            -c.score_breakdown.total_score,
            -c.driver.rating,
            c.driver.hours_driven_today,
            c.depot_to_pickup_km,
            c.truck.capacity_kg,
            c.truck.truck_id,
            c.driver.driver_id,
        )
    )
    best = candidates[0]
    return RoutingDecision(selected=best, blocking_rules=[], summary=best.reason)


def batch_sort_key(order: OrderIn, original_index: int) -> tuple:
    """Process express first, then scarce constraints, then largest loads, then longest trips."""
    express_rank = 0 if order.priority == Priority.EXPRESS else 1
    scarcity_rank = (
        0 if (order.temp_controlled and order.hazmat)
        else 1 if order.hazmat
        else 2 if order.temp_controlled
        else 3
    )
    size_ratio = max(order.weight_kg / 7000.0, order.volume_m3 / 38.0)
    trip_km = haversine_km(
        order.pickup_lat, order.pickup_lon, order.drop_lat, order.drop_lon
    )
    return (express_rank, scarcity_rank, -size_ratio, -trip_km, original_index)