from datetime import date, timedelta

from unittest.mock import Mock, patch

from django.test import TestCase

from dsmr_consumption import energyzero
from dsmr_consumption.models.energysupplier import EnergySupplierPrice, MarketDay


class TestEnergyZero(TestCase):
    def test_dst(self):
        for day, count in [(date(2026, 3, 29), 92), (date(2026, 10, 25), 100)]:
            start, end = energyzero.bounds(day, 15)
            rows = []
            for _ in range(count):
                stop = start + timedelta(minutes=15)
                rows.append(dict(start=start.isoformat(), end=stop.isoformat(), price={"value": "-0.1"}))
                start = stop
            self.assertEqual(start, end)
            self.assertEqual(len(energyzero.validate({"base": rows}, day, 15)), count)
            for broken in (rows[:-1], rows[1:], rows + rows[:1]):
                with self.assertRaises(ValueError):
                    energyzero.validate({"base": broken}, day, 15)

    @patch("dsmr_consumption.energyzero.requests.get")
    def test_invalid_fetch(self, get):
        get.return_value.json.return_value = {"base": []}
        with self.assertRaises(ValueError):
            energyzero.fetch(date(2026, 1, 1), 60)
        self.assertFalse(MarketDay.objects.exists())

    @patch("dsmr_consumption.energyzero.requests.get")
    def test_gas_cache(self, get):
        day = date(2025, 3, 29)
        start, end = energyzero.bounds(day, 1440)
        get.return_value.json.return_value = {
            "base": [dict(start=start.isoformat(), end=end.isoformat(), price={"value": "0.31"})]
        }
        for _ in range(2):
            energyzero.fetch(day, 1440)
        get.assert_called_once()
        self.assertEqual(MarketDay.objects.get().prices, ["0.31"])

    @patch("dsmr_consumption.energyzero.fetch")
    def test_disabled_for_manual_or_fixed(self, fetch):
        day = energyzero.clock.localdate()
        EnergySupplierPrice.objects.create(start=day, end=day, dynamic=True, source="manual")
        EnergySupplierPrice.objects.create(start=day, end=day, dynamic=False)
        process = Mock()
        energyzero.run(process)
        fetch.assert_not_called()
        process.delay.assert_called_once_with(hours=12)

    @patch("dsmr_consumption.energyzero.fetch", side_effect=ValueError("not published"))
    def test_retry(self, fetch):
        day = energyzero.clock.localdate()
        EnergySupplierPrice.objects.create(start=day, end=day, dynamic=True)
        process = Mock()
        energyzero.run(process)
        fetch.assert_called_once_with(day, 60, "energyzero")
        process.delay.assert_called_once_with(minutes=30)
