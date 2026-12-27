from datetime import date

import requests
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from dsmr_consumption import dynamic, history
from dsmr_consumption.models.energysupplier import EnergySupplierPrice


class Command(BaseCommand):
    help = "Cache historical prices for an inclusive date range and optionally recalculate archived costs."

    def add_arguments(self, parser):
        parser.add_argument("start", type=date.fromisoformat)
        parser.add_argument("end", type=date.fromisoformat)
        parser.add_argument("--recalculate", action="store_true")
        parser.add_argument("--dry-run", action="store_true", help="Fetch and validate but roll back all writes.")
        parser.add_argument("--offline", action="store_true", help="Use cached prices only.")

    def handle(self, *args, **options):
        day = options["start"]
        if day > options["end"]:
            raise CommandError("Start must precede or equal end")
        failures = 0
        if options["dry_run"]:
            self.stdout.write("Dry run. Changes will be rolled back.")
        while True:
            try:
                self.process_day(day, options)
            except (requests.RequestException, ValueError, LookupError, ArithmeticError, TypeError) as exc:
                self.stderr.write(f"{day}: {exc}")
                failures += 1
                if isinstance(exc, requests.HTTPError) and exc.response is not None and exc.response.status_code == 429:
                    raise CommandError("Rate limited. Retry later.") from exc
            if day == options["end"]:
                break
            day += dynamic.DAY
        if failures:
            raise CommandError(f"Could not process {failures} days")

    def process_day(self, day, options):
        contracts = list(EnergySupplierPrice.objects.filter(start__lte=day, end__gte=day))
        if not any(c.dynamic for c in contracts):
            return
        if len(contracts) != 1:
            raise dynamic.IncompleteDay("Overlapping contracts")
        contract = contracts[0]
        with transaction.atomic():
            for target, interval in dynamic.required(day, contract):
                if contract.source == "energyzero" and not options["offline"]:
                    history.fetch_archive(target, interval)
                dynamic.rates(contract, target, interval)
            status = "verified"
            if options["recalculate"]:
                status = history.recalculate(day, contract, options["dry_run"])
            self.stdout.write(f"{day}: {status}")
            if options["dry_run"]:
                transaction.set_rollback(True)
