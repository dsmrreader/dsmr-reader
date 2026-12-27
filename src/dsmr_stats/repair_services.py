import bisect
import datetime
from dsmr_consumption import grid
import sys
from decimal import Decimal
from typing import Dict, List, Optional, cast

from django.db.models import Sum
from django.db.models.functions import TruncDate
from django.utils import timezone

import dsmr_consumption.services
import dsmr_stats.services
from dsmr_consumption.models.consumption import GasConsumption
from dsmr_consumption.models.energysupplier import EnergySupplierPrice
from dsmr_datalogger.models.reading import DsmrReading
from dsmr_stats.models.statistics import DayStatistics, HourStatistics


def recalculate_statistics_from_meter_positions(dry_run: bool = False, batch_size: int = 90) -> None:  # noqa: C901
    """Retroactively recalculates DayStatistics totals using stored meter positions (fixes #1770).

    Processes days newest-first in batches of `batch_size` to limit memory use.
    In write mode, price contracts are resolved in Python from a single prefetched
    queryset and modified records are flushed with bulk_update once per batch.
    """
    today = timezone.localtime(timezone.now()).date()

    all_days: List[datetime.date] = list(
        DayStatistics.objects.filter(day__lt=today).order_by("-day").values_list("day", flat=True)
    )

    # Prefetch all price contracts once to avoid one SELECT per day.
    all_prices: List[EnergySupplierPrice] = list(EnergySupplierPrice.objects.all())

    updated = 0
    unchanged = 0
    skipped = 0
    total = len(all_days)
    processed = 0
    output_lines: List[str] = []

    for batch_start in range(0, total, batch_size):
        batch_days = all_days[batch_start : batch_start + batch_size]

        # Fetch current batch records plus their next-day neighbours for delta calculation.
        next_days = [d + datetime.timedelta(days=1) for d in batch_days]
        records: Dict[datetime.date, DayStatistics] = {
            r.day: r for r in DayStatistics.objects.filter(day__in=set(batch_days) | set(next_days))
        }

        to_save: List[DayStatistics] = []

        for day in batch_days:
            current_record = records.get(day)
            if current_record is None:
                processed += 1
                _print_progress(processed, total, updated, unchanged, skipped)
                continue

            next_record = records.get(day + datetime.timedelta(days=1))

            if next_record is None:
                output_lines.append(" - [SKIP] No next-day record for: {}".format(day))
                skipped += 1
                processed += 1
                _print_progress(processed, total, updated, unchanged, skipped)
                continue

            deltas, delta_msg = _electricity_deltas(current_record, next_record)
            if delta_msg:
                output_lines.append(delta_msg)
            if deltas is None:
                skipped += 1
                processed += 1
                _print_progress(processed, total, updated, unchanged, skipped)
                continue

            new_e1, new_e2, new_e1_ret, new_e2_ret = deltas
            new_gas, gas_msg = _gas_delta(current_record, next_record)
            if gas_msg:
                output_lines.append(gas_msg)

            try:
                prices = _resolve_prices(day=current_record.day, all_prices=all_prices)
            except EnergySupplierPrice.DoesNotExist:
                if not dry_run:
                    output_lines.append("   [!] No prices found for {}, using zero fallback".format(current_record.day))
                prices = dsmr_consumption.services.get_fallback_prices()

            if prices.dynamic:
                output_lines.append(f"Skipping {current_record.day}: dynamic prices require interval readings")
                skipped += 1
                continue
            fixed_cost = grid.fixed(prices, current_record.day)
            electricity1_cost = dsmr_consumption.services.round_decimal(
                (new_e1 * prices.electricity_delivered_1_price) - (new_e1_ret * prices.electricity_returned_1_price)
            )
            electricity2_cost = dsmr_consumption.services.round_decimal(
                (new_e2 * prices.electricity_delivered_2_price) - (new_e2_ret * prices.electricity_returned_2_price)
            )
            total_cost = electricity1_cost + electricity2_cost + fixed_cost

            new_gas_cost: Optional[Decimal] = None
            if new_gas is not None:
                new_gas_cost = dsmr_consumption.services.round_decimal(new_gas * prices.gas_price)
                total_cost += new_gas_cost
            elif current_record.gas_cost is not None:
                total_cost += current_record.gas_cost

            total_cost = dsmr_consumption.services.round_decimal(total_cost)

            changed = (
                new_e1 != current_record.electricity1
                or new_e2 != current_record.electricity2
                or new_e1_ret != current_record.electricity1_returned
                or new_e2_ret != current_record.electricity2_returned
                or (new_gas is not None and new_gas != current_record.gas)
                or electricity1_cost != current_record.electricity1_cost
                or electricity2_cost != current_record.electricity2_cost
                or fixed_cost != current_record.fixed_cost
                or total_cost != current_record.total_cost
            )

            if not changed:
                unchanged += 1
                processed += 1
                _print_progress(processed, total, updated, unchanged, skipped)
                continue

            suffix = " [DRY RUN]" if dry_run else ""
            output_lines.append(" - Recalculating: {}{}".format(current_record.day, suffix))
            if new_e1 != current_record.electricity1:
                output_lines.append("   electricity1:          {} -> {}".format(current_record.electricity1, new_e1))
            if new_e2 != current_record.electricity2:
                output_lines.append("   electricity2:          {} -> {}".format(current_record.electricity2, new_e2))
            if new_e1_ret != current_record.electricity1_returned:
                output_lines.append(
                    "   electricity1_returned: {} -> {}".format(current_record.electricity1_returned, new_e1_ret)
                )
            if new_e2_ret != current_record.electricity2_returned:
                output_lines.append(
                    "   electricity2_returned: {} -> {}".format(current_record.electricity2_returned, new_e2_ret)
                )
            if new_gas is not None and new_gas != current_record.gas:
                output_lines.append("   gas:                   {} -> {}".format(current_record.gas, new_gas))
            if electricity1_cost != current_record.electricity1_cost:
                output_lines.append(
                    "   electricity1_cost:     {} -> {}".format(current_record.electricity1_cost, electricity1_cost)
                )
            if electricity2_cost != current_record.electricity2_cost:
                output_lines.append(
                    "   electricity2_cost:     {} -> {}".format(current_record.electricity2_cost, electricity2_cost)
                )
            if fixed_cost != current_record.fixed_cost:
                output_lines.append("   fixed_cost:            {} -> {}".format(current_record.fixed_cost, fixed_cost))
            if total_cost != current_record.total_cost:
                output_lines.append("   total_cost:            {} -> {}".format(current_record.total_cost, total_cost))

            if not dry_run:
                for key, value in grid.daily(prices, current_record.day).items():
                    setattr(current_record, key, value)
                _apply_recalculated_day(
                    current_record,
                    new_e1,
                    new_e2,
                    new_e1_ret,
                    new_e2_ret,
                    electricity1_cost,
                    electricity2_cost,
                    fixed_cost,
                    total_cost,
                    new_gas,
                    new_gas_cost,
                )
                to_save.append(current_record)

            updated += 1
            processed += 1
            _print_progress(processed, total, updated, unchanged, skipped)

        if to_save:
            _bulk_update_day_statistics(to_save)

        _print_progress(processed, total, updated, unchanged, skipped)

    _flush_output(output_lines)
    print("Done. Updated: {}, Unchanged: {}, Skipped: {}".format(updated, unchanged, skipped))


def _print_progress(
    current: int, total: int, updated: int = 0, unchanged: int = 0, skipped: int = 0, width: int = 40
) -> None:
    if not sys.stdout.isatty():
        return
    filled = int(width * current / total) if total else width
    bar = "#" * filled + "." * (width - filled)
    pct = int(100 * current / total) if total else 100
    print(
        "\r[{}] {}/{} ({}%) | OK: {} Fixed: {} Skipped: {}".format(
            bar, current, total, pct, unchanged, updated, skipped
        ),
        end="",
        flush=True,
    )


def _flush_output(lines: List[str]) -> None:
    if sys.stdout.isatty():
        print()  # move past the progress bar
    if lines:
        print("\n".join(lines))
        print()


def recalculate_hour_statistics(dry_run: bool = False, batch_size: int = 2160) -> None:  # noqa: C901
    """Retroactively recalculates HourStatistics electricity and gas totals using cross-boundary anchors (fixes #1770).

    Processes hours newest-first in batches of `batch_size`. Per batch, all required
    DsmrReading anchor records are fetched in two queries (window + preceding record),
    then resolved via binary search — avoiding two DB queries per hour. Gas readings are handled the same way.
    In write mode, changed records are flushed with bulk_update once per batch.
    """
    updated = 0
    unchanged = 0
    skipped = 0
    output_lines: List[str] = []

    all_hour_ids: List[int] = list(HourStatistics.objects.order_by("-hour_start").values_list("id", flat=True))
    total = len(all_hour_ids)
    processed = 0

    for batch_start in range(0, total, batch_size):
        batch_ids = all_hour_ids[batch_start : batch_start + batch_size]
        hours = list(HourStatistics.objects.filter(id__in=batch_ids).order_by("hour_start"))

        if not hours:
            continue

        window_start = hours[0].hour_start
        window_end = hours[-1].hour_start + datetime.timedelta(hours=1)

        # Fetch DsmrReading records that span this batch's time window plus the one just before it.
        dr_before = DsmrReading.objects.processed().filter(timestamp__lt=window_start).order_by("-timestamp").first()
        dr_in_window: List[DsmrReading] = list(
            DsmrReading.objects.processed()
            .filter(timestamp__gte=window_start, timestamp__lte=window_end)
            .order_by("timestamp")
        )

        all_dr: List[DsmrReading] = ([dr_before] if dr_before else []) + dr_in_window
        ec_timestamps = [r.timestamp for r in all_dr]

        # GasConsumption records for this batch's window, plus the one just before it.
        gas_before = GasConsumption.objects.filter(read_at__lt=window_start).order_by("-read_at").first()
        gas_in_window: List[GasConsumption] = list(
            GasConsumption.objects.filter(read_at__gte=window_start, read_at__lt=window_end).order_by("read_at")
        )
        all_gas: List[GasConsumption] = ([gas_before] if gas_before else []) + gas_in_window
        gas_timestamps = [r.read_at for r in all_gas]

        to_save: List[HourStatistics] = []

        for hour in hours:
            hour_end = hour.hour_start + datetime.timedelta(hours=1)

            idx_start = bisect.bisect_right(ec_timestamps, hour.hour_start) - 1
            idx_end = bisect.bisect_right(ec_timestamps, hour_end) - 1

            if idx_start < 0 or idx_end < 0:
                output_lines.append(
                    " - [SKIP] Missing DsmrReading anchor(s) for: {}".format(timezone.localtime(hour.hour_start))
                )
                skipped += 1
                processed += 1
                _print_progress(processed, total, updated, unchanged, skipped)
                continue

            new_e1, new_e2, new_e1_ret, new_e2_ret = _hour_electricity_deltas(all_dr[idx_start : idx_end + 1])

            gas_start = bisect.bisect_left(gas_timestamps, hour.hour_start)
            gas_end = bisect.bisect_left(gas_timestamps, hour_end)
            new_gas = dsmr_stats.services.hourly_gas(
                readings=all_gas[gas_start:gas_end],
                previous=all_gas[gas_start - 1] if gas_start > 0 else None,
            )

            changed = (
                new_e1 != hour.electricity1
                or new_e2 != hour.electricity2
                or new_e1_ret != hour.electricity1_returned
                or new_e2_ret != hour.electricity2_returned
                or (new_gas is not None and new_gas != hour.gas)
            )

            if not changed:
                unchanged += 1
                processed += 1
                _print_progress(processed, total, updated, unchanged, skipped)
                continue

            suffix = " [DRY RUN]" if dry_run else ""
            output_lines.append(" - Recalculating: {}{}".format(timezone.localtime(hour.hour_start), suffix))
            if new_e1 != hour.electricity1:
                output_lines.append("   electricity1:          {} -> {}".format(hour.electricity1, new_e1))
            if new_e2 != hour.electricity2:
                output_lines.append("   electricity2:          {} -> {}".format(hour.electricity2, new_e2))
            if new_e1_ret != hour.electricity1_returned:
                output_lines.append("   electricity1_returned: {} -> {}".format(hour.electricity1_returned, new_e1_ret))
            if new_e2_ret != hour.electricity2_returned:
                output_lines.append("   electricity2_returned: {} -> {}".format(hour.electricity2_returned, new_e2_ret))
            if new_gas is not None and new_gas != hour.gas:
                output_lines.append("   gas:                   {} -> {}".format(hour.gas, new_gas))

            if not dry_run:
                hour.electricity1 = new_e1
                hour.electricity2 = new_e2
                hour.electricity1_returned = new_e1_ret
                hour.electricity2_returned = new_e2_ret
                if new_gas is not None:
                    hour.gas = new_gas
                to_save.append(hour)

            updated += 1
            processed += 1
            _print_progress(processed, total, updated, unchanged, skipped)

        if to_save:
            HourStatistics.objects.bulk_update(
                to_save, ["electricity1", "electricity2", "electricity1_returned", "electricity2_returned", "gas"]
            )

        _print_progress(processed, total, updated, unchanged, skipped)

    _flush_output(output_lines)
    print("Done. Updated: {}, Unchanged: {}, Skipped: {}".format(updated, unchanged, skipped))


def _hour_electricity_deltas(readings: List[DsmrReading]) -> List[Decimal]:
    """Electricity delivered (tariff 1, 2) and returned (tariff 1, 2) over chronological readings of an hour."""
    fields = ("electricity_delivered_1", "electricity_delivered_2", "electricity_returned_1", "electricity_returned_2")
    first, last = readings[0], readings[-1]
    deltas = [getattr(last, field) - getattr(first, field) for field in fields]

    # A decrease means the counter restarted, as caused by a meter replacement.
    for index, field in enumerate(fields):
        if deltas[index] < 0:
            deltas[index] = dsmr_consumption.services.counter_delta([getattr(r, field) for r in readings])

    return deltas


def _resolve_prices(day: datetime.date, all_prices: List[EnergySupplierPrice]) -> EnergySupplierPrice:
    """Resolves the applicable price contract(s) for `day` from a pre-fetched list.

    Mirrors dsmr_consumption.services.get_day_prices() but operates entirely in Python,
    avoiding a database round-trip per day.
    """
    contracts = [p for p in all_prices if p.start <= day <= p.end]

    if len(contracts) == 1:
        return contracts[0]

    if not contracts:
        raise EnergySupplierPrice.DoesNotExist()

    combined = dsmr_consumption.services.get_fallback_prices()

    for field in (
        "electricity_delivered_1_price",
        "electricity_delivered_2_price",
        "gas_price",
        "electricity_returned_1_price",
        "electricity_returned_2_price",
        "fixed_daily_cost",
        *grid.ANNUAL,
    ):
        values = [getattr(c, field) for c in contracts if getattr(c, field) > 0]
        if len(values) == 1:
            setattr(combined, field, values[0])

    return combined


def _electricity_deltas(
    current_record: DayStatistics, next_record: DayStatistics
) -> tuple[Optional[tuple], Optional[str]]:
    """Returns ((e1, e2, e1r, e2r), message) — tuple is None and message is set when the day must be skipped."""
    readings = [
        current_record.electricity1_reading,
        current_record.electricity2_reading,
        current_record.electricity1_returned_reading,
        current_record.electricity2_returned_reading,
        next_record.electricity1_reading,
        next_record.electricity2_reading,
        next_record.electricity1_returned_reading,
        next_record.electricity2_returned_reading,
    ]
    if any(v is None for v in readings):
        return None, " - [SKIP] NULL electricity reading(s) for: {}".format(current_record.day)

    cur_e1 = cast(Decimal, current_record.electricity1_reading)
    cur_e2 = cast(Decimal, current_record.electricity2_reading)
    cur_e1r = cast(Decimal, current_record.electricity1_returned_reading)
    cur_e2r = cast(Decimal, current_record.electricity2_returned_reading)
    nxt_e1 = cast(Decimal, next_record.electricity1_reading)
    nxt_e2 = cast(Decimal, next_record.electricity2_reading)
    nxt_e1r = cast(Decimal, next_record.electricity1_returned_reading)
    nxt_e2r = cast(Decimal, next_record.electricity2_returned_reading)

    new_e1 = nxt_e1 - cur_e1
    new_e2 = nxt_e2 - cur_e2
    new_e1_ret = nxt_e1r - cur_e1r
    new_e2_ret = nxt_e2r - cur_e2r

    if any(v < 0 for v in [new_e1, new_e2, new_e1_ret, new_e2_ret]):
        return None, " - [WARN] Negative electricity delta (possible meter replacement) for: {}".format(
            current_record.day
        )

    return (new_e1, new_e2, new_e1_ret, new_e2_ret), None


def _gas_delta(current_record: DayStatistics, next_record: DayStatistics) -> tuple[Optional[Decimal], Optional[str]]:
    """Returns (gas_delta, message) — delta is None when gas update must be skipped."""
    if current_record.gas_reading is None or next_record.gas_reading is None:
        return None, None
    delta = next_record.gas_reading - current_record.gas_reading
    if delta < 0:
        return None, " - [WARN GAS] Negative gas delta for: {}, skipping gas update".format(current_record.day)
    return delta, None


def _apply_recalculated_day(
    record: DayStatistics,
    new_e1: Decimal,
    new_e2: Decimal,
    new_e1_ret: Decimal,
    new_e2_ret: Decimal,
    electricity1_cost: Decimal,
    electricity2_cost: Decimal,
    fixed_cost: Decimal,
    total_cost: Decimal,
    new_gas: Optional[Decimal],
    new_gas_cost: Optional[Decimal],
) -> None:
    """Mutates `record` in-place; caller is responsible for persisting via bulk_update."""
    record.electricity1 = new_e1
    record.electricity2 = new_e2
    record.electricity1_returned = new_e1_ret
    record.electricity2_returned = new_e2_ret
    record.electricity1_cost = electricity1_cost
    record.electricity2_cost = electricity2_cost
    record.fixed_cost = fixed_cost
    record.total_cost = total_cost

    if new_gas is not None and new_gas_cost is not None:
        record.gas = new_gas
        record.gas_cost = new_gas_cost


def _bulk_update_day_statistics(records: List[DayStatistics]) -> None:
    fields = [
        "electricity1",
        "electricity2",
        "electricity1_returned",
        "electricity2_returned",
        "electricity1_cost",
        "electricity2_cost",
        "fixed_cost",
        *grid.FIELDS,
        "total_cost",
        "gas",
        "gas_cost",
    ]
    DayStatistics.objects.bulk_update(records, fields)


def recalculate_prices(batch_size: int = 365) -> None:
    """Retroactively sets the prices for all statistics. E.g. when the user has altered the prices in the past.

    Prefetches all price contracts once and accumulates changes for bulk_update per batch,
    avoiding one SELECT and one UPDATE per day.
    """
    all_prices: List[EnergySupplierPrice] = list(EnergySupplierPrice.objects.all())
    to_save: List[DayStatistics] = []
    total = DayStatistics.objects.count()
    processed = 0
    output_lines: List[str] = []

    for current_day in DayStatistics.objects.order_by("-day").iterator(chunk_size=batch_size):
        try:
            prices = _resolve_prices(day=current_day.day, all_prices=all_prices)
        except EnergySupplierPrice.DoesNotExist:
            output_lines.append("   [!] No prices found for this day, using zero fallback")
            prices = dsmr_consumption.services.get_fallback_prices()

        if prices.dynamic:
            try:
                apply_dynamic_contract(current_day)
            except LookupError as exc:
                output_lines.append(f"Skipped {current_day.day}: {exc}")
                continue
        else:
            _apply_fixed_contract(current_day, prices)

        current_day.price_pending = False
        to_save.append(current_day)
        processed += 1
        _print_progress(processed, total)

        if len(to_save) >= batch_size:
            _bulk_update_day_price_fields(to_save)
            to_save = []

    if to_save:
        _bulk_update_day_price_fields(to_save)

    _flush_output(output_lines)
    print("Done.")


def _bulk_update_day_price_fields(records: List[DayStatistics]) -> None:
    DayStatistics.objects.bulk_update(
        records,
        [
            "electricity1_cost",
            "electricity2_cost",
            "fixed_cost",
            "gas_cost",
            "total_cost",
            "price_pending",
            *grid.FIELDS,
        ],
    )


def analyze_data_quality() -> None:
    """Analyses statistics data quality against raw meter readings (read-only, no writes)."""
    _analyze_day_vs_meter_positions()
    _analyze_hour_vs_day()


def _analyze_day_vs_meter_positions() -> None:
    """Check DayStatistics electricity/gas totals against consecutive meter-position deltas."""
    threshold = Decimal("0.001")
    print("=== DayStatistics vs Meter Position Deltas ===")

    all_days: List[DayStatistics] = list(DayStatistics.objects.order_by("day"))
    pairs = [
        (all_days[i], all_days[i + 1])
        for i in range(len(all_days) - 1)
        if all_days[i + 1].day == all_days[i].day + datetime.timedelta(days=1)
    ]

    total = len(pairs)
    mismatches = 0

    for current, nxt in pairs:
        deltas, _ = _electricity_deltas(current, nxt)
        new_gas, _ = _gas_delta(current, nxt)

        bad = []
        if deltas is not None:
            exp_e1, exp_e2, exp_e1_ret, exp_e2_ret = deltas
            for name, exp, got in [
                ("electricity1", exp_e1, current.electricity1),
                ("electricity2", exp_e2, current.electricity2),
                ("electricity1_returned", exp_e1_ret, current.electricity1_returned),
                ("electricity2_returned", exp_e2_ret, current.electricity2_returned),
            ]:
                if got is not None and abs(exp - got) > threshold:
                    bad.append((name, exp, got, float(exp - got)))

        if new_gas is not None and current.gas is not None:
            gas_diff = new_gas - current.gas
            if abs(gas_diff) > threshold:
                bad.append(("gas", new_gas, current.gas, float(gas_diff)))

        if bad:
            mismatches += 1
            print("  [MISMATCH] {}:".format(current.day))
            for name, exp, got, diff in bad:
                print("    {:24s}  expected={} stored={} diff={:.6f}".format(name + ":", exp, got, diff))

    print("Result: {} mismatches in {} consecutive day pairs.\n".format(mismatches, total))


def _analyze_hour_vs_day() -> None:
    """Check that HourStatistics electricity sums per day match DayStatistics totals."""
    threshold = Decimal("0.001")
    print("=== HourStatistics Sum vs DayStatistics ===")

    local_tz = timezone.get_current_timezone()
    hour_sums = list(
        HourStatistics.objects.annotate(local_day=TruncDate("hour_start", tzinfo=local_tz))
        .values("local_day")
        .annotate(
            sum_e1=Sum("electricity1"),
            sum_e2=Sum("electricity2"),
            sum_e1_ret=Sum("electricity1_returned"),
            sum_e2_ret=Sum("electricity2_returned"),
        )
        .order_by("local_day")
    )

    day_stats: Dict[datetime.date, DayStatistics] = {r.day: r for r in DayStatistics.objects.all()}

    total = len(hour_sums)
    mismatches = 0

    for row in hour_sums:
        day = row["local_day"]
        ds = day_stats.get(day)
        if ds is None:
            continue

        bad = []
        for name, s, d in [
            ("electricity1", row["sum_e1"], ds.electricity1),
            ("electricity2", row["sum_e2"], ds.electricity2),
            ("electricity1_returned", row["sum_e1_ret"], ds.electricity1_returned),
            ("electricity2_returned", row["sum_e2_ret"], ds.electricity2_returned),
        ]:
            if s is not None and d is not None and abs(s - d) > threshold:
                bad.append((name, s, d, float(s - d)))

        if bad:
            mismatches += 1
            print("  [MISMATCH] {}:".format(day))
            for name, s, d, diff in bad:
                print("    {:24s}  hour_sum={} day_stat={} diff={:.6f}".format(name + ":", s, d, diff))

    print("Result: {} mismatches in {} days with hour data.\n".format(mismatches, total))


def _apply_fixed_contract(current_day: DayStatistics, prices: EnergySupplierPrice) -> None:
    for key, value in grid.daily(prices, current_day.day).items():
        setattr(current_day, key, value)
    current_day.fixed_cost = grid.fixed(prices, current_day.day)
    current_day.electricity1_cost = dsmr_consumption.services.round_decimal(
        (current_day.electricity1 * prices.electricity_delivered_1_price)
        - (current_day.electricity1_returned * prices.electricity_returned_1_price)
    )
    current_day.electricity2_cost = dsmr_consumption.services.round_decimal(
        (current_day.electricity2 * prices.electricity_delivered_2_price)
        - (current_day.electricity2_returned * prices.electricity_returned_2_price)
    )

    total_cost = current_day.electricity1_cost + current_day.electricity2_cost + current_day.fixed_cost

    if current_day.gas is not None:
        current_day.gas_cost = dsmr_consumption.services.round_decimal(current_day.gas * prices.gas_price)
        total_cost += current_day.gas_cost

    current_day.total_cost = dsmr_consumption.services.round_decimal(total_cost)


def apply_dynamic_contract(record: DayStatistics) -> None:
    """Replace only the cost fields when interval data matches the archived volumes."""
    totals = dsmr_consumption.services.day_consumption(record.day)
    if totals.get("price_pending"):
        raise LookupError("Missing prices or readings")
    for field in ("electricity1", "electricity2", "electricity1_returned", "electricity2_returned", "gas"):
        if (getattr(record, field) or 0) != (totals.get(field) or 0):
            raise LookupError(f"Archived {field} differs from interval readings")
    for field in ("electricity1_cost", "electricity2_cost", "fixed_cost", "gas_cost", "total_cost", *grid.FIELDS):
        setattr(record, field, totals.get(field, 0))
    record.price_pending = False
