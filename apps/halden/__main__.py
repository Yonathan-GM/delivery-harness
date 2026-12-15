"""Run one version of the refund desk: python -m apps.halden

Env: PORT (default 9001), HALDEN_VERSION, HALDEN_POLICY_VERSION (v1|v2),
HALDEN_STATE_DB (shared by all versions), HALDEN_WORLD_MCP_URL, HALDEN_WORLD_TOKEN,
HALDEN_NO_DOTENV=1 to skip reading .env (set by factory/deployer.py).
"""
import logging
import os

import uvicorn

from frontdoor.__main__ import _load_dotenv


def main() -> None:
    if os.environ.get("HALDEN_NO_DOTENV") != "1":  # the deployer passes the env explicitly
        _load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    from .service import create_app
    uvicorn.run(create_app(), host="127.0.0.1", port=int(os.environ.get("PORT", "9001")))


if __name__ == "__main__":
    main()
