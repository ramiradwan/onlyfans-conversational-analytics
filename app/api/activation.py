"""Local installation trust gate; commercial licensing is checked separately."""

from __future__ import annotations

from fastapi import HTTPException, WebSocket
from fastapi.responses import JSONResponse

from app.security.activation_gate import runtime_is_activated


def require_activated_runtime() -> None:
    """Require the configured installation, independently of its Full license."""

    if not runtime_is_activated():
        raise HTTPException(
            status_code=503, detail="The local runtime is not activated"
        )


async def admit_companion_socket(websocket: WebSocket) -> bool:
    from app.bootstrap import StoreUnavailable, bridge_store

    try:
        bridge_store.require()
    except StoreUnavailable as error:
        await websocket.send_denial_response(JSONResponse(
            {"detail": error.detail}, status_code=503, headers={"Cache-Control": "no-store"}
        ))
        return False
    return True
