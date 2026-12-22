#!/bin/sh
# Bring the energy database up to date; with a number, again every so many hours.
# Seven days back covers SPAN history that arrives late, and a computer that was off.
cd "$(dirname "$0")/../.." || exit 1
while :; do
    date
    .venv/bin/python tools/energy/import_span.py --days 7
    .venv/bin/python tools/energy/import_opower.py
    [ -n "$1" ] || break
    sleep "$(($1 * 3600))"
done
