from django import forms
from django.db.models import Q
from django.utils.translation import gettext_lazy as _

from dsmr_consumption.models.energysupplier import EnergySupplierPrice


class EnergySupplierPriceForm(forms.ModelForm):
    class Meta:
        exclude: list[str] = []
        model = EnergySupplierPrice

    def clean_electricity_delivered_1_price(self):
        self._validate_price_defined_for_range("electricity_delivered_1_price")
        return self.cleaned_data.get("electricity_delivered_1_price")

    def clean_electricity_delivered_2_price(self):
        self._validate_price_defined_for_range("electricity_delivered_2_price")
        return self.cleaned_data.get("electricity_delivered_2_price")

    def clean_electricity_returned_1_price(self):
        self._validate_price_defined_for_range("electricity_returned_1_price")
        return self.cleaned_data.get("electricity_returned_1_price")

    def clean_electricity_returned_2_price(self):
        self._validate_price_defined_for_range("electricity_returned_2_price")
        return self.cleaned_data.get("electricity_returned_2_price")

    def clean_gas_price(self):
        self._validate_price_defined_for_range("gas_price")
        return self.cleaned_data.get("gas_price")

    def clean_fixed_daily_cost(self):
        self._validate_price_defined_for_range("fixed_daily_cost")
        return self.cleaned_data.get("fixed_daily_cost")

    def _validate_price_defined_for_range(self, field_name):
        # Skip empty (or zeroed) fields in form.
        if not self.cleaned_data.get(field_name):
            return

        current_start = self.cleaned_data.get("start")
        current_end = self.cleaned_data.get("end")

        if current_start is None or current_end is None:
            raise forms.ValidationError(_("Please fix contract start/end first"))

        existing_contracts = EnergySupplierPrice.objects.exclude(
            # Not do block ourselves.
            pk=self.instance.pk
        ).filter(Q(start__lte=current_start, end__gte=current_start) | Q(start__lte=current_end, end__gte=current_end))

        if not existing_contracts:
            return

        for current_existing_contract in existing_contracts:
            # Skip zeroed fields in existing contract.
            if getattr(current_existing_contract, field_name) == 0:
                continue

            raise forms.ValidationError(
                _(
                    "This price is already set by another contract within a colliding date range ({} / {}): {}".format(
                        current_existing_contract.start,
                        current_existing_contract.end,
                        current_existing_contract.description,
                    )
                )
            )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["fixed_daily_cost"].label = _("Supplier standing charge (€/day)")
        if self.is_bound:
            self.data = self.data.copy()
            for field in ("grid_electricity_annual", "grid_gas_annual", "tax_reduction_annual"):
                self.data.setdefault(self.add_prefix(field), getattr(self.instance, field))

        if self.is_bound and not self.data.get(self.add_prefix("dynamic")):
            self.data = self.data.copy()
            for field in (
                "source",
                "interval",
                "purchase_fee",
                "return_fee",
                "energy_tax",
                "gas_tax",
                "gas_fee",
                "vat",
                "return_vat",
            ):
                self.data.setdefault(self.add_prefix(field), getattr(self.instance, field))

    def clean(self):
        data = super().clean()
        start, end = data.get("start"), data.get("end")
        if not start or not end:
            return data
        if start > end:
            raise forms.ValidationError(_("The end date precedes the start date."))
        others = EnergySupplierPrice.objects.exclude(pk=self.instance.pk).filter(start__lte=end, end__gte=start)
        for name in ("grid_electricity_annual", "grid_gas_annual", "tax_reduction_annual"):
            if data.get(name) and others.filter(**{name + "__gt": 0}).exists():
                self.add_error(name, _("Another contract already covers this annual charge in the selected period."))
        if data.get("dynamic"):
            self.validate_dynamic(data, others)
        elif data.get("dynamic_gas") or others.filter(dynamic=True).exists():
            raise forms.ValidationError(_("Dynamic gas requires dynamic electricity and contracts must not overlap."))
        return data

    def validate_dynamic(self, data, others):
        if not data.get("supplier"):
            self.add_error("supplier", _("Enter the energy supplier."))
        if any(value for key, value in data.items() if key.startswith("electricity_")):
            raise forms.ValidationError(_("Set all four fixed electricity prices to zero."))
        if data.get("dynamic_gas") and data.get("gas_price"):
            self.add_error("gas_price", _("Set the fixed gas price to zero."))
        for key in ("vat", "return_vat"):
            if not 0 <= (data.get(key) or 0) <= 100:
                self.add_error(key, _("Enter a percentage from 0 to 100."))
        if others.exists():
            raise forms.ValidationError(
                _("Combine electricity, gas and fixed costs in one dynamic " "contract per period.")
            )
