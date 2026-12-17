# Fleet Router

A small FastAPI service that assigns delivery orders to a valid driver and truck across four depots (`DEL`, `BOM`, `BLR`, `HYD`), or explains which rules blocked the order. Built on Python 3.10.11 and FastAPI 0.115.12.

## Setup & Run

```bash
python -m venv .venv
.venv\Scripts\activate          # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload
```

Interactive docs: `http://127.0.0.1:8000/docs`

Run all 21 tests with one command:

```bash
pytest
```

## Approach

The project is split into four modules so the routing logic stays independent from HTTP and state:

- `app/models.py` - Pydantic v2 models and strict input validation (`weight_kg > 0`, `volume_m3 > 0`, valid coordinates, known enums, no extra fields).
- `app/routing.py` - Pure functions for haversine distance (6,371 km Earth radius), all 8 hard rules, pair scoring, and batch sorting. Trucks and drivers are filtered independently per depot so unroutable orders report every blocking rule instead of stopping at the first failure.
- `app/store.py` - Defensive CSV loader and a thread-safe in-memory store protected by a `threading.Lock`.
- `app/main.py` - Thin FastAPI shell exposing the endpoints and mapping domain exceptions to `404` / `409` / `422` JSON responses.

## Scoring Rule (0–100)

When multiple `(driver, truck)` pairs pass all 8 hard rules, each valid pair is scored across five normalized factors:

- **Capacity fit** (`35` standard / `25` express): `max(weight / capacity_kg, volume / capacity_m3)` so large trucks aren't wasted on small parcels.
- **Resource conservation** (`25` standard / `20` express): starts at `1.0` and penalizes unused refrigerated trucks (`-0.50`), unused hazmat drivers (`-0.35`), unused hazmat trucks (`-0.25`), and HMV driver scarcity (`-0.15`). The HMV penalty applies unconditionally so the scorer never upsizes a truck just to dodge a penalty.
- **Driver rating** (`15` standard / `35` express): `(rating - 1.0) / 4.0`, giving express orders the highest-rated available driver.
- **Depot proximity** (`15` standard / `10` express): `1 - (depot_to_pickup_km / 100)` to reduce empty deadhead miles.
- **Workload balance** (`10` standard / `10` express): remaining daily driving hours after the trip divided by `9.0`.

Ties break deterministically by rating, fewer hours driven, shorter deadhead distance, smaller truck capacity, and `(truck_id, driver_id)`.

## Edge Cases & Assumptions

- **Retries & duplicate IDs:** Every routed order is hashed (SHA-256). Retrying `POST /orders/route` with the same `order_id` and identical payload returns `200` with the existing assignment (`idempotent_replay: true`) without reserving a second pair. Reusing an active or completed `order_id` with a different payload (like the duplicate `O0001` in `orders.csv`) returns `409 Conflict`. Cancelled orders can be re-routed.
- **Concurrency:** `FleetStore` wraps read-decide-reserve operations inside a single `threading.Lock` so concurrent FastAPI worker threads can never double-book a driver or truck.
- **Batch ordering:** Valid orders in `POST /orders/route-batch` are sorted `express` first, then specialized constraints (`reefer+hazmat` > `hazmat` > `reefer` > plain), then largest capacity footprint, then longest trip distance. Invalid rows (like `O0028` with zero weight) are marked `invalid` without aborting valid orders.
- **Untrusted CSV data:** Startup loading validates every row, quarantines malformed or duplicate rows, and exposes warnings via `GET /health`. In the provided data: `T004`/`T011` are in maintenance, `D001`/`D002` are off-duty, six drivers are already at `8.5h` (leaving no room for any non-zero trip after `0.5h` handling), several drivers share names across depots (everything keys strictly on `driver_id`), and `BOM` has zero hazmat-certified drivers.
- **Restarts & other assumptions:** State is kept in memory to keep single-node setup simple, so restarts reset to the CSV snapshot. Valid unroutable orders return `409` (never `500`), `GVW > 7500 kg` is strict (`7500` allows `LMV`), and completing an order frees both the truck and the driver while adding trip hours to the driver.

## Example Calls

```bash
# Health check
curl http://127.0.0.1:8000/health

# List available trucks in Mumbai
curl "http://127.0.0.1:8000/trucks?available_only=true&depot=BOM"

# List available drivers
curl "http://127.0.0.1:8000/drivers?available_only=true"

# Route one order
curl -X POST http://127.0.0.1:8000/orders/route \
  -H "Content-Type: application/json" \
  -d '{
    "order_id": "O0001",
    "customer": "Customer 13",
    "pickup_lat": 19.0625,
    "pickup_lon": 72.8046,
    "drop_lat": 19.8629,
    "drop_lon": 73.0565,
    "weight_kg": 2704,
    "volume_m3": 17.0,
    "temp_controlled": true,
    "hazmat": false,
    "priority": "standard"
  }'

# Route a batch of orders
curl -X POST http://127.0.0.1:8000/orders/route-batch \
  -H "Content-Type: application/json" \
  -d '{
    "orders": [
      {
        "order_id": "O0002",
        "customer": "Customer 06",
        "pickup_lat": 19.0661,
        "pickup_lon": 72.7329,
        "drop_lat": 18.8044,
        "drop_lon": 73.3655,
        "weight_kg": 3568,
        "volume_m3": 15.4,
        "temp_controlled": false,
        "hazmat": false,
        "priority": "express"
      }
    ]
  }'

# View assignments
curl http://127.0.0.1:8000/assignments
curl http://127.0.0.1:8000/assignments/O0001

# Complete or cancel an assignment
curl -X POST http://127.0.0.1:8000/assignments/O0001/complete
curl -X DELETE http://127.0.0.1:8000/assignments/O0002
```

## What I Would Do Next

Move `app/store.py` to PostgreSQL with row-level locking (`SELECT ... FOR UPDATE SKIP LOCKED`) and partial unique indexes on active assignments so state survives restarts and scales safely across multiple workers. After that: replace greedy batch routing with an `OR-Tools` linear assignment solver for global optimality, and swap haversine estimates for real road routing (OSRM) with delivery time windows.