"""Start the front door: python -m frontdoor  (serves on $PORT).

Wires the factory in as the on_order handler and, at startup, restarts the
live version of every product recorded in the store.
"""
import asyncio
import contextlib
import logging
import os

import uvicorn


def _load_dotenv(path: str = ".env") -> None:
    if not os.path.exists(path):
        return
    for line in open(path):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def main() -> None:
    _load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    from factory.orders import Factory  # import after .env is loaded

    from .app import create_app
    from .config import settings
    from .router import Router
    from .store import Store

    store, router = Store(settings.db_path), Router()
    factory = Factory(store, router)
    app = create_app(on_order=factory.handle, on_accept=factory.accept, store=store,
                     router=router)

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        # Restart recovery: start each product's live version again and route to it.
        await factory.recover()
        try:
            yield
        finally:
            await asyncio.to_thread(factory.deployer.stop_all)

    app.router.lifespan_context = lifespan
    uvicorn.run(app, host="0.0.0.0", port=settings.port)


if __name__ == "__main__":
    main()
