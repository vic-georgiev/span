# SPAN timing capture

Finds out whether SPAN's cloud frames carry the panels' own measurement time, and how
late each panel's local readings arrive. Read-only toward the panels: it registers a
client, subscribes, and never publishes.

## Capture

Run it in your own terminal, from the repository's root:

```bash
uv run --no-sync --with h2 python tools/timing/capture.py
```

It asks, at hidden prompts, for a Home Assistant long-lived token, the SPAN account and
each panel's passphrase. They stay in the process's memory. The account must not need a
second sign-in factor.

It records a 10-minute smoke test, disconnects and waits. Type `go` for the 75-minute
capture (`--long` changes the length; 120 minutes of cloud streaming at most in all).
Press Enter at the moment you switch a load, and `q` then Enter to stop.

It stops by itself if either panel's `Panel Status` in Home Assistant is not `on`.

Each run leaves one `timing-probe-…` client registered on each panel.

Captures go to `captures/`, which git ignores. They hold readings, breaker spaces and
times, and no serials, names, ids or tokens.

## Analysis

```bash
uv run --no-sync --with matplotlib python tools/timing/analyze.py tools/timing/captures/FILE.jsonl
uv run --no-sync --with matplotlib python tools/timing/calibrate.py tools/timing/captures/FILE.jsonl
```

`calibrate.py` tests how well a short cloud burst gives each panel's delay, and how well
local load changes give the offset between the two panels' meters.

## Tests

```bash
uv run --no-sync --with matplotlib --with h2 python -m pytest tools/timing
```
