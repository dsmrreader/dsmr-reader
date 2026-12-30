from datetime import date, timedelta
from decimal import Decimal

from django.test import TestCase
from django.template.loader import render_to_string

from dsmr_consumption import grid
from dsmr_consumption.models.energysupplier import EnergySupplierPrice
from dsmr_stats.models.statistics import DayStatistics


class TestGrid(TestCase):
    def test_calendar(self):
        for year, count in [(2024, 366), (2025, 365)]:
            c = EnergySupplierPrice(
                grid_electricity_annual=Decimal("480.341"), grid_gas_annual=220, tax_reduction_annual=630
            )
            values = [grid.daily(c, date(year, 1, 1) + timedelta(days=i)) for i in range(count)]
            self.assertEqual(sum(grid.net(v) for v in values), Decimal("70.34"))
            self.assertEqual(sum(v["tax_reduction"] for v in values), 630)

    def test_adjust_one_item_twice(self):
        day = date(2026, 12, 1)
        c = EnergySupplierPrice(start=day, end=day, tax_reduction_annual=365, grid_gas_annual=365)
        row = DayStatistics.objects.create(
            day=day,
            electricity1=0,
            electricity2=0,
            electricity1_returned=0,
            electricity2_returned=0,
            electricity1_cost=4,
            electricity2_cost=0,
            total_cost=5,
            fixed_cost=1,
        )
        for _ in range(2):
            grid.update_archive(c, ["tax_reduction_annual"])
        row.refresh_from_db()
        self.assertEqual(row.fixed_cost, 0)
        self.assertEqual(row.total_cost, 4)
        self.assertEqual(row.grid_gas, 0)
        self.assertEqual(row.tax_reduction, 1)
        html = render_to_string("dsmr_consumption/fixed_rows.html", {"costs": vars(row)})
        self.assertIn("Energy tax reduction", html)
        self.assertIn("-1", html)
