"""The ``embed:`` site key: the model, every refusal, and the live overlay.

A site either lists the origins allowed to frame it or carries no ``embed:`` key at all. This suite
pins the shape that is accepted, each refusal class with the key and the value it names, and the one
promise the key makes to a request: a saved origin list is live on the next page load, no reload.

The refusals are the point of the card. An ``embed:`` block that names nobody must stop the shell
rather than be read as "no embedding": a frame permission that silently does nothing is
indistinguishable from one that was never written, and the operator would be left reading an iframe
that answers nothing.
"""
from __future__ import annotations

from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from services.webservice import sites
from services.webservice.sites import Embed, SiteConfigError, parse_sites

REPO_ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = REPO_ROOT / "services" / "webservice" / "schemas" / "webservice_schema.yaml"
SITE_SCHEMA_PATH = REPO_ROOT / "services" / "webservice" / "site_schema.yaml"

ROLE = "5th Guards"


def _site(embed, *, key: str = "group1"):
    """The one site of a block carrying *embed* as its ``embed:`` value, parsed and validated."""
    raw = {"slug": key, "group_role": ROLE, "embed": embed}
    catalog = parse_sites({key: raw}, known_roles=(ROLE,))
    site = catalog.site_for_slug(key)
    assert site is not None
    return site


def _refusal(embed, *, key: str = "group1") -> str:
    """The message of the refusal *embed* produces, as one string."""
    with pytest.raises(SiteConfigError) as refusal:
        _site(embed, key=key)
    return str(refusal.value)


# ------------------------------------------------------------------ the accepted shape


def test_a_declared_origin_list_is_the_embed_value():
    site = _site({"origins": ["https://5thguards.example"]})

    assert site.embed == Embed(origins=("https://5thguards.example",))


def test_the_origins_keep_the_order_the_operator_wrote_them_in():
    site = _site({"origins": ["https://second.example", "http://first.example"]})

    assert site.embed is not None
    assert site.embed.origins == ("https://second.example", "http://first.example")


@pytest.mark.parametrize("origin", [
    "https://5thguards.example",
    "http://5thguards.example",
    "http://localhost",
    "http://localhost:8000",
    "https://5thguards.example:443",
    "http://10.0.0.5",
    "https://[::1]:8443",
    "https://[::1]:443",
    "http://localhost:0080",
    "https://my-site.example",
    "HTTPS://5thguards.example",
])
def test_a_bare_origin_is_accepted(origin):
    """Each shape is a legal origin AND a legal ``frame-ancestors`` source."""
    site = _site({"origins": [origin]})

    assert site.embed is not None and site.embed.origins == (origin,)


def test_an_absent_embed_key_is_none_and_every_other_construction_keeps_working():
    """The field DEFAULTS: a ``Site`` built by a test double or an older caller is untouched."""
    assert _site(None).embed is None
    bare = sites.Site(key="root", slug="", group_role=None)
    assert bare.embed is None


def test_the_context_carries_the_embed_block():
    """The page model (``SiteContext``) sees the value, so a route reads one field, not two."""
    site = _site({"origins": ["https://5thguards.example"]})

    context = site.context({})

    assert context.embed == site.embed


def test_the_embed_block_is_content_so_a_saved_list_is_live():
    """``CONTENT_FIELDS`` is what the overlay replaces; the routes are installed structure."""
    assert "embed" in sites.CONTENT_FIELDS
    assert "embed" not in sites.STRUCTURAL_FIELDS


def test_embed_is_a_declared_site_key():
    assert "embed" in sites.SITE_KEYS
    assert sites.EMBED_KEYS == ("origins",)


def test_the_embed_value_is_frozen():
    embed = _site({"origins": ["https://5thguards.example"]}).embed

    assert embed is not None
    with pytest.raises(FrozenInstanceError):
        embed.origins = ()  # type: ignore[misc]


# ------------------------------------------------------------------------- the refusals


@pytest.mark.parametrize("embed, named", [
    ({}, "sites.group1.embed.origins"),                                # no origins: at all
    ({"origins": []}, "sites.group1.embed.origins"),                   # an empty list
    ({"origins": ""}, "sites.group1.embed.origins"),                   # a scalar where a list belongs
    ({"origins": "https://5thguards.example"}, "sites.group1.embed.origins"),
    ({"origins": [""]}, "sites.group1.embed.origins[0]"),              # an empty entry
    ({"origins": [None]}, "sites.group1.embed.origins[0]"),            # not a string
    ({"origins": [["https://a.example"]]}, "sites.group1.embed.origins[0]"),
    ({"origins": ["https://a.example/path"]}, "sites.group1.embed.origins[0]"),   # a path
    ({"origins": ["https://a.example/"]}, "sites.group1.embed.origins[0]"),       # trailing slash
    ({"origins": ["https://a.example?q=1"]}, "sites.group1.embed.origins[0]"),    # a query
    ({"origins": ["https://a.example#frag"]}, "sites.group1.embed.origins[0]"),   # a fragment
    ({"origins": ["https://*.a.example"]}, "sites.group1.embed.origins[0]"),      # a wildcard
    ({"origins": ["*"]}, "sites.group1.embed.origins[0]"),                        # a wildcard alone
    ({"origins": ["a.example"]}, "sites.group1.embed.origins[0]"),                # no scheme
    ({"origins": ["ftp://a.example"]}, "sites.group1.embed.origins[0]"),          # another scheme
    ({"origins": ["https://user@a.example"]}, "sites.group1.embed.origins[0]"),   # user info
    ({"origins": ["https://a.example:0"]}, "sites.group1.embed.origins[0]"),      # port 0
    ({"origins": ["https://a.example:99999"]}, "sites.group1.embed.origins[0]"),  # port too high
    ({"origins": ["https://a.example:abc"]}, "sites.group1.embed.origins[0]"),    # port not a number
    ({"origins": ["https://a.example", "https://a.example"]},
     "sites.group1.embed.origins[1]"),                                            # a duplicate
    ({"origins": ["https://a.example", "HTTPS://A.example"]},
     "sites.group1.embed.origins[1]"),                                            # a case-folded duplicate
    ({"origins": ["https://a.example"], "frame": True}, "sites.group1.embed.frame"),  # unknown key
    ("https://a.example", "sites.group1.embed"),                                  # the block is a scalar
])
def test_the_block_is_refused_naming_the_site_and_the_key(embed, named):
    message = _refusal(embed)

    assert named in message, message


def test_an_empty_block_is_refused_rather_than_read_as_no_embedding():
    """FAIL CLOSED: the operator wrote ``embed:``, so they meant to hand out a permission."""
    message = _refusal({})

    assert "required" in message
    assert "remove the whole 'embed:' block" in message


def test_an_empty_origin_list_is_refused():
    message = _refusal({"origins": []})

    assert "is empty" in message
    assert "remove the block" in message


def test_a_duplicate_names_both_positions():
    message = _refusal({"origins": ["https://a.example:8443", "https://a.example:8443"]})

    assert "duplicates" in message
    assert "sites.group1.embed.origins[0]" in message


@pytest.mark.parametrize("padded", [
    "https://a.example\n",
    "\nhttps://a.example",
    "https://a.example\t",
    "\thttps://a.example",
    " https://a.example",
    "https://a.example ",
])
def test_a_padded_origin_is_refused_rather_than_trimmed(padded):
    """The value lands in the header verbatim, so padding is a deviation like any other."""
    message = _refusal({"origins": [padded]})

    assert "sites.group1.embed.origins[0]" in message
    assert "whitespace" in message, message


@pytest.mark.parametrize("blank", ["", " ", "\t", "\n"])
def test_a_blank_origin_is_still_refused_as_empty(blank):
    """Whitespace-only is not a padded origin; it names nothing at all."""
    message = _refusal({"origins": [blank]})

    assert "is empty" in message, message


@pytest.mark.parametrize("origins", [
    ["https://a.example:443", "https://a.example"],
    ["https://a.example", "https://a.example:443"],
    ["http://a.example", "http://a.example:80"],
    ["HTTPS://A.example:443", "https://a.example"],
])
def test_a_default_port_spelling_is_the_same_origin(origins):
    """443 on https and 80 on http are the scheme's default, so both spellings are one origin."""
    message = _refusal({"origins": origins})

    assert "duplicates" in message, message
    assert "sites.group1.embed.origins[1]" in message, message


@pytest.mark.parametrize("origins", [
    ["https://a.example:8443", "https://a.example"],
    ["http://a.example:443", "https://a.example"],
    ["http://a.example:80", "https://a.example:443"],
])
def test_a_distinct_origin_survives_the_default_port_normalisation(origins):
    """Only the DEFAULT port folds away; every other distinct origin stays two entries."""
    site = _site({"origins": origins})

    assert site.embed is not None and site.embed.origins == tuple(origins)


@pytest.mark.parametrize("bad", [
    "https://a..b",
    "https://a..b.example",
    "https://a.b..c",
])
def test_an_empty_dot_label_is_refused(bad):
    """A host with an empty label never matches in a browser; refuse it instead of shipping it."""
    message = _refusal({"origins": [bad]})

    assert "sites.group1.embed.origins[0]" in message, message
    assert "dot" in message, message


@pytest.mark.parametrize("bad", [
    "https://a.example/path",
    "https://a.example/",
    "https://*.a.example",
    "a.example",
])
def test_the_refusal_quotes_the_offending_value(bad):
    """A refusal the operator can act on names the value they wrote, not just its position."""
    message = _refusal({"origins": [bad]})

    assert bad in message


def test_the_refusal_names_the_root_site_too():
    """The message carries the site's KEY, so the same refusal is unambiguous per site."""
    with pytest.raises(SiteConfigError) as refusal:
        parse_sites({"root": {"slug": "", "embed": {"origins": []}}})
    assert "sites.root.embed.origins" in str(refusal.value)


# ------------------------------------------------------------------- through a real file


def _declare_servers(config_dir) -> None:
    """``servers.yaml`` naming the one group token the site shows, so a group site validates."""
    (Path(config_dir) / "servers.yaml").write_text(
        "SERVER-1:\n  managed_by: [\"%s\"]\n" % ROLE, encoding="utf-8")


def _write_site(config_dir, body: str) -> None:
    """A real ``config/site.yaml``, beside the ``servers.yaml`` its group token must name."""
    _declare_servers(config_dir)
    (Path(config_dir) / sites.SITE_FILE).write_text("sites:\n" + body, encoding="utf-8")


def test_a_site_file_declares_the_origin_list(tmp_path):
    """The startup path (``load_sites``) reads the block out of ``config/site.yaml``."""
    _write_site(tmp_path,
                "  group1:\n"
                "    slug: group1\n"
                f"    group_role: \"{ROLE}\"\n"
                "    embed:\n"
                "      origins: [\"https://5thguards.example\"]\n")

    catalog = sites.load_sites({}, config_dir=tmp_path)

    site = catalog.site_for_slug("group1")
    assert site is not None and site.embed is not None
    assert site.embed.origins == ("https://5thguards.example",)


def test_a_broken_origin_in_the_file_stops_the_startup(tmp_path):
    _write_site(tmp_path,
                "  group1:\n"
                "    slug: group1\n"
                f"    group_role: \"{ROLE}\"\n"
                "    embed:\n"
                "      origins: [\"https://5thguards.example/\"]\n")

    with pytest.raises(SiteConfigError) as refusal:
        sites.load_sites({}, config_dir=tmp_path)

    assert "sites.group1.embed.origins[0]" in str(refusal.value)
    assert "https://5thguards.example/" in str(refusal.value)


# ----------------------------------------------------------------- the live overlay


def test_a_saved_origin_list_is_live_on_the_next_request(tmp_path):
    """CONTENT_FIELDS: rewrite the file between two reads, no reload, the new list is served."""
    from fastapi import FastAPI

    app = FastAPI()
    _declare_servers(tmp_path)
    sites.install_sites(app, {"sites": {"group1": {
        "slug": "group1", "group_role": ROLE,
        "embed": {"origins": ["https://first.example"]},
    }}}, config_dir=tmp_path)
    app.state.webui_config_dir = str(tmp_path)
    _write_site(tmp_path,
                "  group1:\n"
                "    slug: group1\n"
                f"    group_role: \"{ROLE}\"\n"
                "    embed:\n"
                "      origins: [\"https://first.example\"]\n")

    before = sites.live_catalog(app)

    assert before.reload_required is False
    installed_before = before.catalog.site_for_slug("group1")
    assert installed_before is not None and installed_before.embed == Embed(("https://first.example",))

    _write_site(tmp_path,
                "  group1:\n"
                "    slug: group1\n"
                f"    group_role: \"{ROLE}\"\n"
                "    embed:\n"
                "      origins: [\"https://a-much-longer-second.example:8443\", "
                "\"http://localhost:8000\"]\n")

    after = sites.live_catalog(app)

    assert after.reload_required is False
    live = after.catalog.site_for_slug("group1")
    assert live is not None and live.embed is not None
    assert live.embed.origins == ("https://a-much-longer-second.example:8443",
                                  "http://localhost:8000")
    installed = sites.sites_for(app).site_for_slug("group1")
    assert installed is not None and installed.embed == Embed(("https://first.example",)), \
        "the installed catalogue is untouched"


def test_dropping_the_block_is_live_too(tmp_path):
    """The other direction: a site that stops declaring origins stops being embeddable."""
    from fastapi import FastAPI

    app = FastAPI()
    _declare_servers(tmp_path)
    sites.install_sites(app, {"sites": {"group1": {
        "slug": "group1", "group_role": ROLE,
        "embed": {"origins": ["https://first.example"]},
    }}}, config_dir=tmp_path)
    app.state.webui_config_dir = str(tmp_path)
    _write_site(tmp_path,
                "  group1:\n"
                "    slug: group1\n"
                f"    group_role: \"{ROLE}\"\n")

    live = sites.live_catalog(app)

    assert live.reload_required is False
    site = live.catalog.site_for_slug("group1")
    assert site is not None and site.embed is None


# ------------------------------------------------------------------------- the schema


def _validate(text: str, tmp_path, schema: Path) -> None:
    """Validate *text* against *schema*; ``unique_port`` is only needed by the unrelated port rule."""
    from pykwalify.core import Core

    extension = tmp_path / "ext.py"
    extension.write_text("def unique_port(value, rule_obj, path):\n    return True\n",
                         encoding="utf-8")
    source = tmp_path / "webservice.yaml"
    source.write_text(text, encoding="utf-8")
    Core(source_file=str(source), schema_files=[str(schema)],
         extensions=[str(extension)]).validate()


def _document(schema: Path, embed_block: list[str]) -> str:
    """A site document carrying *embed_block* as ``group1``'s ``embed:`` body, in *schema*'s shape.

    The service schema nests the site block under ``DEFAULT:``; ``site_schema.yaml`` validates
    ``config/site.yaml`` itself, whose top-level key is already ``sites:``. One builder, so the two
    doors are checked against the same block and cannot drift.
    """
    base = 2 if schema == SCHEMA_PATH else 0
    pad = " " * base
    lines = [f"{pad}sites:",
             f"{pad}  group1:",
             f"{pad}    slug: group1",
             f'{pad}    group_role: "5th Guards"',
             f"{pad}    embed:"]
    lines.extend(f"{pad}      {line}" for line in embed_block)
    if schema == SCHEMA_PATH:
        lines.insert(0, "DEFAULT:")
    return "\n".join(lines) + "\n"


@pytest.mark.parametrize("schema", [SCHEMA_PATH, SITE_SCHEMA_PATH])
def test_the_schema_declares_the_embed_block(schema, tmp_path):
    """Both homes of the site block declare it: the legacy file and ``config/site.yaml``."""
    _validate(_document(schema, ['origins: ["https://5thguards.example", "http://localhost:8000"]']),
              tmp_path, schema)


def test_the_schema_refuses_a_scalar_origins(tmp_path):
    """The schema's door is as narrow as the parser's: a list of str, never one string."""
    from pykwalify.errors import SchemaError

    with pytest.raises(SchemaError):
        _validate(_document(SCHEMA_PATH, ['origins: "https://5thguards.example"']),
                  tmp_path, SCHEMA_PATH)


def test_the_schema_refuses_an_unknown_key_inside_the_block(tmp_path):
    from pykwalify.errors import SchemaError

    with pytest.raises(SchemaError):
        _validate(_document(SCHEMA_PATH, ['origins: ["https://5thguards.example"]', "frame: true"]),
                  tmp_path, SCHEMA_PATH)
