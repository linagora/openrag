"""Centralised FastAPI exception handlers (Phase 10B).

Moves the inline ``OpenRAGError`` / ``Exception`` handlers out of the
legacy ``openrag/main.py`` into the new ``api/`` namespace. The response
shape is preserved verbatim — existing API consumers, the Robot
Framework suite (``tests/api/``), and several unit tests assert on the
exact ``{"detail": "[CODE]: message", "extra": {...}}`` body — so this
is a pure relocation, not a behaviour change.

Two pieces of forward-looking infrastructure are added:

* :func:`_status_for` walks the exception MRO over :data:`_STATUS_MAP`
  as a safety net for the case where a future ``OpenRAGError`` subclass
  forgets to set its own ``status_code``. Every current subclass in
  ``core/utils/exceptions.py`` already carries one, so the map is
  defensive only.
* :func:`_get_request_id` pulls ``request.state.request_id`` when set
  (Phase 10C's ``RequestIdMiddleware`` populates it) and injects the
  value into ``extra``. The field is omitted until the middleware
  lands, so the response stays byte-identical to legacy behaviour.

:func:`register_error_handlers` is the single attachment point called
from ``api/main.py``.
"""

from __future__ import annotations

from api.middleware.security_headers import apply_security_headers
from core.utils.exceptions import (
    AuthenticationError,
    AuthError,
    ConflictError,
    EmbeddingError,
    EmbeddingResponseError,
    InferenceError,
    InferenceTimeoutError,
    LLMParsingError,
    NotFoundError,
    OpenRAGError,
    QuotaExceededError,
    ServiceUnavailableError,
    StorageError,
    ValidationError,
    VDBCreateOrLoadCollectionError,
    VDBDeleteError,
    VDBInsertError,
    VDBSearchError,
)
from core.utils.logging import get_logger
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

logger = get_logger()


# MRO walk fallback. Order matters — Python checks ``type(exc).__mro__``
# in inheritance order, so the most specific class must come first for
# the look-up to return the tightest match (``AuthenticationError``
# before ``AuthError``, ``InferenceTimeoutError`` / ``LLMParsingError``
# before ``InferenceError``, etc.). Dict iteration order preserves this.
_STATUS_MAP: dict[type[BaseException], int] = {
    AuthenticationError: 401,
    AuthError: 403,
    ValidationError: 422,
    NotFoundError: 404,
    ConflictError: 409,
    QuotaExceededError: 429,
    InferenceTimeoutError: 504,
    LLMParsingError: 502,
    InferenceError: 503,
    ServiceUnavailableError: 503,
    StorageError: 500,
    OpenRAGError: 500,
}


#: A provider's 401 or 403 is a key the provider refused, never the caller's
#: OpenRag token. The inference clients keep it on the exception (the breaker,
#: the retry and the metrics read it), but passed through it told a caller
#: whose token is valid that it was not, and the admin UI drops its stored
#: token on any 401. The caller gets a 502: an upstream failed. Unless the
#: key was the caller's own (``InferenceError.caller_shaped``, an honoured
#: ``llm_override`` endpoint): then it is their request, a 400.
_PROVIDER_CREDENTIAL_STATUSES = frozenset({401, 403})
_PROVIDER_ERRORS = (InferenceError, EmbeddingError)


def _status_for(exc: BaseException) -> int:
    """Return the HTTP status code for ``exc``.

    Prefers ``exc.status_code`` (every ``OpenRAGError`` subclass sets
    one in ``__init__``); falls back to an MRO walk over
    :data:`_STATUS_MAP` for subclasses that omit it. Non-``OpenRAGError``
    inputs (anything caught by the generic handler) default to 500.
    """
    explicit = getattr(exc, "status_code", None)
    if isinstance(explicit, int):
        if explicit in _PROVIDER_CREDENTIAL_STATUSES and isinstance(exc, _PROVIDER_ERRORS):
            return 400 if getattr(exc, "caller_shaped", False) else 502
        return explicit
    for cls in type(exc).__mro__:
        if cls in _STATUS_MAP:
            return _STATUS_MAP[cls]
    return 500


# Sent with a 4xx, but the backend failed: still an ERROR.
_SERVER_FAULTS_WITH_CLIENT_STATUS = (
    VDBSearchError,
    VDBInsertError,
    VDBDeleteError,
    VDBCreateOrLoadCollectionError,
    EmbeddingResponseError,
)


def log_level_for(exc: OpenRAGError) -> str:
    """ERROR when the server failed, WARNING when a provider refused
    OpenRag's call, INFO for the caller's own error.

    A 4xx is normally the client's error and part of normal operation (a
    file lookup before upload, a duplicate upload), so ERROR stays an
    alertable "the server failed". The status is the one ``exc`` maps to, so
    this also holds in a stream, whose response is already a 200 by then.
    """
    # The caller's own endpoint (an honoured ``llm_override``) failing, a 5xx or
    # a timeout included, is the caller's: ERROR is not theirs to raise at will.
    if getattr(exc, "caller_shaped", False):
        return "INFO"
    if _status_for(exc) >= 500 or isinstance(exc, _SERVER_FAULTS_WITH_CLIENT_STATUS):
        return "ERROR"
    # The provider's own 4xx, passed through: it refused OpenRag's call, though
    # a 400 can still come from a bad parameter the caller sent.
    if isinstance(exc, _PROVIDER_ERRORS) and exc.code != "LLM_OVERRIDE_REJECTED":
        return "WARNING"
    return "INFO"


def _get_request_id(request: Request) -> str | None:
    """Return the request id set by ``RequestIdMiddleware`` if any.

    Phase 10C's middleware populates ``request.state.request_id``; until
    then this returns ``None`` and the field is omitted from the body so
    the response stays identical to the pre-refactor shape.
    """
    return getattr(request.state, "request_id", None)


async def openrag_exception_handler(request: Request, exc: OpenRAGError) -> JSONResponse:
    """Map an :class:`OpenRAGError` to its declared HTTP status.

    Body matches the legacy ``{"detail": "[CODE]: message", "extra":
    {...}}`` contract. ``extra`` is augmented with ``request_id`` when
    available — additive, so consumers that ignore the field still parse
    the response correctly.
    """
    status_code = _status_for(exc)
    logger.log(
        log_level_for(exc),
        "OpenRAGError",
        error_code=getattr(exc, "code", type(exc).__name__),
        status_code=status_code,
        message=str(exc),
        method=request.method,
        path=request.scope["path"],
    )
    body = exc.to_dict()
    request_id = _get_request_id(request)
    if request_id is not None:
        # Copy so we never mutate the exception's own ``extra`` dict —
        # the same instance may be re-raised / logged elsewhere.
        body["extra"] = {**body.get("extra", {}), "request_id": request_id}
    retry_after = exc.extra.get("retry_after")
    headers = (
        {"Retry-After": str(retry_after)}
        if status_code == 429 and type(retry_after) is int and retry_after > 0
        else None
    )
    return JSONResponse(status_code=status_code, content=body, headers=headers)


async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Catch-all 500 handler.

    The body keeps the legacy ``[UNEXPECTED_ERROR]`` prefix so the
    Robot Framework suite and the existing unit assertions still match
    after the move.
    """
    # This handler runs in Starlette's outermost layer, after the
    # ``RequestIdMiddleware`` ``contextualize`` scope has unwound with the
    # exception, so the id is bound explicitly here — the one line an operator
    # will search for by request_id must not be the one missing it.
    request_id = _get_request_id(request)
    log = logger.bind(request_id=request_id) if request_id is not None else logger
    log.exception(
        "Unhandled exception",
        error_type=type(exc).__name__,
        message=str(exc),
        method=request.method,
        path=request.scope["path"],
    )
    extra: dict[str, object] = {}
    if request_id is not None:
        extra["request_id"] = request_id
    response = JSONResponse(
        status_code=500,
        content={"detail": "[UNEXPECTED_ERROR]: An unexpected error occurred", "extra": extra},
    )
    # Starlette generates unhandled-500s in its outer ServerErrorMiddleware,
    # which sits outside the user middleware stack, so SecurityHeadersMiddleware
    # never sees this response — set the baseline headers here too.
    return apply_security_headers(response, request)


def register_error_handlers(app: FastAPI) -> None:
    """Attach :func:`openrag_exception_handler` and
    :func:`unhandled_exception_handler` to ``app``.

    Replaces the two inline ``@app.exception_handler`` decorators in the
    legacy ``openrag/main.py`` with a single call from ``api/main.py``.
    """
    app.add_exception_handler(OpenRAGError, openrag_exception_handler)
    app.add_exception_handler(Exception, unhandled_exception_handler)
