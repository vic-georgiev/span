-- The energy record. Safe to run again.

CREATE TABLE IF NOT EXISTS series (
    id       integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source   text NOT NULL,       -- who measured it: 'span_cloud', 'opower'
    device   text NOT NULL,       -- 'MAIN 40', 'MAIN 16', 'SMUD', 'PG&E'
    quantity text NOT NULL,       -- 'circuit-21', 'grid', 'solar_to_home', 'gas'
    name     text,                -- the circuit's name in the SPAN app
    spaces   smallint[],          -- its breaker spaces
    UNIQUE (source, device, quantity)
);

-- Energy over an interval. Minutes and hours describe the same time twice, so a
-- total must always choose one `seconds`.
CREATE TABLE IF NOT EXISTS energy (
    start     timestamptz NOT NULL,
    seconds   integer     NOT NULL,
    series_id integer     NOT NULL REFERENCES series,
    wh_in     real        NOT NULL,   -- used, or taken from the grid, or into the battery
    wh_out    real,                   -- the reverse direction; null for a one-way flow
    PRIMARY KEY (series_id, seconds, start)
) WITH (
    tsdb.hypertable,
    tsdb.partition_column = 'start',
    tsdb.chunk_interval = '1 month',
    tsdb.segmentby = 'series_id, seconds',
    tsdb.orderby = 'start'
);
