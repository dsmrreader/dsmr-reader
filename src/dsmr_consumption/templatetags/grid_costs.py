from django.utils.translation import gettext as _
from django import template

from dsmr_consumption.grid import FIELDS, net

register = template.Library()


@register.filter
def fixed_rows(data):
    parts = {k: data.get(k) or 0 for k in FIELDS}
    fixed = data.get("fixed_cost") or 0
    if not any(parts.values()):
        return [(_("Fixed costs"), fixed)] if fixed else []
    return [
        (_("Supplier standing charge"), fixed - net(parts)),
        (_("Electricity network charges"), parts["grid_electricity"]),
        (_("Gas network charges"), parts["grid_gas"]),
        (_("Energy tax reduction"), -parts["tax_reduction"]),
    ]


@register.filter
def annual_rows(annual):
    if not any(annual.values()):
        return []
    return [
        (_("Electricity network charges"), annual["grid_electricity_annual"]),
        (_("Gas network charges"), annual["grid_gas_annual"]),
        (_("Energy tax reduction"), -annual["tax_reduction_annual"]),
    ]
