"""Dynamic contracts. Market rates exclude taxes and supplier charges."""

from datetime import datetime, time, timedelta, timezone
from decimal import Decimal

from django.utils import timezone as clock

from dsmr_consumption.models.energysupplier import MarketDay
from dsmr_consumption.models.consumption import ElectricityConsumption, GasConsumption

DAY = timedelta(days=1)


class IncompleteDay(LookupError):
    """Retry later instead of persisting an invented zero price."""


def bounds(day, interval):
    hour = 6 if interval == 1440 else 0
    return tuple(
        datetime.combine(d, time(hour), clock.get_default_timezone()).astimezone(timezone.utc) for d in (day, day + DAY)
    )


def required(day, contract):
    yield day, contract.interval
    if contract.dynamic_gas:
        yield day - DAY, 1440
        yield day, 1440


def rates(contract, day, interval):
    try:
        row = MarketDay.objects.get(day=day, interval=interval, source=contract.source)
    except MarketDay.DoesNotExist as exc:
        raise IncompleteDay(f"Missing market prices {day} ({interval} min)") from exc
    start, end = bounds(day, interval)
    expected = 1 if interval == 1440 else (end - start) // timedelta(minutes=interval)
    prices = [Decimal(p) for p in row.prices]
    if len(prices) != expected or not all(p.is_finite() for p in prices):
        raise IncompleteDay(f"Invalid prices for {day}")
    return prices


def electricity(contract, base):
    buy = (base + contract.purchase_fee + contract.energy_tax) * (1 + Decimal(contract.vat) / 100)
    sell = (base - contract.return_fee) * (1 + Decimal(contract.return_vat) / 100)
    return buy, sell


def gas(contract, base):
    return (base + contract.gas_fee + contract.gas_tax) * (1 + Decimal(contract.vat) / 100)


def current(contract, stamp, gas_only=False):
    local = stamp.astimezone(clock.get_default_timezone())
    day = local.date()
    if gas_only:
        if contract.dynamic_gas:
            contract.gas_price = gas(contract, rates(contract, day - DAY if local.hour < 6 else day, 1440)[0])
        return
    start, _ = bounds(day, contract.interval)
    slot = (stamp.astimezone(timezone.utc) - start) // timedelta(minutes=contract.interval)
    buy, sell = electricity(contract, rates(contract, day, contract.interval)[slot])
    contract.electricity_delivered_1_price = contract.electricity_delivered_2_price = buy
    contract.electricity_returned_1_price = contract.electricity_returned_2_price = sell


def calculate(contract, day, result):
    from dsmr_consumption.services import round_decimal, counter_delta

    start, end = bounds(day, contract.interval)
    step = timedelta(minutes=contract.interval)
    prices = [electricity(contract, p) for p in rates(contract, day, contract.interval)]
    # DSMR stores cumulative meter positions at the end of the compacted minute.
    fields = ("delivered_1", "delivered_2", "returned_1", "returned_2")
    records = ElectricityConsumption.objects.order_by("read_at").values_list("read_at", *fields)
    first = records.filter(read_at__lte=start).last()
    if first is None or start - first[0] > timedelta(minutes=2):
        raise IncompleteDay(f"No midnight anchor {day}")
    last = first
    volumes = [Decimal(0)] * 4
    costs = [Decimal(0), Decimal(0)]
    for row in records.filter(read_at__gt=start, read_at__lte=end).iterator():
        slot = (row[0] - start - timedelta(microseconds=1)) // step
        if row[0] - last[0] > step:
            raise IncompleteDay(f"Meter gap at {row[0]}")
        buy, sell = prices[slot]
        for i in (0, 1):
            used = counter_delta([last[i + 1], row[i + 1]])
            returned = counter_delta([last[i + 3], row[i + 3]])
            volumes[i] += used
            volumes[i + 2] += returned
            costs[i] += used * buy - returned * sell
        last = row
    if last == first or (end <= clock.now() and end - last[0] > timedelta(minutes=2)):
        raise IncompleteDay(f"No final reading {day}")
    current(contract, min(clock.now(), end - timedelta(microseconds=1)))
    for i in (0, 1):
        key = "electricity" + str(i + 1)
        result[key + "_cost"] = round_decimal(costs[i])
        for offset, suffix in ((1, ""), (3, "_returned")):
            name = key + suffix
            result[name + "_start"] = first[i + offset]
            result[name + "_end"] = last[i + offset]
            result[name] = volumes[i + offset - 1]
    result["electricity_merged"] = result["electricity1"] + result["electricity2"]
    result["electricity_returned_merged"] = result["electricity1_returned"] + result["electricity2_returned"]
    result["electricity_cost_merged"] = result["electricity1_cost"] + result["electricity2_cost"]
    if contract.dynamic_gas:
        calculate_gas(contract, day, result)
    result["total_cost"] = round_decimal(
        result["electricity_cost_merged"] + result.get("gas_cost", 0) + contract.fixed_daily_cost
    )


def calculate_gas(contract, day, result):
    from dsmr_consumption.services import round_decimal

    start, end = bounds(day, contract.interval)
    change, _ = bounds(day, 1440)
    before = gas(contract, rates(contract, day - DAY, 1440)[0])
    after = before if clock.now() < change else gas(contract, rates(contract, day, 1440)[0])
    contract.gas_price = before if clock.now() < change else after
    rows = GasConsumption.objects.filter(read_at__gte=start, read_at__lt=end).values_list(
        "read_at", "currently_delivered"
    )
    volume = cost = Decimal(0)
    for stamp, amount in rows:
        volume += amount
        cost += amount * (before if stamp < change else after)
    result["gas"] = volume
    result["gas_cost"] = round_decimal(cost)
    if "gas_end" in result:
        result["gas_start"] = result["gas_end"] - volume
