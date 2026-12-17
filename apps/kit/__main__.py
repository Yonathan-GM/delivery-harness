"""Run one version of a kit product: python -m apps.kit

Env: PORT, KIT_PRODUCT_DIR (mold.yaml + product/), KIT_VERSION, KIT_POLICY_VERSION
(the name its mold's values are saved under, default v1), KIT_STATE_DB (shared by
all versions), KIT_WORLD_MCP_URL, KIT_WORLD_TOKEN, KIT_DESK=product|fallback,
KIT_NO_DOTENV=1 to skip .env (set by the deployer).
"""
import logging
import os

import uvicorn


def main() -> None:
    if os.environ.get("KIT_NO_DOTENV") != "1":
        from frontdoor.__main__ import _load_dotenv
        _load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    from .run import create_app
    uvicorn.run(create_app(), host="127.0.0.1", port=int(os.environ.get("PORT", "9001")))


if __name__ == "__main__":
    main()
