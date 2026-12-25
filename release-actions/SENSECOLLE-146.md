# Prod make targets: the remote deploy is the emitted block

- On a prod host's own checkout, `make prod-tyle-ps` and `make prod-tyle-logs` show the local prod-tyle stack. `make prod-ps` and `make prod-logs` read the remote node (`PROD_NODE`). `prod-init`, `prod-status`, `prod-logs-remote` and `prod-rollback` are gone.
- Only for a remote prod-tyle node: before `make prod-deploy`, set `PROD_NODE` in `Makefile.local`, add `PROD_TYLE_ENV_FILE=.env` to `.env.prod-tyle`, and deploy from a checkout of the release's tag. When that file's `REGISTRY` is not `ghcr.io`, also set `PROD_IMAGE` in `Makefile.local` to the image it names, without the tag.
- Only for a remote prod-tyle node set up by an earlier release: once the deploy is healthy, remove the leftover `/opt/sense-collector/.env.prod-tyle` on the node. It still holds the credentials, and no make target reads it.
