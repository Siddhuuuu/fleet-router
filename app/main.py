"""FastAPI HTTP layer for the Order Routing API."""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import List, Optional

from fastapi import Depends, FastAPI, Query, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.models import (
    Assignment,
    AssignmentStatus,
    BatchRouteRequest,
    BatchRouteResponse,
    DepotCode,
    Driver,
    HealthResponse,
    OrderIn,
    Truck,
    UnroutableResponse,
)
from app.store import (
    AssignmentNotFoundError,
    FleetStore,
    InvalidTransitionError,
    OrderConflictError,
)


def get_store(request: Request) -> FleetStore:
    return request.app.state.store


def create_app(data_dir: Optional[Path] = None) -> FastAPI:
    resolved_dir = data_dir or Path(
        os.getenv("ROUTING_DATA_DIR", str(Path(__file__).resolve().parent.parent / "data"))
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.store = FleetStore(resolved_dir)
        yield

    app = FastAPI(
        title="Order Routing API",
        version="1.0.0",
        description="Routes delivery orders to the optimal valid (driver, truck) pair.",
        lifespan=lifespan,
    )

    # ---- Error Handlers ----

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        errors = [
            {
                "field": ".".join(str(p) for p in err.get("loc", [])),
                "message": err.get("msg", "Invalid value"),
            }
            for err in exc.errors()
        ]
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content={"code": "VALIDATION_ERROR", "message": "Invalid request payload.", "errors": errors},
        )

    @app.exception_handler(AssignmentNotFoundError)
    async def handle_not_found(_: Request, exc: AssignmentNotFoundError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={"code": "ASSIGNMENT_NOT_FOUND", "order_id": exc.order_id, "message": str(exc)},
        )

    @app.exception_handler(InvalidTransitionError)
    async def handle_invalid_transition(_: Request, exc: InvalidTransitionError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={
                "code": "INVALID_STATE_TRANSITION",
                "order_id": exc.order_id,
                "current_status": exc.status.value,
                "message": str(exc),
            },
        )

    @app.exception_handler(OrderConflictError)
    async def handle_order_conflict(_: Request, exc: OrderConflictError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"code": "ORDER_ID_CONFLICT", "order_id": exc.order_id, "message": str(exc)},
        )

    # ---- Endpoints ----

    @app.get("/health", response_model=HealthResponse, tags=["System"])
    def health(store: FleetStore = Depends(get_store)) -> HealthResponse:
        drivers = store.list_drivers()
        trucks = store.list_trucks()
        active = store.list_assignments(status=AssignmentStatus.ACTIVE)
        return HealthResponse(
            status="ok",
            drivers_total=len(drivers),
            drivers_available=sum(1 for d in drivers if d.available_for_assignment),
            trucks_total=len(trucks),
            trucks_available=sum(1 for t in trucks if t.available_for_assignment),
            active_assignments=len(active),
            data_load_warnings=store.warnings,
        )

    @app.get("/drivers", response_model=List[Driver], tags=["Fleet"])
    def list_drivers(
        available_only: bool = Query(default=False),
        depot: Optional[DepotCode] = Query(default=None),
        store: FleetStore = Depends(get_store),
    ) -> List[Driver]:
        return store.list_drivers(available_only=available_only, depot=depot)

    @app.get("/trucks", response_model=List[Truck], tags=["Fleet"])
    def list_trucks(
        available_only: bool = Query(default=False),
        depot: Optional[DepotCode] = Query(default=None),
        store: FleetStore = Depends(get_store),
    ) -> List[Truck]:
        return store.list_trucks(available_only=available_only, depot=depot)

    @app.post(
        "/orders/route",
        response_model=Assignment,
        responses={
            201: {"model": Assignment, "description": "Order routed"},
            200: {"model": Assignment, "description": "Idempotent replay of existing assignment"},
            409: {"model": UnroutableResponse, "description": "Order unroutable or conflicting order_id"},
            422: {"description": "Invalid input"},
        },
        tags=["Routing"],
    )
    def route_order(
        order: OrderIn,
        store: FleetStore = Depends(get_store),
    ) -> JSONResponse:
        outcome, assignment, blockers, summary = store.route_order(order)
        if outcome == "routed" and assignment is not None:
            return JSONResponse(
                status_code=status.HTTP_201_CREATED,
                content=assignment.model_dump(mode="json"),
            )
        if outcome == "replayed" and assignment is not None:
            return JSONResponse(
                status_code=status.HTTP_200_OK,
                content=assignment.model_dump(mode="json"),
            )
        body = UnroutableResponse(
            order_id=order.order_id, summary=summary, blocking_rules=blockers
        )
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content=body.model_dump(mode="json"),
        )

    @app.post("/orders/route-batch", response_model=BatchRouteResponse, tags=["Routing"])
    def route_batch(
        payload: BatchRouteRequest,
        store: FleetStore = Depends(get_store),
    ) -> BatchRouteResponse:
        return store.route_batch(payload.orders)

    @app.get("/assignments", response_model=List[Assignment], tags=["Assignments"])
    def list_assignments(
        assignment_status: Optional[AssignmentStatus] = Query(default=None, alias="status"),
        store: FleetStore = Depends(get_store),
    ) -> List[Assignment]:
        return store.list_assignments(status=assignment_status)

    @app.get("/assignments/{order_id}", response_model=Assignment, tags=["Assignments"])
    def get_assignment(order_id: str, store: FleetStore = Depends(get_store)) -> Assignment:
        return store.get_assignment(order_id)

    @app.delete("/assignments/{order_id}", response_model=Assignment, tags=["Assignments"])
    def cancel_assignment(order_id: str, store: FleetStore = Depends(get_store)) -> Assignment:
        return store.cancel_assignment(order_id)

    @app.post("/assignments/{order_id}/complete", response_model=Assignment, tags=["Assignments"])
    def complete_assignment(order_id: str, store: FleetStore = Depends(get_store)) -> Assignment:
        return store.complete_assignment(order_id)

    return app


app = create_app()