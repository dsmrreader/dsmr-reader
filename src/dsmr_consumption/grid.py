"""Allocate annual amounts in cents, without accumulating daily rounding errors."""

import calendar
from decimal import Decimal, ROUND_HALF_UP

from django.core.cache import cache
from django.db import transaction

FIELDS = ("grid_electricity", "grid_gas", "tax_reduction")
ANNUAL = tuple(name + "_annual" for name in FIELDS)


def cents(amount):
    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def daily(contract, day):
    n = day.timetuple().tm_yday
    divisor = 366 if calendar.isleap(day.year) else 365
    result = {}
    for key in FIELDS:
        rate = Decimal(getattr(contract, key + "_annual")) / divisor
        result[key] = cents(rate * n) - cents(rate * (n - 1))
    return result


def net(parts):
    return parts["grid_electricity"] + parts["grid_gas"] - parts["tax_reduction"]


def fixed(contract, day):
    return cents(Decimal(str(contract.fixed_daily_cost))) + net(daily(contract, day))


@transaction.atomic
def update_archive(contract, changed):
    """Update only edited components. Historical variable rates and supplier costs stay intact."""
    from dsmr_stats.models.statistics import DayStatistics

    fields = [k for k in FIELDS if k + "_annual" in changed]
    if not fields:
        return
    records = list(DayStatistics.objects.select_for_update().filter(day__range=(contract.start, contract.end)))
    for record in records:
        values = daily(contract, record.day)
        for key in fields:
            delta = values[key] - getattr(record, key)
            if key == "tax_reduction":
                delta = -delta
            record.fixed_cost += delta
            record.total_cost += delta
            setattr(record, key, values[key])
    DayStatistics.objects.bulk_update(records, [*fields, "fixed_cost", "total_cost"], batch_size=150)
    transaction.on_commit(cache.clear)
