"""Unit tests for all 8 hard rules, scoring, multi-blocker diagnostics, and CSV loading."""
from __future__ import annotations

from pathlib import Path

from app.models import (
    DepotCode,
    Driver,
    LicenceClass,
    OrderIn,
    Priority,
    Truck,
    TruckStatus,
)
from app.routing import batch_sort_key, find_best_pair
from app.store import load_fleet_csvs


def _driver(**overrides) -> Driver:
    data = dict(
        driver_id="D001",
        name="Test Driver",
        licence_class=LicenceClass.LMV,
        hazmat_certified=False,
        depot=DepotCode.DEL,
        hours_driven_today=1.0,
        on_duty=True,
        rating=4.2,
    )
    data.update(overrides)
    return Driver(**data)


def _truck(**overrides) -> Truck:
    data = dict(
        truck_id="T001",
        type="lcv",
        capacity_kg=2000.0,
        capacity_m3=12.0,
        gvw_kg=4500.0,
        refrigerated=False,
        hazmat_approved=False,
        depot=DepotCode.DEL,
        status=TruckStatus.AVAILABLE,
    )
    data.update(overrides)
    return Truck(**data)


def _order(**overrides) -> OrderIn:
    data = dict(
        order_id="O100",
        customer="Customer A",
        pickup_lat=28.62,
        pickup_lon=77.22,
        drop_lat=28.70,
        drop_lon=77.25,
        weight_kg=500.0,
        volume_m3=3.0,
        temp_controlled=False,
        hazmat=False,
        priority=Priority.STANDARD,
    )
    data.update(overrides)
    return OrderIn(**data)


def test_rule_1_availability():
    order = _order()
    assert not find_best_pair(order, [_driver()], [_truck(status=TruckStatus.MAINTENANCE)]).ok
    assert not find_best_pair(order, [_driver(on_duty=False)], [_truck()]).ok
    assert not find_best_pair(order, [_driver(current_order_id="O99")], [_truck()]).ok
    assert not find_best_pair(order, [_driver()], [_truck(current_order_id="O99")]).ok


def test_rule_2_capacity_weight_and_volume():
    truck = _truck(capacity_kg=1000.0, capacity_m3=5.0)
    heavy = find_best_pair(_order(weight_kg=1001.0, volume_m3=2.0), [_driver()], [truck])
    assert not heavy.ok and heavy.blocking_rules[0].rule_number == 2

    bulky = find_best_pair(_order(weight_kg=500.0, volume_m3=5.1), [_driver()], [truck])
    assert not bulky.ok and bulky.blocking_rules[0].rule_number == 2


def test_rule_3_temp_controlled_requires_reefer():
    order = _order(temp_controlled=True)
    res = find_best_pair(order, [_driver()], [_truck(refrigerated=False)])
    assert not res.ok and res.blocking_rules[0].rule_number == 3
    assert find_best_pair(order, [_driver()], [_truck(refrigerated=True)]).ok


def test_rule_4_hazmat_requires_both_truck_and_driver():
    order = _order(hazmat=True)
    no_truck = find_best_pair(order, [_driver(hazmat_certified=True)], [_truck(hazmat_approved=False)])
    assert not no_truck.ok and no_truck.blocking_rules[0].rule_code == "NO_HAZMAT_TRUCK"

    no_driver = find_best_pair(order, [_driver(hazmat_certified=False)], [_truck(hazmat_approved=True)])
    assert not no_driver.ok and no_driver.blocking_rules[0].rule_code == "NO_HAZMAT_DRIVER"

    assert find_best_pair(order, [_driver(hazmat_certified=True)], [_truck(hazmat_approved=True)]).ok


def test_rule_5_hmv_strictly_above_7500_gvw():
    order = _order()
    lmv = _driver(licence_class=LicenceClass.LMV)
    hmv = _driver(driver_id="D002", licence_class=LicenceClass.HMV)

    assert find_best_pair(order, [lmv], [_truck(gvw_kg=7500.0)]).ok
    blocked = find_best_pair(order, [lmv], [_truck(gvw_kg=7501.0)])
    assert not blocked.ok and blocked.blocking_rules[0].rule_number == 5
    assert find_best_pair(order, [hmv], [_truck(gvw_kg=12000.0)]).ok


def test_rule_6_same_depot():
    res = find_best_pair(_order(), [_driver(depot=DepotCode.BOM)], [_truck(depot=DepotCode.DEL)])
    assert not res.ok and res.blocking_rules[0].depot == "DEL"


def test_rule_7_nine_hour_daily_limit():
    # Near-limit driver (8.5h driven + >=0.5h handling + driving > 9.0h)
    tired = find_best_pair(_order(), [_driver(hours_driven_today=8.5)], [_truck()])
    assert not tired.ok and tired.blocking_rules[0].rule_number == 7

    # Long cross-country trip DEL -> BOM (~1150 km) exceeds 9h even at 0h driven
    far_drop = _order(drop_lat=19.0760, drop_lon=72.8777)
    long_trip = find_best_pair(far_drop, [_driver(hours_driven_today=0.0)], [_truck()])
    assert not long_trip.ok and long_trip.blocking_rules[0].rule_number == 7


def test_rule_8_pickup_within_100_km():
    jaipur_order = _order(pickup_lat=26.9124, pickup_lon=75.7873, drop_lat=26.95, drop_lon=75.80)
    res = find_best_pair(jaipur_order, [_driver()], [_truck()])
    assert not res.ok and res.blocking_rules[0].rule_number == 8


def test_reports_both_truck_and_driver_blockers_together():
    huge_long = _order(weight_kg=9500.0, volume_m3=45.0, drop_lat=12.9716, drop_lon=77.5946)
    res = find_best_pair(huge_long, [_driver(hours_driven_today=0.0)], [_truck()])
    assert not res.ok
    assert {b.rule_number for b in res.blocking_rules} == {2, 7}


def test_scoring_right_sizes_and_conserves_specialized_assets():
    order = _order(weight_kg=400.0, volume_m3=2.0)
    mini = _truck(truck_id="T_MINI", type="mini", capacity_kg=750, capacity_m3=4.0, gvw_kg=1800)
    big = _truck(truck_id="T_20FT", type="20ft", capacity_kg=7000, capacity_m3=38.0, gvw_kg=12000, hazmat_approved=True)
    reefer = _truck(truck_id="T_REEF", type="reefer", capacity_kg=3000, capacity_m3=18.0, gvw_kg=7400, refrigerated=True)

    plain = _driver(driver_id="D_PLAIN", licence_class=LicenceClass.LMV, hazmat_certified=False, rating=4.2)
    spec = _driver(driver_id="D_SPEC", licence_class=LicenceClass.HMV, hazmat_certified=True, rating=4.3)

    res = find_best_pair(order, [plain, spec], [big, reefer, mini])
    assert res.ok and res.selected is not None
    assert res.selected.truck.truck_id == "T_MINI"
    assert res.selected.driver.driver_id == "D_PLAIN"


def test_scoring_never_upsizes_truck_for_hmv_driver():
    order = _order(weight_kg=66.0, volume_m3=0.3, hazmat=True, priority=Priority.EXPRESS)
    t14 = _truck(truck_id="T14", type="14ft", capacity_kg=4000, capacity_m3=22.0, gvw_kg=7000, hazmat_approved=True)
    t20 = _truck(truck_id="T20", type="20ft", capacity_kg=7000, capacity_m3=38.0, gvw_kg=12000, hazmat_approved=True)
    hmv = _driver(licence_class=LicenceClass.HMV, hazmat_certified=True, rating=4.5)

    res = find_best_pair(order, [hmv], [t20, t14])
    assert res.ok and res.selected is not None
    assert res.selected.truck.truck_id == "T14"


def test_express_order_favors_higher_rated_driver():
    order = _order(priority=Priority.EXPRESS)
    low = _driver(driver_id="D_LOW", rating=3.4, hours_driven_today=1.0)
    high = _driver(driver_id="D_HIGH", rating=4.9, hours_driven_today=2.0)

    res = find_best_pair(order, [low, high], [_truck()])
    assert res.ok and res.selected is not None
    assert res.selected.driver.driver_id == "D_HIGH"


def test_batch_sort_order():
    orders = [
        _order(order_id="STD_SMALL", priority=Priority.STANDARD, weight_kg=200),
        _order(order_id="STD_HEAVY", priority=Priority.STANDARD, weight_kg=6000),
        _order(order_id="EXP_HAZ", priority=Priority.EXPRESS, hazmat=True),
        _order(order_id="EXP_PLAIN", priority=Priority.EXPRESS),
    ]
    ranked = [o.order_id for _, o in sorted(enumerate(orders), key=lambda p: batch_sort_key(p[1], p[0]))]
    assert ranked == ["EXP_HAZ", "EXP_PLAIN", "STD_HEAVY", "STD_SMALL"]


def test_defensive_csv_loader_quarantines_bad_rows(tmp_path: Path):
    (tmp_path / "drivers.csv").write_text(
        "\n".join([
            "driver_id,name,licence_class,hazmat_certified,depot,hours_driven_today,on_duty,rating",
            "D001,Good Driver,HMV,true,DEL,2.0,true,4.5",
            "D001,Duplicate ID,LMV,false,DEL,1.0,true,4.0",
            "D002,Bad Rating,LMV,false,BOM,1.0,true,7.0",
            "D003,Bad Depot,LMV,false,NYC,1.0,true,4.0",
        ]),
        encoding="utf-8",
    )
    (tmp_path / "trucks.csv").write_text(
        "\n".join([
            "truck_id,type,capacity_kg,capacity_m3,gvw_kg,refrigerated,hazmat_approved,depot,status",
            "T001,mini,750,4.0,1800,false,false,DEL,available",
            "T002,lcv,0,12.0,4500,false,false,BOM,available",
        ]),
        encoding="utf-8",
    )

    drivers, trucks, warnings = load_fleet_csvs(tmp_path)
    assert list(drivers.keys()) == ["D001"]
    assert list(trucks.keys()) == ["T001"]
    assert len(warnings) == 4