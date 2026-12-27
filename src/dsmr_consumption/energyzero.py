"""Dutch dynamic contracts. Market rates exclude taxes and supplier charges."""

import logging
from datetime import datetime, timedelta
from decimal import Decimal


import requests
from django.utils import timezone as clock

from dsmr_consumption.models.energysupplier import EnergySupplierPrice, MarketDay
from dsmr_consumption.models.consumption import ElectricityConsumption
from dsmr_consumption.dynamic import bounds, required

LOG = logging.getLogger("dsmrreader")
NL = clock.get_default_timezone()
DAY = timedelta(days=1)
INTERVALS = {15: "QUARTER", 60: "HOUR", 1440: "DAY"}


def validate(payload, day, interval):
    cursor, end = bounds(day, interval)
    prices = []
    for row in payload["base"]:
        stop = end if interval == 1440 else cursor + timedelta(minutes=interval)
        price = Decimal(str(row["price"]["value"]))
        if (
            datetime.fromisoformat(row["start"]) != cursor
            or datetime.fromisoformat(row["end"]) != stop
            or cursor >= end
            or not price.is_finite()
        ):
            raise ValueError(f"Invalid EnergyZero interval {cursor}")
        prices.append(str(price))
        cursor = stop
    if cursor != end:
        raise ValueError(f"Incomplete EnergyZero day {day}")
    return prices


def fetch(day, interval, source="energyzero"):
    if source != "energyzero" or interval not in INTERVALS:
        raise ValueError("Unsupported price source")
    key = dict(day=day, interval=interval, source=source)
    if MarketDay.objects.filter(**key).exists():
        return
    response = requests.get(
        "https://public.api.energyzero.nl/public/v1/prices",
        params={
            "date": day.strftime("%d-%m-%Y"),
            "interval": "INTERVAL_" + INTERVALS[interval],
            "energyType": "ENERGY_TYPE_GAS" if interval == 1440 else "ENERGY_TYPE_ELECTRICITY",
        },
        timeout=5,
    )
    response.raise_for_status()
    prices = validate(response.json(), day, interval)
    MarketDay.objects.get_or_create(**key, defaults={"prices": prices})


def run(scheduled_process):
    today = clock.now().astimezone(NL).date()
    # Tomorrow may not be published yet. Do not let it block today's data.
    from dsmr_stats.services import get_next_day_to_generate

    days = [today, today - DAY]
    if clock.now().astimezone(NL).hour >= 13:
        days.append(today + DAY)
    contracts = EnergySupplierPrice.objects.filter(dynamic=True, source="energyzero")
    if not contracts.exists():
        scheduled_process.delay(hours=12)
        return
    if ElectricityConsumption.objects.exists():
        days.append(get_next_day_to_generate())
    for day in dict.fromkeys(days):
        fetch_contracts(contracts, day, today)
    scheduled_process.delay(minutes=30)


def fetch_contracts(contracts, day, today):
    for contract in contracts.filter(start__lte=day, end__gte=day):
        for date, interval in required(day, contract):
            if interval == 1440 and date > today:
                continue
            try:
                fetch(date, interval, contract.source)
            except (requests.RequestException, ValueError, KeyError, ArithmeticError, TypeError) as exc:
                LOG.warning("EnergyZero %s (%s min): %s", date, interval, exc)
