from aiohttp.web import json_response, middleware, StreamResponse
from aiohttp.web_exceptions import HTTPException
from aiohttp.web_request import Request
from typing import Awaitable, Callable
from chauff_cmn.logging import logger as log

from src.account_deletion import AccountDeletedError


@middleware
async def error_handler(request: Request, handler: Callable[[Request], Awaitable[StreamResponse]]) -> StreamResponse:
    try:
        return await handler(request)

    except AccountDeletedError:
        # 400 = refus définitif pour les appelants (le client wallet ne rejoue pas).
        return json_response({"error": "account deleted"}, status=400)

    except HTTPException:
        # Le log JSON structuré (méthode, chemin, statut, durée) est désormais
        # émis par chauff_cmn.logging.aiohttp.request_logging_middleware.
        log.exception("Request error")
        raise