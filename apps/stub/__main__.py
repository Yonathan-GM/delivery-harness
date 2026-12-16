"""Run one version of the stub product: python -m apps.stub (env PORT, APP_VERSION)."""
import logging
import os

import uvicorn


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    from .service import create_app
    uvicorn.run(create_app(), host="127.0.0.1", port=int(os.environ.get("PORT", "9001")))


if __name__ == "__main__":
    main()
