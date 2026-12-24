"""``LotAtc.get_latest_version()`` across both updater feeds and the version channel.

The old feed serves the 2.9.x line (``com.lotatc.server.server23``); the new feed serves the 3.0 line
(``com.lotatc.server.server30``). The server package is matched by pattern, never by literal name, so
``com.lotatc.server.serverovgme23`` is never taken for it. LotAtc 2 and LotAtc 3 are separate installs:
candidates are restricted to the major number of the installed base version first, so a 2.x node never
expects a 3.x release its updater cannot deliver. The 4th version component is the release channel:
``2xx`` beta, ``3xx`` release candidate, ``4xx`` stable (fewer than 4 components = release). ``beta``
selects pre-releases; otherwise only release candidates are eligible.
"""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

from extensions.lotatc import extension as lotatc_module
from extensions.lotatc.extension import LotAtc

OLD_URL = "https://tinyurl.com/4dctdtna"
NEW_URL = "https://tinyurl.com/ytaazeke"


def _feed(*packages: tuple[str, str]) -> str:
    """The updater XML shape: one ``PackageUpdate`` per ``(Name, Version)``."""
    blocks = []
    for name, version in packages:
        blocks.append(
            " <PackageUpdate>\n"
            f"  <Name>{name}</Name>\n"
            "  <DisplayName>LotAtc</DisplayName>\n"
            f"  <Version>{version}</Version>\n"
            "  <ReleaseDate>2026-12-01</ReleaseDate>\n"
            " </PackageUpdate>"
        )
    return (
        "<Updates>\n"
        " <ApplicationName>{AnyApplication}</ApplicationName>\n"
        " <ApplicationVersion>1.0.0</ApplicationVersion>\n"
        " <Checksum>true</Checksum>\n"
        + "\n".join(blocks)
        + "\n</Updates>\n"
    )


OLD_FEED = _feed(
    ("com.lotatc.basic", "2.3.3.400"),
    # a different package, deliberately HIGHER: a prefix match would return this instead
    ("com.lotatc.server.serverovgme23", "9.9.9.400"),
    ("com.lotatc.server.server23", "2.9.1.400"),
)


class _Response:
    def __init__(self, status: int = 200, body: str = ""):
        self.status = status
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def text(self, encoding: str = "utf-8") -> str:
        return self._body


class _FeedSession:
    """A stand-in for ``aiohttp.ClientSession`` answering the two feed URLs without network."""

    feeds: dict[str, object] = {}
    requested: list[str] = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def get(self, url, **kwargs):
        code = url.rsplit("/", 1)[-1]
        type(self).requested.append(code)
        answer = type(self).feeds.get(code, RuntimeError(f"unexpected url {url}"))
        if isinstance(answer, BaseException):
            raise answer
        if isinstance(answer, _Response):
            return answer
        return _Response(200, str(answer))


def _ext(monkeypatch, *, beta=None, old=OLD_FEED, new=OLD_FEED, installed="2.9.1.400"):
    feeds: dict[str, object] = {
        OLD_URL.rsplit("/", 1)[-1]: old,
        NEW_URL.rsplit("/", 1)[-1]: new,
    }
    _FeedSession.feeds = feeds
    _FeedSession.requested = []
    monkeypatch.setattr(lotatc_module.aiohttp, "ClientSession", _FeedSession)

    ext = object.__new__(LotAtc)
    ext._name = "LotAtc"
    ext.config = {} if beta is None else {"beta": beta}
    ext.node = SimpleNamespace(proxy=None, proxy_auth=None)
    ext.log = logging.getLogger("tests.lotatc")
    ext.get_inst_version = lambda: ("2.9", installed)
    return ext


# ---------------------------------------------------------------- channel selection over both feeds

def test_default_channel_keeps_the_stable_feed_while_the_new_feed_is_beta(monkeypatch):
    """CONTROL: beta absent on a 2.x node -> 2.9.1.400; the 3.x candidate is outside its major."""
    ext = _ext(monkeypatch, old=OLD_FEED, new=_feed(("com.lotatc.server.server30", "3.0.0.201")))

    assert asyncio.run(ext.get_latest_version()) == "2.9.1.400"


def test_beta_flag_selects_the_new_feed_prerelease(monkeypatch):
    """RED before the change: the new feed was never read, so beta could not reach 3.0.0.201."""
    ext = _ext(monkeypatch, beta=True, old=OLD_FEED,
               new=_feed(("com.lotatc.server.server30", "3.0.0.201")),
               installed="3.0.0.201")

    assert asyncio.run(ext.get_latest_version()) == "3.0.0.201"


def test_cross_major_candidates_never_enter_the_selection(monkeypatch):
    """A 2.x node must never expect a 3.x release its own updater cannot deliver (and vice versa)."""
    # amendment pin: installed 2.9.1.400 + new feed 3.0.0.400, beta false -> 2.9.1.400
    ext = _ext(monkeypatch, beta=False, old=OLD_FEED,
               new=_feed(("com.lotatc.server.server30", "3.0.0.400")),
               installed="2.9.1.400")
    assert asyncio.run(ext.get_latest_version()) == "2.9.1.400"

    # even beta cannot cross the major boundary
    ext = _ext(monkeypatch, beta=True, old=OLD_FEED,
               new=_feed(("com.lotatc.server.server30", "3.0.0.400")),
               installed="2.9.1.400")
    assert asyncio.run(ext.get_latest_version()) == "2.9.1.400"

    # amendment pin: installed 3.0.0.201 + new feed 3.0.0.400, beta false -> 3.0.0.400
    ext = _ext(monkeypatch, beta=False, old=OLD_FEED,
               new=_feed(("com.lotatc.server.server30", "3.0.0.400")),
               installed="3.0.0.201")
    assert asyncio.run(ext.get_latest_version()) == "3.0.0.400"


def test_release_candidate_counts_only_with_beta(monkeypatch):
    """3.0.0.301 is a release candidate (3xx) -> pre-release."""
    ext = _ext(monkeypatch, beta=False, old=OLD_FEED,
               new=_feed(("com.lotatc.server.server30", "3.0.0.301")),
               installed="3.0.0.201")
    # the only 3.x candidate is a pre-release: nothing qualifies, the installed version stays
    assert asyncio.run(ext.get_latest_version()) == "3.0.0.201"

    ext = _ext(monkeypatch, beta=True, old=OLD_FEED,
               new=_feed(("com.lotatc.server.server30", "3.0.0.301")),
               installed="3.0.0.201")
    assert asyncio.run(ext.get_latest_version()) == "3.0.0.301"


def test_patch_401_is_a_release(monkeypatch):
    """4xx is the stable channel: 401 is the 3.0.0-1 patch."""
    ext = _ext(monkeypatch, beta=False, old=OLD_FEED,
               new=_feed(("com.lotatc.server.server30", "3.0.0.401")),
               installed="3.0.0.201")

    assert asyncio.run(ext.get_latest_version()) == "3.0.0.401"


def test_beta2_outranks_beta1_under_beta(monkeypatch):
    """3.0.0.202 is beta2 and 3.0.0.201 is beta1: the higher channel number wins."""
    ext = _ext(monkeypatch, beta=True,
               old=_feed(("com.lotatc.server.server30", "3.0.0.201")),
               new=_feed(("com.lotatc.server.server30", "3.0.0.202")),
               installed="3.0.0.201")
    assert asyncio.run(ext.get_latest_version()) == "3.0.0.202"

    # both are pre-releases, so without beta neither qualifies and the installed version stays
    ext = _ext(monkeypatch, beta=False,
               old=_feed(("com.lotatc.server.server30", "3.0.0.201")),
               new=_feed(("com.lotatc.server.server30", "3.0.0.202")),
               installed="3.0.0.201")
    assert asyncio.run(ext.get_latest_version()) == "3.0.0.201"


def test_fewer_than_four_components_has_no_channel_and_is_a_release(monkeypatch):
    ext = _ext(monkeypatch, beta=False,
               old=_feed(("com.lotatc.server.server30", "3.0.0")),
               new=_feed(("com.lotatc.server.server30", "3.0.0.201")),
               installed="3.0.0.201")
    assert asyncio.run(ext.get_latest_version()) == "3.0.0"

    # with beta the higher beta candidate wins over the release without a channel
    ext = _ext(monkeypatch, beta=True,
               old=_feed(("com.lotatc.server.server30", "3.0.0")),
               new=_feed(("com.lotatc.server.server30", "3.0.0.201")),
               installed="3.0.0.201")
    assert asyncio.run(ext.get_latest_version()) == "3.0.0.201"


def test_the_package_pattern_ignores_the_ovgme_package(monkeypatch):
    """A feed carrying only ``serverovgme23`` has no matching server package."""
    ext = _ext(monkeypatch, beta=False, old=OLD_FEED,
               new=_feed(("com.lotatc.server.serverovgme23", "9.9.9.400")))
    assert asyncio.run(ext.get_latest_version()) == "2.9.1.400"

    ext = _ext(monkeypatch, beta=False,
               old=_feed(("com.lotatc.server.serverovgme23", "9.9.9.400")),
               new=_feed(("com.lotatc.server.server30", "3.0.0.400")),
               installed="3.0.0.201")
    assert asyncio.run(ext.get_latest_version()) == "3.0.0.400"


# ------------------------------------------------------------------------------- failing feeds

def test_an_errored_feed_is_skipped(monkeypatch):
    ext = _ext(monkeypatch, beta=False, old=RuntimeError("old feed down"),
               new=_feed(("com.lotatc.server.server30", "3.0.0.400")),
               installed="3.0.0.201")
    assert asyncio.run(ext.get_latest_version()) == "3.0.0.400"

    ext = _ext(monkeypatch, beta=False, old=OLD_FEED, new=RuntimeError("new feed down"))
    assert asyncio.run(ext.get_latest_version()) == "2.9.1.400"


def test_a_non_200_feed_is_skipped(monkeypatch):
    ext = _ext(monkeypatch, beta=False, old=_Response(503, "nope"),
               new=_feed(("com.lotatc.server.server30", "3.0.0.400")),
               installed="3.0.0.201")
    assert asyncio.run(ext.get_latest_version()) == "3.0.0.400"

    ext = _ext(monkeypatch, beta=False, old=OLD_FEED, new=_Response(503, "nope"))
    assert asyncio.run(ext.get_latest_version()) == "2.9.1.400"


def test_malformed_xml_is_skipped(monkeypatch):
    ext = _ext(monkeypatch, beta=False, old="<Updates><PackageUpdate>",
               new=_feed(("com.lotatc.server.server30", "3.0.0.400")),
               installed="3.0.0.201")
    assert asyncio.run(ext.get_latest_version()) == "3.0.0.400"


def test_a_feed_without_a_matching_package_is_skipped(monkeypatch):
    ext = _ext(monkeypatch, beta=False, old=OLD_FEED,
               new=_feed(("com.lotatc.server.serverovgme23", "9.9.9.400")))
    assert asyncio.run(ext.get_latest_version()) == "2.9.1.400"


def test_both_feeds_failing_falls_back_to_the_installed_version(monkeypatch):
    ext = _ext(monkeypatch, beta=False, old=RuntimeError("down"), new=RuntimeError("down"),
               installed="2.9.1.399")
    assert asyncio.run(ext.get_latest_version()) == "2.9.1.399"


def test_an_unknown_installed_version_falls_back_to_it(monkeypatch):
    """No parseable installed base -> no major to filter by -> the installed value is returned."""
    for installed in ("unknown", None, ""):
        ext = _ext(monkeypatch, beta=True, old=OLD_FEED,
                   new=_feed(("com.lotatc.server.server30", "3.0.0.400")),
                   installed=installed)
        assert asyncio.run(ext.get_latest_version()) == installed


# --------------------------------------------------------------------------------- config flag

def test_prepare_does_not_write_beta_into_config_custom_lua(monkeypatch, tmp_path):
    inst = tmp_path / "lotatc_inst"
    inst.mkdir()
    home = tmp_path / "home"
    home.mkdir()

    ext = object.__new__(LotAtc)
    ext._name = "LotAtc"
    ext.config = {"installation": str(inst), "port": 19999, "autoupdate": True, "beta": True}
    ext.home = str(home)
    ext.locals = {}
    ext.log = logging.getLogger("tests.lotatc")
    ext.node = SimpleNamespace(installation=str(inst), proxy=None, proxy_auth=None)
    ext.server = SimpleNamespace(name="LotAtc Beta Server", extensions={})

    async def _no_update_instance(force: bool) -> bool:
        return False

    async def _latest_version() -> str:
        return "2.9.1.400"

    async def _no_update(version: str | None = None) -> bool:
        return True

    ext.update_instance = _no_update_instance
    ext.get_latest_version = _latest_version
    ext.update = _no_update

    assert asyncio.run(ext.prepare()) is True

    written = (home / "config.custom.lua").read_text(encoding="utf-8")
    assert "beta" not in written
    assert "autoupdate" not in written
    assert "port" in written


def test_beta_is_a_node_option_and_not_an_instance_option():
    assert "beta" in LotAtc.NODES_CONFIG_DICT
    assert LotAtc.NODES_CONFIG_DICT["beta"]["type"] is bool
    assert LotAtc.NODES_CONFIG_DICT["beta"]["default"] is False
    assert "beta" not in LotAtc.CONFIG_DICT
