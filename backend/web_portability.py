"""Authenticated, read-only export of normal active owner memories."""
import asyncio

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse


def install(app, relay_app) -> None:
    if getattr(relay_app, "_P3_OWNER_PORTABILITY_ROUTE", False):
        return

    @app.get("/app/portability/memories")
    async def portable_memories(request: Request):
        headers = {"Cache-Control": "private, no-store", "Vary": "Authorization"}
        values = request.headers.getlist("authorization")
        if len(values) != 1 or not values[0].startswith("Bearer ") or not values[0].isascii():
            raise HTTPException(status_code=401, detail="unauthorized", headers=headers)
        relay_app.check_auth(request)
        query = request.query_params
        if (set(query) - {"after", "through"} or
                any(len(query.getlist(k)) != 1 or not (1 <= len(v) <= 16 and v.isascii()
                    and v.isdigit()) for k, v in query.items())):
            raise HTTPException(status_code=400, detail="invalid_cursor", headers=headers)
        after = int(query.get("after", "0"))
        through = int(query.get("through", "0"))
        if not 0 <= after <= through < 2**53 or bool(after) != bool(through):
            raise HTTPException(status_code=400, detail="invalid_cursor", headers=headers)
        try:
            page = await asyncio.to_thread(
                relay_app.MEMORY_SERVICE.portable_page, after=after, through=through
            )
        except Exception:
            raise HTTPException(status_code=503, detail="memory_unavailable", headers=headers) from None
        return JSONResponse({"contract_version": 1, **page}, headers=headers)

    relay_app._P3_OWNER_PORTABILITY_ROUTE = True
