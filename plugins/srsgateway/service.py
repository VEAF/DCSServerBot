"""The ``/radio/presets`` route, without Discord and without a bot object.

``make_router`` answers from a store and a callback that finds an instance from a server name, so that the route
can be tested with the FastAPI test client; ``commands.py`` plugs the real node into it.
"""
from __future__ import annotations

from typing import Any, Callable

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse

from .presets import PresetStore

#: (instance name, the DCS server's name) of a server name or an instance name; None when unknown
Resolver = Callable[[str], "tuple[str, str] | None"]


def make_router(store: PresetStore, resolve: Resolver, verifier: Any, prefix: str = "") -> APIRouter:
    """The router of the radio presets route; ``verifier`` is an ``ApiVerifier`` (the restapi key and levels)."""
    router = APIRouter(prefix=prefix)

    async def presets_route(server_name: str = Query(...)):
        found = resolve(server_name)
        if found is None:
            return JSONResponse({"reason": "unknown_server", "detail": f"Server '{server_name}' not found."},
                                status_code=404)
        instance, name = found
        return {"server_name": name, **store.view(instance)}

    # like restapi: an endpoint switched off (``endpoints.<path>.enabled: false``) is not mounted at all
    policy = getattr(verifier, "policy", None)
    if policy is None or policy.endpoint_enabled("radio/presets"):
        router.add_api_route("/radio/presets", presets_route, methods=["GET"], tags=["Radio"],
                             summary="The radio channels the running mission published.",
                             dependencies=[Depends(verifier.legacy_dependency(path="radio/presets"))])
    return router
