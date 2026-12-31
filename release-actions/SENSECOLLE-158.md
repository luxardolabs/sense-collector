# Reconnect when the power updates stop

- Anyone who runs an earlier release upgrades: power readings can stop for many minutes while the log says `Connection healthy`, whenever a device's on and off events keep arriving.
- Anyone who searches the log for `No data received` searches for `No power update` instead. It is rare: a connection is replaced before Sense stops its power updates.
