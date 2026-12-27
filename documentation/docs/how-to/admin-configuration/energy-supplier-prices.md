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
