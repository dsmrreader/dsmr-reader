from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.test import TestCase, override_settings

from dsmr_consumption import dynamic
from dsmr_consumption.models.energysupplier import EnergySupplierPrice, MarketDay


class TestDynamic(TestCase):
    def test_negative_price(self):
        c = EnergySupplierPrice(
            supplier="Example",
            purchase_fee=Decimal("0.02"),
            energy_tax=Decimal("0.01"),
            return_fee=Decimal("0.01"),
            vat=21,
            return_vat=0,
        )
        self.assertEqual(dynamic.electricity(c, Decimal("-0.10")), (Decimal("-0.0847"), Decimal("-0.11")))

    def test_gas_switch(self):
        day = date(2026, 1, 1)
        for offset in (0, 1):
            MarketDay.objects.create(
                source="manual", interval=1440, day=day - timedelta(days=offset), prices=[str(offset + 1)]
            )
        c = EnergySupplierPrice(source="manual", dynamic_gas=True, vat=0)
        change, _ = dynamic.bounds(day, 1440)
        dynamic.current(c, change - timedelta(seconds=1), True)
        self.assertEqual(c.gas_price, 2)
        dynamic.current(c, change, True)
        self.assertEqual(c.gas_price, 1)

    @override_settings(TIME_ZONE="Europe/Amsterdam")
    def test_current_distinguishes_repeated_quarter_at_end_of_dst(self):
        day = date(2026, 10, 25)
        prices = ["0"] * 100
        prices[9] = "0.12"
        prices[13] = "0.34"
        MarketDay.objects.create(source="manual", day=day, interval=15, prices=prices)
        contract = EnergySupplierPrice(source="manual", dynamic=True, interval=15, vat=0)
        amsterdam = ZoneInfo("Europe/Amsterdam")

        for fold, expected_price in [(0, Decimal("0.12")), (1, Decimal("0.34"))]:
            with self.subTest(fold=fold):
                stamp = datetime(2026, 10, 25, 2, 15, tzinfo=amsterdam, fold=fold)
                dynamic.current(contract, stamp)
                self.assertEqual(contract.electricity_delivered_1_price, expected_price)

    def test_quarter_boundaries(self):
        from dsmr_consumption.models.consumption import ElectricityConsumption

        day = date(2026, 1, 1)
        contract = EnergySupplierPrice(source="manual", dynamic=True, interval=15, vat=0)
        start, _ = dynamic.bounds(day, 15)
        MarketDay.objects.create(source="manual", day=day, interval=15, prices=["0.20", "-0.10"] + ["0"] * 94)
        for i in range(97):
            ElectricityConsumption.objects.create(
                read_at=start + timedelta(minutes=15 * i),
                delivered_1=min(i, 2),
                delivered_2=0,
                returned_1=0,
                returned_2=int(i >= 2),
                currently_delivered=0,
                currently_returned=0,
            )
        result = {}
        dynamic.calculate(contract, day, result)
        self.assertEqual(result["electricity1_cost"], Decimal("0.10"))
        self.assertEqual(result["electricity2_cost"], Decimal("0.10"))
        self.assertEqual(result["total_cost"], Decimal("0.20"))
        ElectricityConsumption.objects.filter(read_at=start + timedelta(minutes=15)).delete()
        with self.assertRaises(dynamic.IncompleteDay):
            dynamic.calculate(contract, day, {})

    def test_overlapping_contract(self):
        from dsmr_consumption.forms import EnergySupplierPriceForm

        day = date(2026, 1, 1)
        EnergySupplierPrice.objects.create(start=day, end=day, description="fixed")
        form = EnergySupplierPriceForm(
            data=dict(
                start=day - dynamic.DAY,
                end=day + dynamic.DAY,
                description="New",
                supplier="Example",
                source="manual",
                dynamic=True,
                interval=60,
                vat=21,
                return_vat=0,
                purchase_fee=0,
                return_fee=0,
                energy_tax=0,
                gas_fee=0,
                gas_tax=0,
                fixed_daily_cost=0,
                gas_price=0,
                electricity_delivered_1_price=0,
                electricity_delivered_2_price=0,
                electricity_returned_1_price=0,
                electricity_returned_2_price=0,
            )
        )
        self.assertFalse(form.is_valid())
        self.assertIn("Combine", str(form.non_field_errors()))

    def test_missing_prices_preserve_consumption(self):
        from dsmr_consumption.models.consumption import ElectricityConsumption
        from dsmr_consumption.services import day_consumption

        day = date(2025, 1, 1)
        EnergySupplierPrice.objects.create(start=day, end=day, dynamic=True, supplier="Example")
        start, _ = dynamic.bounds(day, 60)
        for i in range(2):
            ElectricityConsumption.objects.create(
                read_at=start + timedelta(minutes=i),
                delivered_1=i,
                delivered_2=0,
                returned_1=0,
                returned_2=0,
                currently_delivered=0,
                currently_returned=0,
            )
        data = day_consumption(day)
        self.assertTrue(data["price_pending"])
        self.assertEqual(data["electricity1"], 1)

    def test_manual_prices(self):
        from django.core.management import call_command, CommandError

        for count, day in [(23, "2025-03-30"), (25, "2025-10-26")]:
            call_command("dsmr_market_day", day, "60", *(["-0.12"] * count))
            with self.assertRaises(CommandError):
                call_command("dsmr_market_day", day, "60", *(["0.11"] * 24))
        self.assertEqual(MarketDay.objects.count(), 2)
