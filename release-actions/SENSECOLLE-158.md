# Reconnect when the power updates stop

- Anyone who runs an earlier release upgrades: power readings can stop for many minutes while the log says `Connection healthy`, whenever a device's on and off events keep arriving.
- Anyone who searches the log for `No data received` searches for `No power update` instead. About one every 15 minutes is normal: Sense stops the power updates 15 minutes after each connection opens.
