"""Reprice archived days using verified minute or hourly consumption."""

from datetime import timedelta
from decimal import Decimal

import requests
from django.core.cache import cache
from django.db import transaction

from dsmr_consumption import dynamic, energyzero, grid
from dsmr_consumption.models.energysupplier import MarketDay
from dsmr_consumption.services import round_decimal
from dsmr_stats.models.statistics import DayStatistics, HourStatistics
from dsmr_stats.repair_services import apply_dynamic_contract

VOLUMES = ("electricity1", "electricity2", "electricity1_returned", "electricity2_returned", "gas")
COST_FIELDS = (
    "electricity1_cost",
    "electricity2_cost",
    "gas_cost",
    "fixed_cost",
    "total_cost",
    "price_pending",
    *grid.FIELDS,
)


def fetch_archive(day, interval):
    """Use the historical API only when the regular endpoint has no such day."""
    try:
        energyzero.fetch(day, interval)
        return
    except requests.HTTPError as exc:
        if exc.response is None or exc.response.status_code != 404 or interval not in (60, 1440):
            raise
    start, end = dynamic.bounds(day, interval)
    query = """query Market($input: EnergyMarketPricesInput!) {
        energyMarketPrices(input: $input) { prices { energyPriceExcl from till } }
    }"""
    params = {
        "from": start.isoformat().replace("+00:00", "Z"),
        "till": end.isoformat().replace("+00:00", "Z"),
        "intervalType": "Daily" if interval == 1440 else "Hourly",
        "type": "Gas" if interval == 1440 else "Electricity",
    }
    response = requests.post(
        "https://api.energyzero.nl/v1/gql",
        json={"query": query, "operationName": "Market", "variables": {"input": params}},
        timeout=10,
    )
    response.raise_for_status()
    payload = response.json(parse_float=Decimal)
    if payload.get("errors"):
        raise ValueError("EnergyZero historical query failed")
    rows = [
        {"start": r["from"], "end": r["till"], "price": {"value": r["energyPriceExcl"]}}
        for r in payload["data"]["energyMarketPrices"]["prices"]
    ]
    prices = energyzero.validate({"base": rows}, day, interval)
    MarketDay.objects.get_or_create(day=day, source="energyzero", interval=interval, defaults={"prices": prices})


def verified_hours(record, contract):
    if contract.interval != 60:
        raise dynamic.IncompleteDay("Quarter-hour prices require interval readings")
    start, end = dynamic.bounds(record.day, 60)
    hours = list(HourStatistics.objects.filter(hour_start__gte=start, hour_start__lt=end).order_by("hour_start"))
    step = timedelta(hours=1)
    if len(hours) != (end - start) // step or any(h.hour_start != start + i * step for i, h in enumerate(hours)):
        raise dynamic.IncompleteDay("Missing hourly readings")
    for field in VOLUMES:
        values = [getattr(hour, field) for hour in hours]
        if min(values) < 0 or sum(values) != (getattr(record, field) or 0):
            raise dynamic.IncompleteDay(f"Hourly {field} does not match the archive")
    return hours


def price_hours(record, contract):
    hours = verified_hours(record, contract)
    prices = dynamic.rates(contract, record.day, 60)
    change, _ = dynamic.bounds(record.day, 1440)
    before = after = contract.gas_price
    if contract.dynamic_gas:
        before = dynamic.gas(contract, dynamic.rates(contract, record.day - dynamic.DAY, 1440)[0])
        after = dynamic.gas(contract, dynamic.rates(contract, record.day, 1440)[0])
    first = second = gas = Decimal(0)
    for hour, base in zip(hours, prices, strict=True):
        buy, sell = dynamic.electricity(contract, base)
        first += hour.electricity1 * buy - hour.electricity1_returned * sell
        second += hour.electricity2 * buy - hour.electricity2_returned * sell
        gas += hour.gas * (before if hour.hour_start < change else after)
    record.electricity1_cost = round_decimal(first)
    record.electricity2_cost = round_decimal(second)
    record.gas_cost = round_decimal(gas)
    record.fixed_cost = grid.fixed(contract, record.day)
    for field, value in grid.daily(contract, record.day).items():
        setattr(record, field, value)
    record.total_cost = record.electricity1_cost + record.electricity2_cost + record.gas_cost + record.fixed_cost
    record.price_pending = False


@transaction.atomic
def recalculate(day, contract, dry_run):
    try:
        row = DayStatistics.objects.select_for_update().get(day=day)
    except DayStatistics.DoesNotExist as exc:
        raise dynamic.IncompleteDay("No archived day") from exc
    old = row.total_cost
    try:
        apply_dynamic_contract(row)
        method = "interval"
    except LookupError:
        price_hours(row, contract)
        method = "hourly"
    if not dry_run:
        row.save(update_fields=COST_FIELDS)
        transaction.on_commit(cache.clear)
    return f"{method} {old} -> {row.total_cost}"
