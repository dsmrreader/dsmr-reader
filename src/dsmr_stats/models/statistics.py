from typing import ClassVar
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from solo.models import SingletonModel

from dsmr_backend.mixins import ModelUpdateMixin


class DayStatistics(ModelUpdateMixin, models.Model):
    """Daily consumption usage summary."""

    day = models.DateField(unique=True, db_index=True, verbose_name=_("Date"))  # type: ignore[var-annotated]

    """ Diffs calculated (field names may be renamed in the future to clarify) """
    electricity1 = models.DecimalField(  # type: ignore[var-annotated]
        max_digits=9,
        decimal_places=3,
        verbose_name=_("Electricity tariff 1 diff"),
        help_text=_("The difference between the first and last reading of the day"),
    )
    electricity2 = models.DecimalField(  # type: ignore[var-annotated]
        max_digits=9,
        decimal_places=3,
        verbose_name=_("Electricity tariff 2 diff"),
        help_text=_("The difference between the first and last reading of the day"),
    )
    electricity1_returned = models.DecimalField(  # type: ignore[var-annotated]
        max_digits=9,
        decimal_places=3,
        verbose_name=_("Electricity tariff 1 returned diff"),
        help_text=_("The difference between the first and last reading of the day"),
    )
    electricity2_returned = models.DecimalField(  # type: ignore[var-annotated]
        max_digits=9,
        decimal_places=3,
        verbose_name=_("Electricity tariff 2 returned diff"),
        help_text=_("The difference between the first and last reading of the day"),
    )
    price_pending = models.BooleanField(default=False)
    grid_electricity = models.DecimalField(_("Electricity network charges"), max_digits=10, decimal_places=2, default=0)
    grid_gas = models.DecimalField(_("Gas network charges"), max_digits=10, decimal_places=2, default=0)
    tax_reduction = models.DecimalField(_("Energy tax reduction"), max_digits=10, decimal_places=2, default=0)
    electricity1_cost = models.DecimalField(  # type: ignore[var-annotated]
        max_digits=8, decimal_places=2, verbose_name=_("Electricity tariff 1 cost")
    )
    electricity2_cost = models.DecimalField(  # type: ignore[var-annotated]
        max_digits=8, decimal_places=2, verbose_name=_("Electricity tariff 2 cost")
    )
    # Gas readings are optional/not guaranteed.
    gas = models.DecimalField(  # type: ignore[var-annotated]
        max_digits=9,
        decimal_places=3,
        null=True,
        default=None,
        verbose_name=_("Gas diff"),
        help_text=_("The difference between the first and last reading of the day"),
    )
    gas_cost = models.DecimalField(  # type: ignore[var-annotated]
        max_digits=8,
        decimal_places=2,
        null=True,
        default=None,
        verbose_name=_("Gas cost"),
    )
    # Temperature readings depend on user settings.
    lowest_temperature = models.DecimalField(  # type: ignore[var-annotated]
        max_digits=4,
        decimal_places=1,
        null=True,
        default=None,
        verbose_name=_("Lowest temperature"),
    )
    highest_temperature = models.DecimalField(  # type: ignore[var-annotated]
        max_digits=4,
        decimal_places=1,
        null=True,
        default=None,
        verbose_name=_("Highest temperature"),
    )
    average_temperature = models.DecimalField(  # type: ignore[var-annotated]
        max_digits=4,
        decimal_places=1,
        null=True,
        default=None,
        verbose_name=_("Average temperature"),
    )
    fixed_cost = models.DecimalField(  # type: ignore[var-annotated]
        max_digits=8, decimal_places=2, default=0, verbose_name=_("Fixed cost")
    )
    total_cost = models.DecimalField(  # type: ignore[var-annotated]
        db_index=True, max_digits=8, decimal_places=2, verbose_name=_("Total cost")
    )

    """ Historic meter positions """
    electricity_reading_timestamp = models.DateTimeField(  # type: ignore[var-annotated]
        null=True,
        blank=True,
        default=None,
        verbose_name=_("Electricity reading timestamp"),
        help_text=_("When the first absolute meter position (for electricity) was read at the start of the day"),
    )
    electricity1_reading = models.DecimalField(  # type: ignore[var-annotated]
        max_digits=9,
        decimal_places=3,
        blank=True,
        null=True,
        default=None,
        verbose_name=_("Electricity tariff 1 reading"),
        help_text=_("The first absolute meter position read at the start of the day"),
    )
    electricity2_reading = models.DecimalField(  # type: ignore[var-annotated]
        max_digits=9,
        decimal_places=3,
        blank=True,
        null=True,
        default=None,
        verbose_name=_("Electricity tariff 2 reading"),
        help_text=_("The first absolute meter position read at the start of the day"),
    )
    electricity1_returned_reading = models.DecimalField(  # type: ignore[var-annotated]
        max_digits=9,
        decimal_places=3,
        blank=True,
        null=True,
        default=None,
        verbose_name=_("Electricity tariff 1 reading"),
        help_text=_("The first absolute meter position read at the start of the day"),
    )
    electricity2_returned_reading = models.DecimalField(  # type: ignore[var-annotated]
        max_digits=9,
        decimal_places=3,
        blank=True,
        null=True,
        default=None,
        verbose_name=_("Electricity tariff 2 reading"),
        help_text=_("The first absolute meter position read at the start of the day"),
    )
    # This one probably differs from the electricity reading used above. It may take a few minutes before gas is updated
    gas_reading_timestamp = models.DateTimeField(  # type: ignore[var-annotated]
        null=True,
        blank=True,
        default=None,
        verbose_name=_("Gas reading timestamp"),
        help_text=_("When the first absolute meter position (for gas) was read at the start of the day"),
    )
    gas_reading = models.DecimalField(  # type: ignore[var-annotated]
        max_digits=9,
        decimal_places=3,
        blank=True,
        null=True,
        default=None,
        verbose_name=_("Gas reading"),
        help_text=_("The first absolute meter position read at the start of the day"),
    )

    @property
    def electricity_merged(self):
        return self.electricity1 + self.electricity2

    @property
    def electricity_returned_merged(self):
        return self.electricity1_returned + self.electricity2_returned

    @property
    def electricity_costs_merged(self):
        return (self.electricity1_cost or 0) + (self.electricity2_cost or 0)

    class Meta:
        default_permissions: ClassVar[tuple[str, ...]] = tuple()
        verbose_name = _("Day statistics (automatically generated data)")
        verbose_name_plural = verbose_name
        ordering = ["day"]

    def __str__(self):
        return "{}: {}".format(self.__class__.__name__, self.day)


class HourStatistics(ModelUpdateMixin, models.Model):
    """Hourly consumption usage summary."""

    hour_start = models.DateTimeField(  # type: ignore[var-annotated]
        unique=True, db_index=True, verbose_name=_("Hour start")
    )

    electricity1 = models.DecimalField(  # type: ignore[var-annotated]
        max_digits=9,
        decimal_places=3,
        verbose_name=_("Electricity 1 (Dutch users: low tariff)"),
    )
    electricity2 = models.DecimalField(  # type: ignore[var-annotated]
        max_digits=9,
        decimal_places=3,
        verbose_name=_("Electricity 2 (Dutch users: normal tariff)"),
    )
    electricity1_returned = models.DecimalField(  # type: ignore[var-annotated]
        max_digits=9,
        decimal_places=3,
        verbose_name=_("Electricity 1 returned (Dutch users: low tariff)"),
    )
    electricity2_returned = models.DecimalField(  # type: ignore[var-annotated]
        max_digits=9,
        decimal_places=3,
        verbose_name=_("Electricity 2 returned (Dutch users: normal tariff)"),
    )

    # Gas readings are optional/not guaranteed. But need to be zero due to averages.
    gas = models.DecimalField(  # type: ignore[var-annotated]
        max_digits=9, decimal_places=3, default=0, verbose_name=_("Gas")
    )

    @property
    def electricity_merged(self):
        return self.electricity1 + self.electricity2

    @property
    def electricity_returned_merged(self):
        return self.electricity1_returned + self.electricity2_returned

    class Meta:
        default_permissions: ClassVar[tuple[str, ...]] = tuple()
        verbose_name = _("Hour statistics (automatically generated data)")
        verbose_name_plural = verbose_name
        ordering = ["hour_start"]

    def __str__(self):
        return "{}: {}".format(self.__class__.__name__, timezone.localtime(self.hour_start))


class ElectricityStatistics(SingletonModel):
    """Keeps track of the highest electricity statistics per phase."""

    highest_usage_l1_timestamp = models.DateTimeField(  # type: ignore[var-annotated]
        null=True,
        blank=True,
        default=None,
        verbose_name=_("Timestamp of highest usage on L1+"),
    )
    highest_usage_l2_timestamp = models.DateTimeField(  # type: ignore[var-annotated]
        null=True,
        blank=True,
        default=None,
        verbose_name=_("Timestamp of highest usage on L2+"),
    )
    highest_usage_l3_timestamp = models.DateTimeField(  # type: ignore[var-annotated]
        null=True,
        blank=True,
        default=None,
        verbose_name=_("Timestamp of highest usage on L3+"),
    )
    highest_return_l1_timestamp = models.DateTimeField(  # type: ignore[var-annotated]
        null=True,
        blank=True,
        default=None,
        verbose_name=_("Timestamp of highest return on L1-"),
    )
    highest_return_l2_timestamp = models.DateTimeField(  # type: ignore[var-annotated]
        null=True,
        blank=True,
        default=None,
        verbose_name=_("Timestamp of highest return on L2-"),
    )
    highest_return_l3_timestamp = models.DateTimeField(  # type: ignore[var-annotated]
        null=True,
        blank=True,
        default=None,
        verbose_name=_("Timestamp of highest return on L3-"),
    )
    lowest_usage_l1_timestamp = models.DateTimeField(  # type: ignore[var-annotated]
        null=True,
        blank=True,
        default=None,
        verbose_name=_("Timestamp of lowest usage on L1+"),
    )
    lowest_usage_l2_timestamp = models.DateTimeField(  # type: ignore[var-annotated]
        null=True,
        blank=True,
        default=None,
        verbose_name=_("Timestamp of lowest usage on L2+"),
    )
    lowest_usage_l3_timestamp = models.DateTimeField(  # type: ignore[var-annotated]
        null=True,
        blank=True,
        default=None,
        verbose_name=_("Timestamp of lowest usage on L3+"),
    )

    highest_usage_l1_value = models.DecimalField(  # type: ignore[var-annotated]
        max_digits=9,
        decimal_places=3,
        null=True,
        blank=True,
        default=None,
        verbose_name=_("Highest usage on L1+ (in kW)"),
    )
    highest_usage_l2_value = models.DecimalField(  # type: ignore[var-annotated]
        max_digits=9,
        decimal_places=3,
        null=True,
        blank=True,
        default=None,
        verbose_name=_("Highest usage on L2+ (in kW)"),
    )
    highest_usage_l3_value = models.DecimalField(  # type: ignore[var-annotated]
        max_digits=9,
        decimal_places=3,
        null=True,
        blank=True,
        default=None,
        verbose_name=_("Highest usage on L3+ (in kW)"),
    )
    highest_return_l1_value = models.DecimalField(  # type: ignore[var-annotated]
        max_digits=9,
        decimal_places=3,
        null=True,
        blank=True,
        default=None,
        verbose_name=_("Highest return on L1- (in kW)"),
    )
    highest_return_l2_value = models.DecimalField(  # type: ignore[var-annotated]
        max_digits=9,
        decimal_places=3,
        null=True,
        blank=True,
        default=None,
        verbose_name=_("Highest return on L2- (in kW)"),
    )
    highest_return_l3_value = models.DecimalField(  # type: ignore[var-annotated]
        max_digits=9,
        decimal_places=3,
        null=True,
        blank=True,
        default=None,
        verbose_name=_("Highest return on L3- (in kW)"),
    )
    lowest_usage_l1_value = models.DecimalField(  # type: ignore[var-annotated]
        max_digits=9,
        decimal_places=3,
        null=True,
        blank=True,
        default=None,
        verbose_name=_("Lowest usage on L1+ (in kW)"),
    )
    lowest_usage_l2_value = models.DecimalField(  # type: ignore[var-annotated]
        max_digits=9,
        decimal_places=3,
        null=True,
        blank=True,
        default=None,
        verbose_name=_("Lowest usage on L2+ (in kW)"),
    )
    lowest_usage_l3_value = models.DecimalField(  # type: ignore[var-annotated]
        max_digits=9,
        decimal_places=3,
        null=True,
        blank=True,
        default=None,
        verbose_name=_("Lowest usage on L3+ (in kW)"),
    )

    def export(self):
        """Converts the data in to ready to use format."""
        data = self.__dict__

        for key in data.keys():
            if key.endswith("_value"):
                try:
                    data[key] = int(data[key] * 1000) or 0
                except TypeError:
                    data[key] = 0

        return data

    class Meta:
        default_permissions: ClassVar[tuple[str, ...]] = tuple()
        verbose_name = _("Electricity statistics")
