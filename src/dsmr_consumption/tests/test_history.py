from datetime import date, timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

import requests
from django.core.management import call_command, CommandError
from django.test import TestCase

from dsmr_consumption import dynamic, history
from dsmr_consumption.models.energysupplier import EnergySupplierPrice, MarketDay
from dsmr_stats.models.statistics import DayStatistics, HourStatistics


class TestHistory(TestCase):
    def setUp(self):
        day = self.day = date(2025, 10, 26)
        self.contract = EnergySupplierPrice.objects.create(
            start=day, end=day, dynamic=True, dynamic_gas=True, vat=0, grid_gas_annual=365, supplier="Example"
        )
        self.row = DayStatistics.objects.create(
            day=day,
            electricity1=25,
            electricity2=0,
            electricity1_returned=0,
            electricity2_returned=0,
            gas=25,
            electricity1_cost=0,
            electricity2_cost=0,
            total_cost=42,
            fixed_cost=0,
            price_pending=True,
        )
        start, _ = dynamic.bounds(day, 60)
        for i in range(25):
            HourStatistics.objects.create(
                hour_start=start + timedelta(hours=i),
                electricity1=1,
                electricity2=0,
                electricity1_returned=0,
                electricity2_returned=0,
                gas=1,
            )
        for target, interval in dynamic.required(day, self.contract):
            values = ["-0.10"] * 25 if interval == 60 else ["1" if target < day else "2"]
            MarketDay.objects.create(day=target, interval=interval, source="energyzero", prices=values)

    def invoke(self, *flags):
        call_command(
            "dsmr_dynamic_prices",
            str(self.day),
            str(self.day),
            "--offline",
            "--recalculate",
            *flags,
            stdout=StringIO(),
            stderr=StringIO(),
        )

    def test_preview_and_repeat(self):
        self.invoke("--dry-run")
        self.row.refresh_from_db()
        self.assertEqual(self.row.total_cost, 42)
        for _ in range(2):
            self.invoke()
            self.row.refresh_from_db()
            self.assertEqual(self.row.gas_cost, 43)
            self.assertEqual(self.row.total_cost, Decimal("41.50"))
            self.assertFalse(self.row.price_pending)
            self.assertEqual(self.row.electricity1, 25)

    def test_missing_hour(self):
        HourStatistics.objects.first().delete()
        with self.assertRaises(CommandError):
            self.invoke()
        self.row.refresh_from_db()
        self.assertEqual(self.row.total_cost, 42)

    def test_mismatch(self):
        DayStatistics.objects.update(gas=26)
        with self.assertRaises(CommandError):
            self.invoke()

    def test_fixed_untouched(self):
        EnergySupplierPrice.objects.update(dynamic=False, dynamic_gas=False)
        self.invoke()
        self.row.refresh_from_db()
        self.assertEqual(self.row.total_cost, 42)

    def test_no_quarter_hour_estimates(self):
        self.contract.interval = 15
        with self.assertRaises(dynamic.IncompleteDay):
            history.price_hours(self.row, self.contract)

    @patch("dsmr_consumption.history.requests.post")
    @patch("dsmr_consumption.energyzero.requests.get")
    def test_archive_fallback(self, get, post):
        MarketDay.objects.all().delete()
        response = requests.Response()
        response.status_code = 404
        get.return_value.raise_for_status.side_effect = requests.HTTPError(response=response)
        start, end = dynamic.bounds(self.day, 1440)
        data = {"from": start.isoformat(), "till": end.isoformat(), "energyPriceExcl": "0.32"}
        post.return_value.json.return_value = {"data": {"energyMarketPrices": {"prices": [data]}}}
        history.fetch_archive(self.day, 1440)
        self.assertEqual(MarketDay.objects.get().prices, ["0.32"])
        response.status_code = 429
        with self.assertRaises(requests.HTTPError):
            history.fetch_archive(self.day, 60)
        post.assert_called_once()
