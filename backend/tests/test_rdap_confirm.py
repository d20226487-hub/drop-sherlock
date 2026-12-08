"""RDAP "available" false positives (2026-12-08).

1. A 404 counts as "not found" only when it is the registry's RDAP answer
   (application/rdap+json — Verisign sends it with an EMPTY body — or an
   RDAP error object). A proxy's / firewall's 404 page is an error, so the
   next provider decides.
2. An RDAP "available" is confirmed with Domainr when Domainr is on:
   Domainr's "registered" (taken, reserved, premium…) wins and RDAP's trace
   row stops saying "available"; if Domainr can't answer, RDAP stands."""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile

import httpx
import pytest


@pytest.fixture
def fresh_db(monkeypatch):
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp.name}")
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            del sys.modules[name]
    from app import db as db_mod
    from app import models  # noqa: F401
    from app.main import _migrate_sqlite_columns
    db_mod.Base.metadata.create_all(bind=db_mod.engine)
    _migrate_sqlite_columns()
    session = db_mod.SessionLocal()
    try:
        yield session
    finally:
        session.close()
        db_mod.engine.dispose()
        try:
            os.unlink(tmp.name)
        except OSError:
            pass


def _resp(status, *, ctype=None, body=b""):
    headers = {"content-type": ctype} if ctype else {}
    return httpx.Response(status, headers=headers, content=body)


def test_which_404s_are_the_registrys_answer(fresh_db):
    from app.availability.rdap import _is_rdap_not_found as ok
    assert ok(_resp(404, ctype="application/rdap+json"))                 # Verisign: empty
    assert ok(_resp(404, ctype="application/rdap+json; charset=utf-8",
                    body=b'{"errorCode":404,"title":"Not Found"}'))
    assert ok(_resp(404, ctype="application/json",
                    body=b'{"rdapConformance":["rdap_level_0"]}'))
    assert ok(_resp(404, ctype="application/json", body=b'{"errorCode":404}'))
    # not the registry's "no such object"
    assert not ok(_resp(404, ctype="text/html", body=b"<html>Not Found</html>"))
    assert not ok(_resp(404))                                            # bare, no type
    assert not ok(_resp(404, ctype="application/json", body=b"{}"))
    assert not ok(_resp(404, ctype="application/rdap+json", body=b'{"errorCode":429}'))


def test_a_proxy_404_page_is_not_available(fresh_db):
    from app.availability import rdap
    from app.availability.common import STATUS_AVAILABLE, STATUS_ERROR

    def handler(req):
        if "data.iana.org" in req.url.host:
            return httpx.Response(200, json={"services": [[["com"], ["https://rdap.x/com"]]]})
        return httpx.Response(404, headers={"content-type": "text/html"}, content=b"<h1>404</h1>")

    async def run(h):
        async with httpx.AsyncClient(transport=httpx.MockTransport(h)) as c:
            return await rdap.check("example.com", client=c)

    r = asyncio.run(run(handler))
    assert r.status == STATUS_ERROR and "without an RDAP body" in r.error_message

    def verisign(req):
        if "data.iana.org" in req.url.host:
            return httpx.Response(200, json={"services": [[["com"], ["https://rdap.x/com"]]]})
        return httpx.Response(404, headers={"content-type": "application/rdap+json"})
    assert asyncio.run(run(verisign)).status == STATUS_AVAILABLE


def _cascade(monkeypatch, *, domainr_answer, domainr_on=True, confirm_on=True):
    """RDAP says available; Domainr answers `domainr_answer` (a status, or
    None = must not be called). Returns (result, rows, domainr calls)."""
    from app.app_settings import set_availability_setting
    from app.availability import cascade
    from app.availability.common import ProviderResult, STATUS_AVAILABLE, STATUS_UNKNOWN

    set_availability_setting("availability__dns__enabled", "false")
    set_availability_setting("availability__domainr__enabled", "true" if domainr_on else "false")
    set_availability_setting("availability__rdap_confirm__enabled",
                             "true" if confirm_on else "false")
    calls = []

    async def rdap_available(domain, client=None):
        return ProviderResult(provider="rdap", status=STATUS_AVAILABLE)

    async def domainr(domain, client=None):
        calls.append(domain)
        assert domainr_answer is not None, "Domainr must not be asked"
        return ProviderResult(provider="domainr", status=domainr_answer,
                              error_message="" if domainr_answer != "error" else "quota")

    async def never(*a, **k):
        return ProviderResult(provider="x", status=STATUS_UNKNOWN)

    monkeypatch.setattr("app.availability.rdap.check", rdap_available)
    monkeypatch.setattr("app.availability.domainr.check", domainr)
    monkeypatch.setattr("app.availability.whois.check", never)
    monkeypatch.setattr("app.availability.whoisfreaks.check", never)
    result = asyncio.run(cascade.check_availability_async("drop.com", use_cache=False))
    from app.db import SessionLocal
    from app.models import AvailabilityCheck
    s = SessionLocal()
    rows = [(r.provider, r.status) for r in s.query(AvailabilityCheck).order_by(AvailabilityCheck.id)]
    s.close()
    return result, rows, calls


def test_domainr_overrules_a_wrong_rdap_available(fresh_db, monkeypatch):
    result, rows, calls = _cascade(monkeypatch, domainr_answer="registered")
    assert (result.status, result.provider) == ("registered", "domainr")
    assert rows == [("rdap", "unknown"), ("domainr", "registered")]  # no "available" row
    assert calls == ["drop.com"]


def test_domainr_confirms_available(fresh_db, monkeypatch):
    result, rows, _ = _cascade(monkeypatch, domainr_answer="available")
    assert (result.status, result.provider) == ("available", "domainr")
    assert rows == [("rdap", "available"), ("domainr", "available")]


def test_rdap_stands_when_domainr_cannot_answer(fresh_db, monkeypatch):
    result, rows, _ = _cascade(monkeypatch, domainr_answer="error")
    assert (result.status, result.provider) == ("available", "rdap")
    assert rows == [("rdap", "available"), ("domainr", "error")]


def test_no_confirmation_when_domainr_or_the_setting_is_off(fresh_db, monkeypatch):
    result, rows, calls = _cascade(monkeypatch, domainr_answer=None, domainr_on=False)
    assert (result.status, result.provider, calls) == ("available", "rdap", [])
    result, rows, calls = _cascade(monkeypatch, domainr_answer=None, confirm_on=False)
    assert (result.status, result.provider, calls) == ("available", "rdap", [])
