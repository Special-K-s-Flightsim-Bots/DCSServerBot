"""Release tags normalise case-insensitively in the five extensions that read GitHub ``tag_name``.

``version_from_tag`` trims surrounding whitespace and ONE leading ``v``/``V``, nothing else: repo tags
such as ``V6.0.0`` must compare equal to an installed ``6.0.0``.
"""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest

from extensions.lardoon.extension import Lardoon
from extensions.realweather.extension import RealWeather
from extensions.sneaker.extension import Sneaker
from extensions.srs.extension import SRS

EXTENSIONS = [
    pytest.param(RealWeather, "RealWeather", id="realweather"),
    pytest.param(Lardoon, "Lardoon", id="lardoon"),
    pytest.param(SRS, "SRS", id="srs"),
    pytest.param(Sneaker, "Sneaker", id="sneaker"),
]


class _Response:
    def __init__(self, data):
        self._data = data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def json(self):
        return self._data

    def raise_for_status(self):
        return None


class _Session:
    """A stand-in for ``aiohttp.ClientSession`` answering one payload without network."""

    payload: object = None

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def get(self, url, **kwargs):
        return _Response(type(self).payload)


def _ext(cls, name: str):
    ext = object.__new__(cls)
    ext._name = name
    ext.config = {}
    ext.node = SimpleNamespace(proxy=None, proxy_auth=None)
    ext.log = logging.getLogger(f"tests.{name}")
    return ext


# ------------------------------------------------------------------------------- version_from_tag pins

@pytest.mark.parametrize("tag,expected", [
    ("V6.0.0", "6.0.0"),
    ("v6.0.0", "6.0.0"),
    ("6.0.0", "6.0.0"),
    ("V5.2.4", "5.2.4"),
    ("  V6.0.0 \n", "6.0.0"),
    ("\tv5.2.4 ", "5.2.4"),
    ("vv6.0.0", "v6.0.0"),
    ("Vv6.0.0", "v6.0.0"),
    ("1.2.3-v2", "1.2.3-v2"),
    ("", ""),
])
def test_version_from_tag_normalises_one_leading_v_case_insensitively(tag, expected):
    from core.extension import version_from_tag

    assert version_from_tag(tag) == expected


def test_version_from_tag_keeps_none():
    from core.extension import version_from_tag

    assert version_from_tag(None) is None


# ------------------------------------------------------------ extension get_latest_version over HTTP

@pytest.mark.parametrize("cls,name", EXTENSIONS)
def test_get_latest_version_strips_uppercase_v_tag(monkeypatch, cls, name):
    module = cls.__module__
    mod = __import__(module, fromlist=[cls.__name__])
    _Session.payload = {"tag_name": "V6.0.0"}
    monkeypatch.setattr(mod.aiohttp, "ClientSession", _Session)

    assert asyncio.run(_ext(cls, name).get_latest_version()) == "6.0.0"


@pytest.mark.parametrize("cls,name", EXTENSIONS)
def test_get_latest_version_strips_lowercase_v_tag(monkeypatch, cls, name):
    mod = __import__(cls.__module__, fromlist=[cls.__name__])
    _Session.payload = {"tag_name": "v6.0.0"}
    monkeypatch.setattr(mod.aiohttp, "ClientSession", _Session)

    assert asyncio.run(_ext(cls, name).get_latest_version()) == "6.0.0"


def test_skyeye_get_latest_version_strips_uppercase_v_tag(monkeypatch):
    import extensions.skyeye.extension as skyeye_module

    _Session.payload = {"tag_name": "V6.0.0"}
    monkeypatch.setattr(skyeye_module.aiohttp, "ClientSession", _Session)

    assert asyncio.run(_ext(skyeye_module.SkyEye, "SkyEye").get_latest_version()) == "6.0.0"


def test_skyeye_get_latest_version_answers_none_for_empty_tag(monkeypatch):
    import extensions.skyeye.extension as skyeye_module

    _Session.payload = {"tag_name": ""}
    monkeypatch.setattr(skyeye_module.aiohttp, "ClientSession", _Session)

    assert asyncio.run(_ext(skyeye_module.SkyEye, "SkyEye").get_latest_version()) is None
