"""Build the app for one kit product version from the environment (see __main__)."""
from __future__ import annotations

import logging
import os

from starlette.applications import Starlette

from .product import ProductDesk, load_product
from .service import create_service
from .state import State
from .world import McpWorld, RetryingWorld

log = logging.getLogger("kit.run")


def create_app(world=None, state: State | None = None, product_dir: str | None = None,
               version: str | None = None, policy_version: str | None = None,
               desk_kind: str | None = None) -> Starlette:
    version = version or os.environ.get("KIT_VERSION", "1.0.0")
    policy_version = policy_version or os.environ.get("KIT_POLICY_VERSION", "v1")
    product_dir = product_dir or os.environ["KIT_PRODUCT_DIR"]
    desk_kind = desk_kind or os.environ.get("KIT_DESK", "product")
    state = state or State(os.environ.get("KIT_STATE_DB") or None)
    if world is None:
        world = RetryingWorld(McpWorld(os.environ.get("KIT_WORLD_MCP_URL", "") or "about:blank",
                                       os.environ.get("KIT_WORLD_TOKEN", ""),
                                       client_name="kit-desk"))
    if desk_kind == "fallback":
        from .fallback import FallbackDesk, load_fallback
        mold = load_fallback(product_dir)
        desk = FallbackDesk(world, state, mold, version=version, policy_version=policy_version)
    else:
        mold, policy, actions = load_product(product_dir)
        desk = ProductDesk(world, state, mold, policy, actions, version=version,
                           policy_version=policy_version)
    reader = desk.reader.describe()
    log.info("%s %s (%s desk, policy %s) starting; reader: %s", mold.get("product"), version,
             desk_kind, policy_version, reader)
    return create_service(desk, version, {"product": mold.get("product"), "desk": desk_kind,
                                          "policy": policy_version, "reader": reader})
