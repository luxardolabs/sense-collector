# Dependencies at their latest versions

- Only for a Sense account with two-factor sign-in: the collector refuses to start when `SENSE_COLLECTOR_MFA_SECRET` is shorter than 16 characters, because no code can be made from it. Copy the whole secret again from the Sense app's setup.
