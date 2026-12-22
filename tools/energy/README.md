# Energy record

Copies SPAN's metered history into the `energy` TimescaleDB database. It only reads from
SPAN, and touches nothing in Home Assistant.

```bash
uv venv && uv pip install requests 'httpx[http2]' asyncpg pytest
.venv/bin/python tools/energy/span_cloud.py          # sign in, once
.venv/bin/python tools/energy/import_span.py         # everything SPAN has
.venv/bin/python tools/energy/import_span.py --days 3
.venv/bin/python -m pytest -c /dev/null tools/energy
```

The sign-in keeps SPAN's token, not the password, in `~/.config/span-energy`. The
database password comes from `~/.pgpass`.

Running it again adds only what is new or was revised.

## Reading the data

- SPAN keeps minutes for about 36 days, and hours for longer. Run it at least monthly.
- A total uses one `seconds`: 60 or 3600, never both.
- Minutes agree with the panels' own counters. Hours read low, by up to
  4 % on some days, so they serve only where there are no minutes.
- A minute with no row lost nothing: the meter counted nothing, or the next minute has it.
