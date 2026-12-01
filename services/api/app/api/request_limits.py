"""Keep authenticated reviewers independent behind a shared hosting proxy."""
import hashlib

from .auth import _extract_session_token, verify_session_token


def rate_limit_identity(request):
    token = _extract_session_token(request)
    if token and verify_session_token(token):
        return "session:" + hashlib.sha256(token.encode("utf-8")).hexdigest()
    return "ip:" + (request.client.host if request.client else "unknown")
