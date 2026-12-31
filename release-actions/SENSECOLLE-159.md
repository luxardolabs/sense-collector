# No more gap every 15 minutes

- The log says `Renewed the power updates for another 15 minutes` every 10 minutes. That is normal: a second connection to Sense is open for about a second.
- `SENSE_COLLECTOR_WS_RECONNECT_INTERVAL`, which earlier templates carried, has no effect. The setting is `SENSE_COLLECTOR_WS_RENEW_INTERVAL`, 600 by default.
