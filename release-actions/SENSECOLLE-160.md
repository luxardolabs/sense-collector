# Readings survive an InfluxDB outage

- While InfluxDB is down the readings of the last 10 minutes are held in memory, within 32 MB, and stored when it is back. `SENSE_COLLECTOR_INFLUXDB_RETRY_MAX_SECONDS` and `SENSE_COLLECTOR_INFLUXDB_RETRY_MAX_MB` change that; 0 seconds holds none.
- Anyone who searches the log for each failed write during an outage finds one line for each new reason, one `Holding new readings in memory` line, one line a minute, and `InfluxDB takes writes again` at the end.
