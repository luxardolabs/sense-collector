# A new connection every 10 minutes, with no gap

- The log says `Moved to a new connection after 10.0m` every 10 minutes. That is normal, and two connections are open for about a second. An env file that still sets `SENSE_COLLECTOR_WS_RECONNECT_INTERVAL` has an effect again: 840, the value earlier templates carried, works.
