"""End-to-end API tests: endpoints, retries, conflicts, bad input, lifecycle, concurrency, and batch."""
from __future__ import annotations

import concurrent.futures
import csv
from pathlib import Path
from typing import Iterator

import pytest
from fastapi.testclient import TestClient

from app.main import create_app

DATA_DIR = Path(__file__).resolve().parent.parent / "data"


@pytest.fixture()
def client() -> Iterator[TestClient]:
    with TestClient(create_app(DATA_DIR)) as test_client:
        yield test_client


def _order_payload(**overrides) -> dict:
    payload = {
        "order_id": "ORD-101",
        "customer": "Acme Corp",
        "pickup_lat": 28.62,
        "pickup_lon": 77.21,
        "drop_lat": 28.70,
        "drop_lon": 77.25,
        "weight_kg": 450.0,
        "volume_m3": 2.5,
        "temp_controlled": False,
        "hazmat": False,
        "priority": "standard",
    }
    payload.update(overrides)
    return payload


def test_health_and_fleet_filters(client: TestClient):
    h = client.get("/health")
    assert h.status_code == 200
    assert h.json()["drivers_total"] == 30
    assert h.json()["trucks_total"] == 32

    assert len(client.get("/trucks").json()) == 32
    assert len(client.get("/trucks", params={"available_only": True}).json()) == 30

    bom = client.get("/drivers", params={"available_only": True, "depot": "BOM"}).json()
    assert bom and all(d["depot"] == "BOM" and d["available_for_assignment"] for d in bom)


def test_idempotent_retry_and_payload_conflict(client: TestClient):
    payload = _order_payload(order_id="ORD-RETRY")

    r1 = client.post("/orders/route", json=payload)
    assert r1.status_code == 201
    d1 = r1.json()
    assert d1["idempotent_replay"] is False
    assert d1["reason"] and d1["distance_km"] > 0 and d1["estimated_hours"] >= 0.5

    # Exact retry returns 200 with identical driver & truck and no duplicate assignment
    r2 = client.post("/orders/route", json=payload)
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["idempotent_replay"] is True
    assert d2["driver"]["driver_id"] == d1["driver"]["driver_id"]
    assert d2["truck"]["truck_id"] == d1["truck"]["truck_id"]
    assert len(client.get("/assignments").json()) == 1

    # Same order_id with different payload -> 409 Conflict
    r3 = client.post("/orders/route", json=_order_payload(order_id="ORD-RETRY", weight_kg=600.0))
    assert r3.status_code == 409
    assert r3.json()["code"] == "ORDER_ID_CONFLICT"


def test_unroutable_order_explains_blocking_rules(client: TestClient):
    # BOM has 0 hazmat-certified drivers
    bom_hazmat = _order_payload(
        order_id="ORD-BOM-HAZ",
        pickup_lat=19.07,
        pickup_lon=72.88,
        drop_lat=19.20,
        drop_lon=72.90,
        temp_controlled=True,
        hazmat=True,
        priority="express",
    )
    resp = client.post("/orders/route", json=bom_hazmat)
    assert resp.status_code == 409
    body = resp.json()
    assert body["code"] == "UNROUTABLE_ORDER"
    assert body["blocking_rules"][0]["rule_code"] == "NO_HAZMAT_DRIVER"


def test_bad_input_returns_422(client: TestClient):
    assert client.post("/orders/route", json=_order_payload(weight_kg=0)).status_code == 422
    assert client.post("/orders/route", json=_order_payload(priority="urgent")).status_code == 422
    assert client.post("/orders/route", json=_order_payload(pickup_lat=95.0)).status_code == 422

    missing = _order_payload()
    del missing["customer"]
    assert client.post("/orders/route", json=missing).status_code == 422


def test_cancel_reroute_and_complete_lifecycle(client: TestClient):
    payload = _order_payload(order_id="ORD-LIFE")
    created = client.post("/orders/route", json=payload).json()
    initial_hours = created["driver"]["hours_driven_today"]

    assert client.get("/assignments/ORD-LIFE").status_code == 200

    # Cancel releases both driver & truck without adding driving hours
    cancelled = client.delete("/assignments/ORD-LIFE")
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"
    assert cancelled.json()["driver"]["available_for_assignment"] is True
    assert cancelled.json()["truck"]["available_for_assignment"] is True
    assert cancelled.json()["driver"]["hours_driven_today"] == initial_hours
    assert client.delete("/assignments/ORD-LIFE").status_code == 409

    # Re-route after cancel succeeds, then complete adds trip hours
    rerouted = client.post("/orders/route", json=payload)
    assert rerouted.status_code == 201
    est_hours = rerouted.json()["estimated_hours"]

    completed = client.post("/assignments/ORD-LIFE/complete")
    assert completed.status_code == 200
    comp = completed.json()
    assert comp["status"] == "completed"
    assert comp["truck"]["available_for_assignment"] is True
    assert comp["driver"]["available_for_assignment"] is True
    assert comp["driver"]["hours_driven_today"] == round(initial_hours + est_hours, 2)
    assert client.post("/assignments/ORD-LIFE/complete").status_code == 409
    assert client.get("/assignments/UNKNOWN").status_code == 404


def test_concurrent_calls_never_double_book(client: TestClient):
    orders = [_order_payload(order_id=f"CONC-{i}") for i in range(12)]
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        responses = list(pool.map(lambda o: client.post("/orders/route", json=o), orders))

    routed = [r.json() for r in responses if r.status_code == 201]
    assert len(routed) >= 1
    assert len({r["driver"]["driver_id"] for r in routed}) == len(routed)
    assert len({r["truck"]["truck_id"] for r in routed}) == len(routed)


def test_batch_route_with_provided_orders_csv(client: TestClient):
    raw_orders = []
    with (DATA_DIR / "orders.csv").open("r", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            raw_orders.append({
                "order_id": row["order_id"],
                "customer": row["customer"],
                "pickup_lat": float(row["pickup_lat"]),
                "pickup_lon": float(row["pickup_lon"]),
                "drop_lat": float(row["drop_lat"]),
                "drop_lon": float(row["drop_lon"]),
                "weight_kg": float(row["weight_kg"]),
                "volume_m3": float(row["volume_m3"]),
                "temp_controlled": row["temp_controlled"].lower() == "true",
                "hazmat": row["hazmat"].lower() == "true",
                "priority": row["priority"],
            })

    resp = client.post("/orders/route-batch", json={"orders": raw_orders})
    assert resp.status_code == 200
    body = resp.json()
    assert body["total_submitted"] == 30
    assert body["routed_count"] == 16
    assert body["invalid_count"] == 1    # O0028 (zero weight/volume)
    assert body["conflict_count"] == 1   # Duplicate O0001 with different payload
    assert body["unroutable_count"] == 12