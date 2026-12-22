"""Exercise the published entry points together, independent of the operator environment."""

import os

os.environ.pop("WOTBOT_DISCOVERY_PROVIDER_MODULES", None)
os.environ["WOTBOT_DISCOVERY_PROVIDERS"] = (
    "toolhive,udata,dcat,edc-v3,tx-bootstrap,openapi,wot-tdd,sensorthings"
)
