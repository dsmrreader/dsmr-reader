from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from django.core.management.base import BaseCommand, CommandError

from dsmr_consumption.dynamic import bounds
from dsmr_consumption.models.energysupplier import MarketDay


class Command(BaseCommand):
    help = "Store one complete manual price series in chronological order, excluding VAT and fees."

    def add_arguments(self, parser):
        parser.add_argument("day", type=date.fromisoformat)
        parser.add_argument("interval", type=int, choices=(15, 60, 1440))
        parser.add_argument("prices", nargs="+")
        parser.add_argument("--replace", action="store_true")

    def handle(self, *args, **options):
        day, interval = options["day"], options["interval"]
        start, end = bounds(day, interval)
        expected = 1 if interval == 1440 else (end - start) // timedelta(minutes=interval)
        try:
            prices = [Decimal(p) for p in options["prices"]]
        except InvalidOperation as exc:
            raise CommandError("Invalid decimal price") from exc
        if len(prices) != expected or not all(p.is_finite() for p in prices):
            raise CommandError(f"Expected {expected} finite prices")
        save = MarketDay.objects.update_or_create if options["replace"] else MarketDay.objects.get_or_create
        values = [str(p) for p in prices]
        row, _ = save(day=day, interval=interval, source="manual", defaults={"prices": values})
        if row.prices != values:
            raise CommandError("Prices already exist. Use --replace to change them.")
