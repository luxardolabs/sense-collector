# Bundled InfluxDB 2.10.3 and Grafana 13.4.1

- Anyone who copied the InfluxDB and Grafana services from `compose.yml` still runs `influxdb:2.7` and `grafana/grafana:11.3.0`, which hold critical vulnerabilities with a fix available. Move them to `influxdb:2.10.3` and `grafana/grafana:13.4.1`. Stop the stack and copy its volumes first: InfluxDB migrates its data forward only (docs/GRAFANA.md, "Upgrading a bundled stack"). Pin an exact version, never `influxdb:latest`, which is 3.x.
- Anyone who writes to their own InfluxDB 2.10: earlier collector releases log `invalid field name: input field "time"` for each timeline event. This release does not send that field. InfluxDB never stored it, so no data changes.
- Before the dev stacks are deployed: copy the InfluxDB and Grafana volumes of dev-tyle and dev-bb on the dev host.
