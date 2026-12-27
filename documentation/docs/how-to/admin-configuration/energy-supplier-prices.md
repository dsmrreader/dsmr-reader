# Energy supplier prices

## Recalculate prices retroactively

> "I've adjusted my energy prices but there are no changes! How can I regenerate them with my new prices?"

- Log in as the `dsmrreader` user and run:

```shell title="shell"
sudo su - dsmrreader
podman-compose exec /app/dsmr manage.py dsmr_stats_recalculate_prices
```

## Network charges and energy tax reduction

Enter the supplier standing charge per day. Enter electricity and gas network
charges and the tax reduction as positive annual amounts including VAT.
Remove any amounts already included in the daily charge before adding them
separately. Recalculate prices after changing the supplier charge or dates.

Each day gets the difference between two successive rounded year-to-date
amounts, using 365 or 366 days. The reduction is subtracted. Changing an
annual amount in the admin updates that component on archived days in the
selected period. Use separate contract periods when rates change.

## Dynamic contracts

Use one non-overlapping contract per rate period. Enter the supplier name and
select an hourly or quarter-hourly electricity price. Leave fixed electricity
rates at zero. The purchase price is market price plus purchase fee and tax.
The feed-in price is market price minus the deduction. Each has its own VAT
percentage. Gas can stay fixed or use a daily market rate plus fee and tax,
with purchase VAT. A gas day starts at 06:00 local time.

For manual input use `manage.py dsmr_market_day YYYY-MM-DD INTERVAL PRICE ...`.
Supply one price in euros per kWh per interval (15 or 60 minutes), in
chronological order from local midnight, or one price per m³ for gas (1440).
Enter prices excluding VAT, fees and taxes. Include repeated hours on autumn
clock changes. Use `--replace` to correct a series and recalculate afterwards.

If prices or interval readings are missing, the dashboard and archive flag
partial costs. Consumption remains available. Recalculate after filling gaps.

## Automatic EnergyZero prices

EnergyZero is the default source for new dynamic contracts. It uses Dutch
market days. The backend requests dates, energy types and intervals only.
No meter readings, fees or supplier names are sent. Fixed contracts and
manual imports do not trigger price requests.

Every 30 minutes the backend checks yesterday, today and the next day to
archive. After 13:00 local time it also checks tomorrow's electricity.
A complete price series is stored once per source, date and interval.
Missing or malformed responses are retried. See the backend log for errors.

## Historical market prices

Configure the contract periods first. Preview an inclusive range with
ISO dates, then repeat without `--dry-run` to persist successful days.

```shell
python manage.py dsmr_dynamic_prices 2025-01-01 2025-01-31 --recalculate --dry-run
```

Omit `--recalculate` to populate the price cache only. Use `--offline`
to use only stored prices. The dry run may contact EnergyZero and rolls
back all database changes. On a missing hourly or daily series (HTTP 404)
the command tries EnergyZero's historical GraphQL endpoint. A rate limit
stops the run. Days with no dynamic contract are ignored.

Each day is committed separately. Incomplete days are reported and skipped,
with a nonzero exit status. Repeating the command is safe. Only costs and
the incomplete price flag are updated. When detailed readings are unavailable,
hourly consumption can be used if every hour is present and all five volume
totals agree with the archived day. No quarter-hour usage is inferred from
hourly totals. Missing data can therefore leave some days unpriced.
