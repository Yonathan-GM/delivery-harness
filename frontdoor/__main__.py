"""Start the front door: python -m frontdoor  (serves on $PORT).

Wires the factory in as the on_order handler and, at startup, restarts the
live version of every product recorded in the store. With SIMHOURS_RELAY_KEY set
it also runs the relay loop (frontdoor/relay.py) next to the HTTP server.
"""
import asyncio
import contextlib
import logging
import os

import uvicorn


def parse_dotenv_value(raw: str) -> str:
    """A .env value: quoted ("..." or '...') is taken as written up to the closing
    quote; unquoted is cut at an inline comment (whitespace then #) and stripped."""
    v = raw.strip()
    if v[:1] in ("'", '"'):
        end = v.find(v[0], 1)
        return v[1:end] if end > 0 else v[1:]
    if v.startswith("#"):
        return ""  # KEY=   # only a comment
    for i, ch in enumerate(v):
        if ch == "#" and v[i - 1] in " \t":
            return v[:i].rstrip()
    return v


def _load_dotenv(path: str = ".env") -> None:
    if not os.path.exists(path):
        return
    for line in open(path):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), parse_dotenv_value(v))


def main() -> None:
    _load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    from factory.orders import Factory  # import after .env is loaded

    from .app import create_app
    from .config import settings
    from .router import Router
    from .store import Store

    store, router = Store(settings.db_path), Router()
    from factory.builder import make_builder
    from factory.records import Records
    records = Records()
    builder = make_builder(records, settings.workdir)
    factory = Factory(store, router, records=records, builder=builder)
    logging.getLogger("frontdoor").info("builder: %s", builder.describe() if builder else
                                        "off (unseen clients get the fallback desk)")
    from factory.orders import force_generic
    if force_generic():
        logging.getLogger("frontdoor").info(
            "HARNESS_FORCE_GENERIC=1: every client, Halden included, takes the unseen-client path")
    app = create_app(on_order=factory.handle, on_accept=factory.accept, store=store,
                     router=router)

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        # Restart recovery: start each product's live version again and route to it.
        await factory.recover()
        relay_task = None
        if settings.relay_key:  # no public address: also take Sim Hours' calls over the relay
            from .relay import Relay, RelayClient
            relay = Relay(RelayClient(settings.relay_url, settings.relay_key), app)
            relay_task = asyncio.create_task(relay.run())
            logging.getLogger("frontdoor").info("relay transport on (%s)", settings.relay_url)
        try:
            yield
        finally:
            if relay_task:
                relay_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await relay_task
            await asyncio.to_thread(factory.deployer.stop_all)

    app.router.lifespan_context = lifespan
    uvicorn.run(app, host="0.0.0.0", port=settings.port)


if __name__ == "__main__":
    main()
