"""Stock HTTP client: explicit proxy from env, trust_env stays off.

On a laptop (no proxy vars) behavior is unchanged: direct connection.
Behind an egress proxy (the VM) direct stock calls die with
WRONG_VERSION_NUMBER, so the proxy + CA bundle come from the
environment explicitly — never via trust_env, whose NO_PROXY parsing
crashes on bracketed IPv6 entries (L2).
"""

from __future__ import annotations

import pytest

from utils import video_pipeline as vp

PROXY_VARS = [
    "STOCK_HTTPS_PROXY", "HTTPS_PROXY", "https_proxy",
    "ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy",
]


@pytest.fixture(autouse=True)
def _clean_proxy_env(monkeypatch):
    for name in PROXY_VARS + ["SSL_CERT_FILE"]:
        monkeypatch.delenv(name, raising=False)


def test_no_proxy_vars_means_direct(monkeypatch):
    assert vp._stock_proxy_url() is None


def test_standard_proxy_var_is_used(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.local:3128")
    assert vp._stock_proxy_url() == "http://proxy.local:3128"


def test_stock_override_wins(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.local:3128")
    monkeypatch.setenv("STOCK_HTTPS_PROXY", "http://stock.local:8080")
    assert vp._stock_proxy_url() == "http://stock.local:8080"


def test_client_kwargs(monkeypatch, tmp_path):
    captured = {}

    class FakeClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(vp.httpx, "AsyncClient", FakeClient)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.local:3128")
    ca = tmp_path / "ca.pem"
    ca.write_text("dummy")
    monkeypatch.setenv("SSL_CERT_FILE", str(ca))

    vp._stock_http_client(timeout=12.0, follow_redirects=True)
    assert captured["trust_env"] is False
    assert captured["proxy"] == "http://proxy.local:3128"
    assert captured["verify"] == str(ca)
    assert captured["timeout"] == 12.0
    assert captured["follow_redirects"] is True


def test_client_defaults_without_env(monkeypatch):
    captured = {}

    class FakeClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(vp.httpx, "AsyncClient", FakeClient)
    vp._stock_http_client()
    assert captured["proxy"] is None
    assert captured["verify"] is True
    assert captured["trust_env"] is False


def test_missing_ca_bundle_falls_back_to_default_verify(monkeypatch):
    captured = {}

    class FakeClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(vp.httpx, "AsyncClient", FakeClient)
    monkeypatch.setenv("SSL_CERT_FILE", "/nonexistent/ca.pem")
    vp._stock_http_client()
    assert captured["verify"] is True
