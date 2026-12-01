from types import SimpleNamespace
from app.api.auth import create_session_token
from app.api.request_limits import rate_limit_identity


def request(token=None):
    return SimpleNamespace(headers={"Authorization": f"Bearer {token}"} if token else {},
                           cookies={}, client=SimpleNamespace(host="shared-proxy"))


def test_signed_sessions_do_not_share_a_quota_behind_the_proxy():
    first = create_session_token("reviewer-one")
    second = create_session_token("reviewer-two")
    assert rate_limit_identity(request(first)) == rate_limit_identity(request(first))
    assert rate_limit_identity(request(first)) != rate_limit_identity(request(second))
    assert first not in rate_limit_identity(request(first))


def test_forged_or_missing_tokens_cannot_choose_another_quota():
    assert rate_limit_identity(request()) == "ip:shared-proxy"
    assert rate_limit_identity(request("forged.token")) == rate_limit_identity(request("another.forged"))
