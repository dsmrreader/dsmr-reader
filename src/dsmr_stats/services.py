import datetime
from dsmr_consumption import grid
import logging

from decimal import Decimal
from datetime import time, date
import math
from typing import Any, Dict, List, Optional, cast

from dateutil.relativedelta import relativedelta
from django.db import transaction, connection, models
from django.db.models.aggregates import Avg, Sum, Min, Max, Count
from django.core.cache import cache
from django.db.models.functions import TruncDate
from django.utils import timezone, formats
from django.conf import settings

from dsmr_backend.dto import Capability
from dsmr_backend.models.schedule import ScheduledProcess
from dsmr_stats.models.statistics import (
    DayStatistics,
    HourStatistics,
    ElectricityStatistics,
)
from dsmr_consumption.models.consumption import ElectricityConsumption, GasConsumption
from dsmr_datalogger.models.reading import DsmrReading
import dsmr_backend.services.backend
import dsmr_datalogger.services.readings
import dsmr_consumption.services


logger = logging.getLogger("dsmrreader")

GAS_METER_GONE_MIN_TELEGRAM_SPAN = datetime.timedelta(hours=1)


def is_data_available() -> bool:
    """Checks whether data is available for stats."""
    return ElectricityConsumption.objects.all().exists()


def datepicker_context() -> Dict:
    """Returns the day statistics date range and datepicker format context shared by several frontend views."""
    day_statistics = DayStatistics.objects.all().order_by("day")

    try:
        start_date: Optional[date] = day_statistics[0].day
        end_date: Optional[date] = day_statistics.order_by("-day")[0].day
    except IndexError:
        start_date = None
        end_date = None

    return dict(
        start_date=start_date,
        end_date=end_date,
        datepicker_locale_format=formats.get_format("DSMR_DATEPICKER_LOCALE_FORMAT"),
        datepicker_date_format="DSMR_DATEPICKER_DATE_FORMAT",
    )


def get_next_day_to_generate() -> datetime.date:
    """Returns the next day to generate statistics for."""
    try:
        # By default just take the previous day we have statistics for.
        latest_day = DayStatistics.objects.all().order_by("-day")[0].day
    except IndexError:
        # Beginning of time.
        read_at = ElectricityConsumption.objects.all().order_by("read_at")[0].read_at
        return timezone.localtime(read_at).date()

    # Search for the next day with any consumption.
    next_day = latest_day + datetime.timedelta(days=1)
    search_start = datetime.datetime.combine(next_day, datetime.datetime.min.time())
    search_start = timezone.make_aware(search_start)

    try:
        next_consumption = ElectricityConsumption.objects.filter(read_at__gt=search_start).order_by("read_at")[0]
    except IndexError:
        # Last resort.
        return next_day

    return timezone.localtime(next_consumption.read_at).date()


def run(scheduled_process: ScheduledProcess) -> None:
    """Analyzes daily consumption and statistics to determine whether new analysis is required."""
    if not is_data_available():
        logger.debug("Stats: No data available")
        scheduled_process.delay(hours=1)
        return

    now = timezone.localtime(timezone.now())
    target_day = get_next_day_to_generate()
    next_day = target_day + datetime.timedelta(days=1)

    # Skip current day, wait until midnight.
    if target_day >= now.date():
        logger.debug("Stats: Waiting for day to pass: %s", target_day)
        scheduled_process.reschedule(timezone.make_aware(datetime.datetime.combine(next_day, time.min)))
        return

    # All readings of the day must be processed.
    unprocessed_readings = DsmrReading.objects.unprocessed().filter(timestamp__date=target_day).exists()

    if unprocessed_readings:
        logger.debug("Stats: Found unprocessed readings for: %s", target_day)
        scheduled_process.delay(minutes=5)
        return

    # Ensure we have any consumption.
    consumption_found = ElectricityConsumption.objects.filter(read_at__date=target_day).exists()

    if not consumption_found:
        logger.debug("Stats: Missing consumption data for: %s", target_day)
        scheduled_process.delay(hours=1)
        return

    # If we recently supported gas, make sure we've received a gas reading on the next day (or later).
    recently_gas_read = GasConsumption.objects.filter(
        read_at__date__gte=target_day - datetime.timedelta(days=1)
    ).exists()

    # Unless it was disabled.
    gas_capability = dsmr_backend.services.backend.get_capability(Capability.GAS)

    if gas_capability and recently_gas_read and not GasConsumption.objects.filter(read_at__date__gte=next_day).exists():
        # A removed gas meter never delivers that reading. Telegrams after the target day without any gas data tell so,
        # but only once that has lasted for a while, to ride out a temporary glitch on the gas bus.
        next_day_readings = DsmrReading.objects.filter(timestamp__date__gte=next_day)
        span = next_day_readings.aggregate(first=Min("timestamp"), last=Max("timestamp"))
        gas_meter_gone = (
            span["first"] is not None
            and span["last"] - span["first"] >= GAS_METER_GONE_MIN_TELEGRAM_SPAN
            and not next_day_readings.filter(extra_device_timestamp__isnull=False).exists()
        )

        if not gas_meter_gone:
            logger.debug("Stats: Waiting for first gas reading on the next day...")
            scheduled_process.delay(minutes=5)
            return

        logger.debug("Stats: No gas data in telegrams since %s, continuing without waiting for gas", next_day)

    create_statistics(target_day=target_day)

    # We keep trying until we've caught on to the current day (which will then delay it for a day above).
    scheduled_process.delay(seconds=1)
    return


def create_statistics(target_day: datetime.date) -> None:
    # One day at a time to prevent backend blocking.
    start_of_day = timezone.make_aware(
        datetime.datetime(
            year=target_day.year,
            month=target_day.month,
            day=target_day.day,
            hour=0,
        )
    )

    # Day and hour records should either be complete or not persisted at all.
    with transaction.atomic():
        hours_in_day = dsmr_backend.services.backend.hours_in_day(day=target_day)

        for current_hour in range(0, hours_in_day):
            hour_start = start_of_day + datetime.timedelta(hours=current_hour)
            create_hourly_statistics(hour_start=hour_start)

        instance = create_daily_statistics(day=target_day)
        instance.save()

    # Reflect changes in cache.
    cache.clear()


def create_daily_statistics(day: datetime.date) -> DayStatistics:
    """Calculates and returns a day summary. Does NOT persist!"""
    logger.debug("Stats: Creating day statistics for: %s", day)
    consumption = dsmr_consumption.services.day_consumption(day=day)

    hours_in_day = dsmr_backend.services.backend.hours_in_day(day=day)
    start_of_day = timezone.make_aware(datetime.datetime(year=day.year, month=day.month, day=day.day, hour=0, minute=0))
    end_of_day = start_of_day + datetime.timedelta(hours=hours_in_day)
    hours_gas_sum = HourStatistics.objects.filter(
        hour_start__gte=start_of_day,
        hour_start__lt=end_of_day,
    ).aggregate(
        gas_sum=Sum("gas"),
    )["gas_sum"]

    try:
        meter_positions = dsmr_datalogger.services.readings.first_meter_positions_of_day(day=day)
    except LookupError:
        meter_positions_kwargs = {}
    else:
        meter_positions_kwargs = dict(
            electricity_reading_timestamp=meter_positions.electricity_timestamp,
            electricity1_reading=meter_positions.electricity_delivered_1,
            electricity2_reading=meter_positions.electricity_delivered_2,
            electricity1_returned_reading=meter_positions.electricity_returned_1,
            electricity2_returned_reading=meter_positions.electricity_returned_2,
            gas_reading_timestamp=meter_positions.extra_device_timestamp,
            gas_reading=meter_positions.extra_device_delivered,
        )

    return DayStatistics(
        day=day,
        price_pending=consumption.get("price_pending", False),
        total_cost=consumption["total_cost"],
        electricity1=consumption["electricity1"],
        electricity2=consumption["electricity2"],
        electricity1_returned=consumption["electricity1_returned"],
        electricity2_returned=consumption["electricity2_returned"],
        electricity1_cost=consumption["electricity1_cost"],
        electricity2_cost=consumption["electricity2_cost"],
        # Gas is optional
        gas=hours_gas_sum or 0,
        # @TODO: May not be in sync with 'hours_gas_sum'!
        gas_cost=consumption.get("gas_cost", 0),
        lowest_temperature=consumption.get("lowest_temperature"),
        highest_temperature=consumption.get("highest_temperature"),
        average_temperature=consumption.get("average_temperature"),
        fixed_cost=consumption["fixed_cost"],
        **{k: consumption.get(k, 0) for k in grid.FIELDS},
        # Historic meter position summary, when available
        **meter_positions_kwargs,
    )


def hourly_gas(readings: List[GasConsumption], previous: Optional[GasConsumption]) -> Optional[Decimal]:
    """
    Gas consumed in an hour, given its gas readings (oldest first) and the last reading before that hour, if any.
    None when there are no readings in the hour.
    """
    # DSMR v4.
    if len(readings) == 1:
        return readings[0].currently_delivered

    # DSMR v5
    # Baseline is the last reading before the hour, so the gas used up to the first reading of the hour is included.
    if len(readings) > 1:
        start = previous if previous is not None else readings[0]
        delta = readings[-1].delivered - start.delivered

        # A decrease means the gas counter restarted or reported a bogus value, e.g. after a meter replacement.
        if delta < 0:
            delta = dsmr_consumption.services.counter_delta([start.delivered] + [r.delivered for r in readings])

        return delta

    return None


def create_hourly_statistics(hour_start: datetime.datetime) -> Optional[HourStatistics]:
    """Calculates and returns an hour summary, when applicable. Persists it as well."""
    logger.debug("Stats: Creating hour statistics for: %s", hour_start)
    hour_end = hour_start + datetime.timedelta(hours=1)
    electricity_readings, gas_readings = dsmr_consumption.services.consumption_by_range(start=hour_start, end=hour_end)

    if not electricity_readings.exists():
        return None

    creation_kwargs: Dict[str, Any] = {"hour_start": hour_start}

    if HourStatistics.objects.filter(**creation_kwargs).exists():
        logger.debug("Stats: Skipping duplicate hour statistics for: %s", hour_start)
        return None

    # Cross-hour anchors for gap-free hourly totals.
    anchor_start = ElectricityConsumption.objects.filter(read_at__lte=hour_start).order_by("read_at").last()
    anchor_end = ElectricityConsumption.objects.filter(read_at__lte=hour_end).order_by("read_at").last()
    start_record = cast(
        ElectricityConsumption,
        anchor_start if anchor_start is not None else electricity_readings.first(),
    )
    end_record = cast(ElectricityConsumption, anchor_end)

    (
        creation_kwargs["electricity1"],
        creation_kwargs["electricity2"],
        creation_kwargs["electricity1_returned"],
        creation_kwargs["electricity2_returned"],
    ) = dsmr_consumption.services.electricity_deltas(start_record, end_record)

    gas_readings_list = list(gas_readings)
    previous_gas = None

    if len(gas_readings_list) > 1:
        previous_gas = GasConsumption.objects.filter(read_at__lt=hour_start).order_by("read_at").last()

    gas = hourly_gas(readings=gas_readings_list, previous=previous_gas)

    if gas is not None:
        creation_kwargs["gas"] = gas

    return HourStatistics.objects.create(**creation_kwargs)


def clear_statistics() -> None:
    """Clears ALL statistics ever generated."""
    DayStatistics.objects.all().delete()
    HourStatistics.objects.all().delete()


def electricity_tariff_percentage(start: date, end: date) -> Optional[Dict]:
    """Returns the total electricity consumption percentage by tariff (high/low tariff)."""
    totals = DayStatistics.objects.filter(
        day__gte=start,
        day__lte=end,
    ).aggregate(
        electricity1=Sum("electricity1"),
        electricity2=Sum("electricity2"),
    )

    # Summing up non-existent data results in None.
    totals = {k: v if v is not None else 0 for k, v in totals.items()}
    global_total = totals["electricity1"] + totals["electricity2"]

    try:
        totals["electricity1"] = math.ceil(totals["electricity1"] / global_total * 100)
        totals["electricity2"] = 100 - totals["electricity1"]
    except ZeroDivisionError:
        pass

    return totals


def average_consumption_by_hour(start: date, end: date) -> List:
    """Calculates the average consumption by hour. Measured over all consumption data of the past X months."""
    sql_extra = {
        # Ugly engine check, but still beter than iterating over a hundred thousand items in code.
        "postgresql": "date_part('hour', hour_start)",
        "sqlite": "strftime('%H', hour_start)",
        "mysql": "extract(hour from hour_start)",
    }[connection.vendor]

    # Only PostgreSQL supports this builtin.
    set_time_zone_sql = connection.ops.set_time_zone_sql()

    if set_time_zone_sql:
        connection.connection.cursor().execute(set_time_zone_sql, [settings.TIME_ZONE])  # pragma: no cover

    hour_statistics = (
        HourStatistics.objects.filter(  # noqa: S610
            hour_start__date__gte=start,
            hour_start__date__lte=end,
        )
        .extra({"hour_start": sql_extra})
        .values("hour_start")
        .order_by("hour_start")
        .annotate(
            avg_electricity_merged=Avg(models.F("electricity1") + models.F("electricity2")),
            avg_electricity_returned_merged=Avg(models.F("electricity1_returned") + models.F("electricity2_returned")),
            avg_gas=Avg("gas"),
        )
    )
    # Force evaluation, as we want to reset timezone in cursor below.
    hour_statistics = list(hour_statistics)

    if set_time_zone_sql:
        # Prevents "database connection isn't set to UTC" error.
        connection.connection.cursor().execute(set_time_zone_sql, ["UTC"])  # pragma: no cover

    return hour_statistics


def range_statistics(start: datetime.date, end: datetime.date) -> Dict:
    """Returns the statistics (totals) and the number of data points for a target range."""
    queryset = DayStatistics.objects.filter(day__gte=start, day__lt=end)
    aggregate = queryset.aggregate(
        electricity1_sum=Sum("electricity1"),
        electricity1_cost_sum=Sum("electricity1_cost"),
        electricity1_returned_sum=Sum("electricity1_returned"),
        electricity2_sum=Sum("electricity2"),
        electricity2_cost_sum=Sum("electricity2_cost"),
        electricity2_returned_sum=Sum("electricity2_returned"),
        electricity_merged_sum=Sum(models.F("electricity1") + models.F("electricity2")),
        electricity_cost_merged_sum=Sum(models.F("electricity1_cost") + models.F("electricity2_cost")),
        electricity_returned_merged_sum=Sum(models.F("electricity1_returned") + models.F("electricity2_returned")),
        gas_sum=Sum("gas"),
        gas_cost_sum=Sum("gas_cost"),
        price_pending=Count("day", filter=models.Q(price_pending=True)),
        fixed_cost_sum=Sum("fixed_cost"),
        **{k + "_sum": Sum(k) for k in grid.FIELDS},
        total_cost_sum=Sum("total_cost"),
        temperature_min=Min("lowest_temperature"),
        temperature_max=Max("highest_temperature"),
        temperature_avg=Avg("average_temperature"),
        number_of_days=Count("day"),
    )

    # Workaround for query fields aliases (renamed due to Django 4.2), appended *_sum above
    sanitized_aggregate = {}

    for k, v in aggregate.items():
        if not k.endswith("_sum"):
            sanitized_aggregate[k] = v
            continue

        sanitized_aggregate[k.replace("_sum", "")] = v

    del aggregate

    rounding = {
        # Decimals: [fields]
        2: (
            "electricity1_cost",
            "electricity2_cost",
            "electricity_cost_merged",
            "gas_cost",
            "fixed_cost",
            "total_cost",
        ),
        3: (
            "electricity1",
            "electricity1_returned",
            "electricity2",
            "electricity2_returned",
            "electricity_merged",
            "electricity_returned_merged",
            "gas",
        ),
    }

    # For some reason the values are not rounded and formatted like "0.0300000000000000". So we force rounding them.
    for decimal_count, fields in rounding.items():
        for current_field in fields:
            if sanitized_aggregate[current_field] is None:
                continue

            sanitized_aggregate[current_field] = dsmr_consumption.services.round_decimal(
                sanitized_aggregate[current_field], decimal_count
            )

    return sanitized_aggregate


def day_statistics(target_date: datetime.date) -> Dict:
    """Alias of range_statistics() for a day targeted."""
    next_day = datetime.datetime.combine(target_date + relativedelta(days=1), time.min)
    return range_statistics(start=target_date, end=next_day)


def month_statistics(target_date: datetime.date) -> Dict:
    """Alias of range_statistics() for a month targeted."""
    start_of_month = datetime.datetime(year=target_date.year, month=target_date.month, day=1)
    end_of_month = datetime.datetime.combine(start_of_month + relativedelta(months=1), time.min)
    return range_statistics(start=start_of_month, end=end_of_month)


def year_statistics(target_date: datetime.date) -> Dict:
    """Alias of range_statistics() for a year targeted."""
    start_of_year = datetime.datetime(year=target_date.year, month=1, day=1)
    end_of_year = datetime.datetime.combine(start_of_year + relativedelta(years=1), time.min)
    return range_statistics(start=start_of_year, end=end_of_year)


PERIOD_TOTALS_EXCLUDED_KEYS = (
    "number_of_days",
    "temperature_avg",
    "temperature_min",
    "temperature_max",
)


def _merge_today_into_period(period_stats: Dict, today_stats: Dict) -> None:
    """Adds today's consumption on top of a month/year period's historical aggregate, in place."""
    for k in period_stats.keys():
        if k in PERIOD_TOTALS_EXCLUDED_KEYS:
            continue

        today_val = today_stats.get(k)

        # Skip only when both the historical aggregate and today are absent.
        if period_stats[k] is None and today_val is None:
            continue

        # Treat None (no prior DayStatistics in the period, e.g. first day of month/year) as 0.
        period_stats[k] = (period_stats[k] or 0) + (today_val or 0)


def period_totals() -> Dict:
    """Retrieves year/month period totals and merges them with today's consumption."""
    today = timezone.localtime(timezone.now())

    try:
        today_stats = dsmr_consumption.services.day_consumption(day=today)
    except LookupError:
        today_stats = {}

    month_stats = month_statistics(target_date=today)
    year_stats = year_statistics(target_date=today)

    _merge_today_into_period(month_stats, today_stats)
    _merge_today_into_period(year_stats, today_stats)

    return dict(
        day=today,
        today=today_stats,
        month=month_stats,
        year=year_stats,
    )


def update_electricity_statistics(reading: DsmrReading) -> None:
    """Updates the ElectricityStatistics records."""
    MAPPING = {
        # Stats record field: Reading field.
        "highest_usage_l1": "phase_currently_delivered_l1",
        "highest_usage_l2": "phase_currently_delivered_l2",
        "highest_usage_l3": "phase_currently_delivered_l3",
        "highest_return_l1": "phase_currently_returned_l1",
        "highest_return_l2": "phase_currently_returned_l2",
        "highest_return_l3": "phase_currently_returned_l3",
        "lowest_usage_l1": "phase_currently_delivered_l1",
        "lowest_usage_l2": "phase_currently_delivered_l2",
        "lowest_usage_l3": "phase_currently_delivered_l3",
    }
    stats = ElectricityStatistics.get_solo()
    dirty = False

    for stat_field, reading_field in MAPPING.items():
        reading_value = getattr(reading, reading_field) or 0
        top_value = getattr(stats, "{}_value".format(stat_field)) or 0

        if top_value == 0 and stat_field.startswith("lowest"):
            top_value = 9999999

        reading_value = Decimal(str(reading_value))
        top_value = Decimal(str(top_value))

        if not reading_value:
            continue

        # Depending on what we track, compare to the current high (or low).
        if (stat_field.startswith("lowest") and reading_value < top_value) or (
            stat_field.startswith("highest") and reading_value > top_value
        ):
            dirty = True
            setattr(stats, "{}_value".format(stat_field), reading_value)
            setattr(stats, "{}_timestamp".format(stat_field), reading.timestamp)

    if dirty:
        stats.save()


def recalculate_prices(batch_size: int = 365) -> None:
    """Retroactively sets the prices for all statistics. Delegates to repair_services."""
    import dsmr_stats.repair_services

    dsmr_stats.repair_services.recalculate_prices(batch_size=batch_size)


def reconstruct_missing_day_statistics(batch_size: int = 365) -> None:
    """Reconstructs missing day statistics."""
    dates_to_generate = (
        ElectricityConsumption.objects.exclude(
            # Skip today.
            read_at__date=timezone.localtime(timezone.now()).date()
        )
        .annotate(truncated_date=TruncDate("read_at"))
        .exclude(
            # Skip existing days.
            truncated_date__in=DayStatistics.objects.all().values_list("day", flat=True)
        )
        .distinct()
        .order_by("truncated_date")
        .values_list("truncated_date", flat=True)
    )

    # Budget distinct and sorting.
    dates_list: List[date] = sorted(list(set(dates_to_generate)))

    print("Found {} day(s) to reconstruct".format(len(dates_list)))

    for batch_start in range(0, len(dates_list), batch_size):
        for current_day in dates_list[batch_start : batch_start + batch_size]:
            print(" - Reconstructing:", current_day)
            create_statistics(target_day=current_day)


def reconstruct_missing_day_statistics_by_hours(batch_size: int = 365) -> None:
    """Reconstructs missing day statistics by using available hour statistics."""
    dates_to_generate = (
        HourStatistics.objects.all()
        .annotate(truncated_date=TruncDate("hour_start"))
        .exclude(
            # Skip existing days.
            truncated_date__in=DayStatistics.objects.all().values_list("day", flat=True)
        )
        .order_by("truncated_date")
        .values_list("truncated_date", flat=True)
    )

    # Budget distinct and sorting.
    dates_list_hours: List[date] = sorted(list(set(dates_to_generate)))

    print("Found {} day(s) to reconstruct".format(len(dates_list_hours)))

    for batch_start in range(0, len(dates_list_hours), batch_size):
        for current_day in dates_list_hours[batch_start : batch_start + batch_size]:
            print(" - Reconstructing:", current_day)

            day_totals = HourStatistics.objects.filter(hour_start__date=current_day).aggregate(
                electricity1_sum=Sum("electricity1"),
                electricity2_sum=Sum("electricity2"),
                electricity1_returned_sum=Sum("electricity1_returned"),
                electricity2_returned_sum=Sum("electricity2_returned"),
                gas_sum=Sum("gas"),
            )

            DayStatistics.objects.create(
                day=current_day,
                electricity1=day_totals["electricity1_sum"],
                electricity2=day_totals["electricity2_sum"],
                electricity1_returned=day_totals["electricity1_returned_sum"],
                electricity2_returned=day_totals["electricity2_returned_sum"],
                gas=day_totals["gas_sum"],
                total_cost=0,
                electricity1_cost=0,
                electricity2_cost=0,
            )
