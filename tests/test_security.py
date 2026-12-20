"""API key checks: constant-time comparison, fail closed, never a 500 on an odd key."""

import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials

from config.loader import Version
from security import _check_bearer, _check_dedicated_bearer


def bearer(key: str) -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=key)


def test_the_expected_key_is_accepted():
    assert _check_dedicated_bearer(bearer("k3y"), "k3y", "/admin/*") == "k3y"
    assert _check_bearer(Version("foil"), bearer("test-key")) == "test-key"


@pytest.mark.parametrize(
    "auth",
    [None, bearer(""), bearer("k3"), bearer("k3y "), bearer("k3yy"), bearer("kéy")],
)
def test_any_other_key_is_a_403(auth):
    with pytest.raises(HTTPException) as refused:
        _check_dedicated_bearer(auth, "k3y", "/admin/*")
    assert refused.value.status_code == 403


def test_a_non_ascii_key_is_a_403_not_a_500():
    # Headers are decoded as latin-1: compare_digest would raise TypeError on such a str
    with pytest.raises(HTTPException) as refused:
        _check_bearer(Version("foil"), bearer("t\xe9st-key"))
    assert refused.value.status_code == 403


def test_an_empty_expected_key_refuses_everything():
    for auth in (None, bearer(""), bearer("anything")):
        with pytest.raises(HTTPException) as refused:
            _check_dedicated_bearer(auth, "", "/admin/*")
        assert refused.value.status_code == 403
