"""The User management page: the accounts it writes, the refusals that write nothing, and a save
that is LIVE.

Every refusal in the design is driven through the REAL ASGI application with the REAL local backend
and a REAL configuration file: the assertion is (a) the answer is a 303 with the console's one-shot
notice naming the rule, never a 500 and never a silent success, and (b) the file on disk is
BYTE-IDENTICAL to what it was. The live half is driven the only way it can be: an account that is
saved signs in on the NEXT request, and an account demoted from Admin is refused an Admin page on its
next request — both without rebuilding the application.

The CONTROL pin is the ordinary path: an untouched Admin still signs in, still reaches Access and the
account page, and keeps its roles while somebody else's save lands.
"""
from __future__ import annotations

import logging
import re
import types
from pathlib import Path

import pytest

from conftest import asgi_client, create_app, install_shell

from core.utils import configwrite

from services.webservice import auth as auth_module
from services.webservice import permissions
from services.webservice.auth import local as local_auth
from services.webservice.auth import routes as auth_routes
from services.webservice.pages import access as access_page
from services.webservice.pages import settings as settings_page
from services.webservice.pages import users as users_page
from services.webservice.readmodels import serverconfig

PASSWORD = "correct horse battery staple"
SESSION_SECRET = "s" * 40
USERNAME = "specialk"
SECRET_KEY = "discord_client_secret"

BOT_YAML = "roles:\n  Admin:\n    - Admins\n  DCS Admin:\n    - DCS Admins\n"


# ------------------------------------------------------------------------------------ the harness

def _hash(password: str = PASSWORD) -> str:
    """A LOW-iteration hash: the suite runs many sign-ins and 600k iterations each."""
    return local_auth.hash_password(password, iterations=local_auth.MIN_ITERATIONS)


def _config_text(*, users, discord: dict | None = None, base_url: str | None = None,
                 session_secret: str = SESSION_SECRET, access: dict | None = None) -> str:
    """The service file exactly as this page reads it, written as YAML by hand.

    Hand-written on purpose: the refusals are pinned against the file's BYTES, so the fixture must
    be a document this suite controls rather than something a writer re-serialised. *access* is the
    console's own override block (``pages/access.py``), one entry per capability.
    """
    lines = ["DEFAULT:", "  session:", f"    secret: {session_secret}", "    max_age: 600",
             "  auth:"]
    if base_url:
        lines.append(f"    public_base_url: {base_url}")
    lines.extend(["    local:", "      enabled: true", "      users:"])
    for entry in users:
        lines.append(f"        - username: {entry['username']}")
        lines.append(f"          password_hash: {entry['password_hash']}")
        lines.append(f"          roles: [{', '.join(entry['roles'])}]")
        if entry.get("scope"):
            lines.append(f"          scope: [{', '.join(entry['scope'])}]")
    if discord is not None:
        lines.append("    discord:")
        lines.append(f"      enabled: {'true' if discord.get('enabled') else 'false'}")
        if discord.get("client_id"):
            lines.append(f"      client_id: {discord['client_id']}")
        lines.append(f"      client_secret_key: {discord.get('client_secret_key', 'discord_client_secret')}")
        lines.append(f"      auto_start: {'true' if discord.get('auto_start') else 'false'}")
    if access:
        lines.append("  access:")
        for capability, entry in access.items():
            lines.append(f"    {capability}:")
            for part, value in entry.items():
                if isinstance(value, bool):
                    lines.append(f"      {part}: {'true' if value else 'false'}")
                else:
                    lines.append(f"      {part}: [{', '.join(value)}]")
    return "\n".join(lines) + "\n"


def _write(config_dir: Path, text: str) -> Path:
    path = users_page.config_path(config_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _user(username: str, roles: list[str], scope: list[str] | None = None) -> dict:
    return {"username": username, "password_hash": _hash(), "roles": roles,
            "scope": scope or []}


@pytest.fixture(autouse=True)
def node_name_for_the_validator():
    """Give the bot's own config validator a node name for the duration of a test.

    A save is validated through ``core.utils.validators`` — the very call the bot's startup makes —
    and its ``unique_port`` rule reads the node name off the parsed command line, which a test
    process never parsed.
    """
    from core.utils import validators

    args = getattr(validators, "COMMAND_LINE_ARGS", None)
    had = args is not None and hasattr(args, "node")
    if args is not None and not had:
        args.node = "TestNode"
    try:
        yield
    finally:
        if args is not None and not had:
            try:
                del args.node
            except AttributeError:      # pragma: no cover - already gone
                pass


@pytest.fixture
def config_dir(tmp_path):
    (tmp_path / "services").mkdir()
    (tmp_path / "services" / "bot.yaml").write_text(BOT_YAML, encoding="utf-8")
    _write(tmp_path, _config_text(users=[_user("specialk", ["Admin"]),
                                         _user("mod1", ["DCS Admin"]),
                                         _user("guards-co", ["DCS Admin"], ["5th Guards"]),
                                         _user("hoster", ["GameMaster"], ["91st"])]))
    return tmp_path


def _block(config_dir: Path) -> dict:
    """The service's own block as the installation would read it (session + auth)."""
    from core.utils import configwrite

    document = configwrite.load_config_file(users_page.config_path(config_dir))
    return dict(document.get("DEFAULT") or {})


def build(config_dir: Path):
    """A real application: the production factory, the shell, and the file's own auth block."""
    app = create_app()
    install_shell(app, node=types.SimpleNamespace(master=True, config_dir=str(config_dir),
                                                  plugins=[]),
                  config=_block(config_dir))
    return app


def client(app):
    """The suite's ASGI client; a 303 is NOT followed, so a test can assert it and re-read."""
    return asgi_client(app)


def token_of(html: str) -> str:
    """The session's CSRF token, read out of a RENDERED form (never minted by the test)."""
    match = re.search(r'name="_csrf_token" value="([^"]*)"', html)
    assert match, "the page rendered no CSRF field"
    return match.group(1)


def revision_of(html: str) -> str:
    match = re.search(r'name="_revision" value="([^"]*)"', html)
    assert match, "the page rendered no revision field"
    return match.group(1)


async def sign_in(http, username: str = USERNAME, password: str = PASSWORD):
    response = await http.get(auth_routes.LOGIN_PATH)
    token = token_of(response.text)
    return await http.post(auth_routes.LOGIN_PATH,
                           data={"username": username, "password": password,
                                 "_csrf_token": token})


async def page(http, path: str = users_page.USERS_PATH) -> str:
    response = await http.get(path)
    assert response.status_code == 200, f"{path} answered {response.status_code}"
    return response.text


def notice_of(html: str) -> str:
    """The one-shot notice's message, or ``""`` when the page carries none."""
    match = re.search(r'<span class="notice-msg">(.*?)</span>', html, re.S)
    return re.sub(r"<[^>]+>", "", match.group(1)).strip() if match else ""


async def post_account(http, *, name, password="", repeat="", roles=(), scope=(),
                       subject="", view="account", path=None):
    """POST the account form exactly as the browser would, from the page that rendered it."""
    form_page = path or (f"{users_page.ACCOUNT_PATH}?name={subject}" if subject
                         else users_page.ACCOUNT_PATH)
    html = await page(http, form_page)
    return await http.post(users_page.ACCOUNT_SAVE_PATH, data={
        "_csrf_token": token_of(html), "_revision": revision_of(html), "view": view,
        "subject": subject, "username": name, "password": password, "password_repeat": repeat,
        "roles": list(roles), "scope": list(scope)})


async def post_delete(http, name: str):
    html = await page(http, users_page.USERS_PATH)
    return await http.post(users_page.ACCOUNT_DELETE_PATH, data={
        "_csrf_token": token_of(html), "_revision": revision_of(html), "view": "accounts",
        "subject": name, "username": name})


async def refusal_of(http, response, config_dir: Path, before: bytes) -> str:
    """The notice a refused save left, with the file proven untouched."""
    assert response.status_code == 303, f"a refusal must redirect, not answer {response.status_code}"
    assert users_page.config_path(config_dir).read_bytes() == before, \
        "a refused save wrote the configuration file"
    landing = await page(http, response.headers["location"])
    message = notice_of(landing)
    assert message, "the refusal left no notice on the page it returned to"
    return message


# --------------------------------------------------------------------- 1. what the list shows

def test_the_scope_reads_all_servers_for_a_cluster_role_its_tokens_otherwise():
    """The scope column: a cluster role sees everything, a declaration reads as its tokens, a dash."""
    assert users_page.scope_of(["Admin"], []) == ("all", ())
    assert users_page.scope_of(["DCS Admin"], ["5th Guards"]) == ("all", ("5th Guards",))
    assert users_page.scope_of(["GameMaster"], ["5th Guards", "91st"]) == \
        ("tokens", ("5th Guards", "91st"))
    assert users_page.scope_of(["GameMaster"], []) == ("none", ())


@pytest.mark.asyncio
async def test_the_accounts_tab_lists_every_account_with_its_roles_and_scope(config_dir):
    app = build(config_dir)
    async with client(app) as http:
        assert (await sign_in(http)).status_code == 303
        html = await page(http)
    for name in ("specialk", "mod1", "guards-co", "hoster"):
        assert f'<td class="mono">{name}</td>' in html, f"{name} is missing from the list"
    assert "all servers" in html, "a cluster role's scope does not read 'all servers'"
    assert "91st" in html, "a declared scope's token is not shown"
    # the dash for an account with no cluster role and no scope is that account's own cell
    assert "—" in html


@pytest.mark.asyncio
async def test_the_accounts_are_read_through_the_login_s_own_parser(config_dir, monkeypatch):
    """No second parser: the list comes through ``auth.local.parse_users``, and a block it refuses
    makes the page SAY so instead of rendering a shorter list as if that were all there was."""
    calls: list[int] = []
    real = local_auth.parse_users

    def spy(local_config, *, config_dir):
        calls.append(1)
        return real(local_config, config_dir=config_dir)

    monkeypatch.setattr(users_page.local_auth, "parse_users", spy)
    rows, readable = users_page.accounts(config_dir)
    assert readable and len(rows) == 4 and calls, "the page parsed the block itself"

    _write(config_dir, "DEFAULT:\n  auth:\n    local:\n      enabled: true\n      users:\n"
                       "        - username: broken\n          roles: [Admin]\n")
    rows, readable = users_page.accounts(config_dir)
    assert (rows, readable) == ([], False), \
        "an account with no password_hash must make the page unreadable, not silently absent"


# --------------------------------------------------------------- 2. every refusal writes nothing

@pytest.mark.asyncio
async def test_a_duplicate_name_is_refused(config_dir):
    app = build(config_dir)
    async with client(app) as http:
        assert (await sign_in(http)).status_code == 303
        before = users_page.config_path(config_dir).read_bytes()
        response = await post_account(http, name="mod1", password=PASSWORD, repeat=PASSWORD,
                                      roles=["DCS Admin"], scope=["5th Guards"],
                                      view="accounts")
        message = await refusal_of(http, response, config_dir, before)
    assert "already exists" in message, message


@pytest.mark.asyncio
async def test_an_unequal_password_pair_is_refused(config_dir):
    app = build(config_dir)
    async with client(app) as http:
        assert (await sign_in(http)).status_code == 303
        before = users_page.config_path(config_dir).read_bytes()
        response = await post_account(http, name="newbie", password=PASSWORD, repeat=PASSWORD + "x",
                                      roles=["Admin"], view="accounts")
        message = await refusal_of(http, response, config_dir, before)
    assert "not the same" in message, message


@pytest.mark.asyncio
async def test_an_empty_password_on_a_new_account_is_refused(config_dir):
    app = build(config_dir)
    async with client(app) as http:
        assert (await sign_in(http)).status_code == 303
        before = users_page.config_path(config_dir).read_bytes()
        response = await post_account(http, name="newbie", roles=["Admin"], view="accounts")
        message = await refusal_of(http, response, config_dir, before)
    assert "needs a password" in message, message


@pytest.mark.asyncio
async def test_a_short_password_is_refused(config_dir):
    app = build(config_dir)
    async with client(app) as http:
        assert (await sign_in(http)).status_code == 303
        before = users_page.config_path(config_dir).read_bytes()
        response = await post_account(http, name="newbie", password="short", repeat="short",
                                      roles=["Admin"], view="accounts")
        message = await refusal_of(http, response, config_dir, before)
    assert str(users_page.MIN_PASSWORD_LENGTH) in message, message


@pytest.mark.asyncio
async def test_a_role_name_the_install_does_not_define_is_refused(config_dir):
    app = build(config_dir)
    async with client(app) as http:
        assert (await sign_in(http)).status_code == 303
        before = users_page.config_path(config_dir).read_bytes()
        response = await post_account(http, name="newbie", password=PASSWORD, repeat=PASSWORD,
                                      roles=["Superuser"], view="accounts")
        message = await refusal_of(http, response, config_dir, before)
    assert "Superuser" in message and "is not a role" in message, message


@pytest.mark.asyncio
async def test_a_non_cluster_role_with_no_scope_is_refused(config_dir):
    """It could sign in and see nothing — the reason the design refuses it, in the notice."""
    app = build(config_dir)
    async with client(app) as http:
        assert (await sign_in(http)).status_code == 303
        before = users_page.config_path(config_dir).read_bytes()
        response = await post_account(http, name="newbie", password=PASSWORD, repeat=PASSWORD,
                                      roles=["GameMaster"], view="accounts")
        message = await refusal_of(http, response, config_dir, before)
    assert "see nothing" in message, message


@pytest.mark.asyncio
async def test_a_scope_value_no_server_declares_is_refused(config_dir):
    app = build(config_dir)
    async with client(app) as http:
        assert (await sign_in(http)).status_code == 303
        before = users_page.config_path(config_dir).read_bytes()
        response = await post_account(http, name="newbie", password=PASSWORD, repeat=PASSWORD,
                                      roles=["GameMaster"], scope=["Nowhere"], view="accounts")
        message = await refusal_of(http, response, config_dir, before)
    assert "Nowhere" in message, message


@pytest.mark.asyncio
async def test_deleting_the_last_admin_is_refused(config_dir):
    app = build(config_dir)
    async with client(app) as http:
        assert (await sign_in(http)).status_code == 303
        before = users_page.config_path(config_dir).read_bytes()
        response = await post_delete(http, "specialk")
        message = await refusal_of(http, response, config_dir, before)
    assert "last account holding Admin" in message, message


@pytest.mark.asyncio
async def test_demoting_the_last_admin_is_refused(config_dir):
    app = build(config_dir)
    async with client(app) as http:
        assert (await sign_in(http)).status_code == 303
        before = users_page.config_path(config_dir).read_bytes()
        response = await post_account(http, name="specialk", roles=["DCS Admin"],
                                      subject="specialk")
        message = await refusal_of(http, response, config_dir, before)
    assert "last account holding Admin" in message, message


# ------------------------------------------------------------------- 3. a save is LIVE, at once

@pytest.mark.asyncio
async def test_a_saved_account_signs_in_on_the_next_request(config_dir):
    """No restart: the identity layer is rebuilt in process by the save itself."""
    app = build(config_dir)
    async with client(app) as http:
        assert (await sign_in(http)).status_code == 303
        response = await post_account(http, name="newbie", password=PASSWORD, repeat=PASSWORD,
                                      roles=["DCS Admin"], view="accounts")
        assert response.status_code == 303
        assert "in effect now" in notice_of(await page(http, response.headers["location"]))

    assert "username: newbie" in users_page.config_path(config_dir).read_text(encoding="utf-8")
    async with client(app) as newcomer:
        assert (await sign_in(newcomer, "newbie")).status_code == 303, \
            "the saved account cannot sign in on the next request"
        assert (await newcomer.get("/")).status_code == 200
        # a DCS Admin is not an Admin: the account directory stays out of reach
        assert (await newcomer.get(users_page.USERS_PATH)).status_code == 403


@pytest.mark.asyncio
async def test_an_account_demoted_from_admin_is_refused_on_its_next_request(config_dir):
    """The session keeps its identity; the ROLES are re-read from the new file on every request."""
    _write(config_dir, _config_text(users=[_user("specialk", ["Admin"]),
                                           _user("mod2", ["Admin"]),
                                           _user("mod1", ["DCS Admin"])]))
    app = build(config_dir)
    async with client(app) as owner, client(app) as http:
        assert (await sign_in(owner, "specialk")).status_code == 303
        assert (await owner.get(access_page.ACCESS_PATH)).status_code == 200

        assert (await sign_in(http, "mod2")).status_code == 303
        response = await post_account(http, name="specialk", roles=["DCS Admin"],
                                      subject="specialk")
        assert response.status_code == 303
        assert "in effect now" in notice_of(await page(http, response.headers["location"]))

        # the SAME session that was open: no new sign-in, and the Admin-only page is refused
        assert (await owner.get(access_page.ACCESS_PATH)).status_code == 403, \
            "a demoted account kept an Admin page on its next request"
        assert (await owner.get("/")).status_code == 200, "the session itself was dropped"


@pytest.mark.asyncio
async def test_an_untouched_admin_still_signs_in_and_keeps_its_roles_during_a_save(config_dir):
    """THE CONTROL: the ordinary path is unchanged by somebody else's save."""
    app = build(config_dir)
    async with client(app) as admin:
        assert (await sign_in(admin)).status_code == 303
        assert (await admin.get(access_page.ACCESS_PATH)).status_code == 200
        assert (await admin.get(settings_page.SETTINGS_PATH)).status_code == 200

        async with client(app) as other:
            assert (await sign_in(other)).status_code == 303
            response = await post_account(other, name="newbie", password=PASSWORD,
                                          repeat=PASSWORD, roles=["DCS Admin"],
                                          view="accounts")
            assert response.status_code == 303

        # the very same session, after somebody else's save: unchanged
        assert (await admin.get(access_page.ACCESS_PATH)).status_code == 200
        assert (await admin.get(settings_page.SETTINGS_PATH)).status_code == 200
        assert (await admin.get(users_page.USERS_PATH)).status_code == 200

    # and it still signs in from scratch
    async with client(app) as fresh:
        assert (await sign_in(fresh)).status_code == 303
        assert (await fresh.get(access_page.ACCESS_PATH)).status_code == 200


@pytest.mark.asyncio
async def test_a_save_keeps_the_rest_of_the_file_byte_identical(config_dir):
    """The write is the config primitive: every other key survives exactly as it was."""
    before = users_page.config_path(config_dir).read_text(encoding="utf-8")
    app = build(config_dir)
    async with client(app) as http:
        assert (await sign_in(http)).status_code == 303
        assert (await post_account(http, name="newbie", password=PASSWORD, repeat=PASSWORD,
                                   roles=["Admin"], view="accounts")).status_code == 303
    after = users_page.config_path(config_dir).read_text(encoding="utf-8")
    assert "session:" in after and SESSION_SECRET in after
    assert after.startswith(before.split("      users:")[0]), \
        "a save rewrote the part of the file it does not own"
    assert "username: newbie" in after


@pytest.mark.asyncio
async def test_an_edit_that_leaves_the_password_empty_keeps_the_stored_hash(config_dir):
    """Both password fields blank = keep the hash; and a STORED scope stays writable and written."""
    before = users_page.config_path(config_dir).read_text(encoding="utf-8")
    hash_before = re.search(r"username: hoster\n\s+password_hash: (\S+)", before).group(1)
    app = build(config_dir)
    async with client(app) as http:
        assert (await sign_in(http)).status_code == 303
        response = await post_account(http, name="hoster", roles=["GameMaster"], scope=["91st"],
                                      subject="hoster")
        assert response.status_code == 303
        assert "in effect now" in notice_of(await page(http, response.headers["location"]))
    after = users_page.config_path(config_dir).read_text(encoding="utf-8")
    assert hash_before in after, "an empty password pair replaced the stored hash"
    assert "scope: [91st]" in after, "a scope the account already carried was not written back"


# ------------------------------------------------------- 4. the Discord card and the role map

def test_the_redirect_uri_is_the_installation_wide_auth_path(config_dir):
    """Built from the configured origin, and NEVER under the console's own mount."""
    _write(config_dir, _config_text(users=[_user("specialk", ["Admin"])],
                                    base_url="https://dcs.example.com"))
    state = users_page.discord_state(config_dir)
    assert state["redirect_uri"] == "https://dcs.example.com/auth/discord/callback"
    assert "/console" not in state["redirect_uri"]
    assert users_page.redirect_uri("https://dcs.example.com/") == \
        "https://dcs.example.com/auth/discord/callback"


@pytest.mark.asyncio
async def test_the_discord_tab_offers_setup_when_nothing_is_configured(config_dir):
    app = build(config_dir)
    async with client(app) as http:
        assert (await sign_in(http)).status_code == 303
        html = await page(http, f"{users_page.USERS_PATH}?tab=discord")
    assert "not configured" in html
    assert 'name="client_id"' in html and 'name="client_secret"' in html
    assert "Turn on Discord sign-in" in html
    assert 'name="' + users_page.FIELD_ACTION + '"' not in html, \
        "a switched-off door offered its own turn-off control"


@pytest.mark.asyncio
async def test_saving_the_discord_block_stores_the_secret_outside_the_file(config_dir):
    app = build(config_dir)
    async with client(app) as http:
        assert (await sign_in(http)).status_code == 303
        html = await page(http, f"{users_page.USERS_PATH}?tab=discord")
        response = await http.post(users_page.DISCORD_SAVE_PATH, data={
            "_csrf_token": token_of(html), "_revision": revision_of(html),
            "client_id": "1184000000000000000", "client_secret": "s3cr3t-value",
            "client_secret_key": "discord_client_secret",
            "public_base_url": "https://dcs.example.com", "auto_start": "1"})
        assert response.status_code == 303
        landing = await page(http, response.headers["location"])
    assert "in effect now" in notice_of(landing)
    text = users_page.config_path(config_dir).read_text(encoding="utf-8")
    assert "enabled: true" in text
    assert "client_id: 1184000000000000000" in text, "the client id was not written as an id"
    assert "client_secret_key: discord_client_secret" in text
    assert "auto_start: true" in text
    assert "https://dcs.example.com" in text
    assert "s3cr3t-value" not in text, "the client secret was written into the configuration file"

    from core.utils.os import get_password

    assert get_password("discord_client_secret", config_dir=str(config_dir)) == "s3cr3t-value"
    # and the next render reads the state back out of the file
    state = users_page.discord_state(config_dir)
    assert state["enabled"] and state["has_secret"] and state["configured"]


@pytest.mark.asyncio
async def test_test_connection_asks_discord_and_stores_nothing(config_dir, monkeypatch):
    seen: list[tuple[str, str]] = []

    async def probe(client_id, secret):
        seen.append((client_id, secret))
        return True, ""

    monkeypatch.setattr(users_page, "check_credentials", probe)
    before = users_page.config_path(config_dir).read_bytes()
    app = build(config_dir)
    async with client(app) as http:
        assert (await sign_in(http)).status_code == 303
        html = await page(http, f"{users_page.USERS_PATH}?tab=discord")
        response = await http.post(users_page.DISCORD_TEST_PATH, data={
            "_csrf_token": token_of(html), "client_id": "1184000000000000000",
            "client_secret": "s3cr3t-value", "public_base_url": "https://dcs.example.com"})
        assert response.status_code == 303
        landing = await page(http, response.headers["location"])
    assert seen == [("1184000000000000000", "s3cr3t-value")], seen
    assert "accepted" in notice_of(landing), notice_of(landing)
    assert users_page.config_path(config_dir).read_bytes() == before, \
        "Test connection wrote the configuration file"


@pytest.mark.asyncio
async def test_test_connection_reports_discord_s_exact_refusal(config_dir, monkeypatch):
    async def probe(client_id, secret):
        return False, "invalid_client: Invalid Form Body"

    monkeypatch.setattr(users_page, "check_credentials", probe)
    app = build(config_dir)
    async with client(app) as http:
        assert (await sign_in(http)).status_code == 303
        html = await page(http, f"{users_page.USERS_PATH}?tab=discord")
        response = await http.post(users_page.DISCORD_TEST_PATH, data={
            "_csrf_token": token_of(html), "client_id": "1184000000000000000",
            "client_secret": "wrong"})
        assert response.status_code == 303
        landing = await page(http, response.headers["location"])
    message = notice_of(landing)
    assert "invalid_client" in message, message
    assert "Invalid Form Body" in message, message


@pytest.mark.asyncio
async def test_the_role_map_is_one_sentence_when_the_bot_cannot_be_read(config_dir, monkeypatch):
    monkeypatch.setattr(serverconfig, "live_bot", lambda: None)
    app = build(config_dir)
    async with client(app) as http:
        assert (await sign_in(http)).status_code == 303
        html = await page(http, f"{users_page.USERS_PATH}?tab=discord")
    assert "cannot be read right now" in html
    assert "Console role" not in html, "an unreadable bot rendered an (empty) table"


@pytest.mark.asyncio
async def test_the_role_map_shows_the_bot_s_own_mapping(config_dir, monkeypatch):
    role = types.SimpleNamespace(id=1, name="Admins", position=1, managed=False)
    guild = types.SimpleNamespace(roles=[role])
    monkeypatch.setattr(serverconfig, "live_bot",
                        lambda: types.SimpleNamespace(guilds=[guild]))
    app = build(config_dir)
    async with client(app) as http:
        assert (await sign_in(http)).status_code == 303
        html = await page(http, f"{users_page.USERS_PATH}?tab=discord")
    assert "Console role" in html
    assert "Admin" in html and "@Admins" in html
    assert "cannot be read right now" not in html


# --------------------------------------------------------------- 5. the writes' shape and i18n

@pytest.mark.asyncio
async def test_every_write_form_carries_the_csrf_token_and_data_async(config_dir):
    app = build(config_dir)
    async with client(app) as http:
        assert (await sign_in(http)).status_code == 303
        admin = await page(http)
        account = await page(http, f"{users_page.ACCOUNT_PATH}?name=mod1")
        discord = await page(http, f"{users_page.USERS_PATH}?tab=discord")
    for label, html, action in (
            ("delete", admin, users_page.ACCOUNT_DELETE_PATH),
            ("account save", account, users_page.ACCOUNT_SAVE_PATH),
            ("account delete", account, users_page.ACCOUNT_DELETE_PATH),
            ("discord save", discord, users_page.DISCORD_SAVE_PATH)):
        forms = re.findall(rf'<form[^>]*action="{re.escape(action)}"[^>]*>.*?</form>', html, re.S)
        assert forms, f"no form posts to {action} ({label})"
        for form in forms:
            assert "data-async" in form.split(">")[0], f"{label}: the write form is not async"
            assert users_page.FIELD_REVISION in form, f"{label}: no revision field"
            assert users_page.session.CSRF_FIELD in form, f"{label}: no CSRF field"


def test_every_string_this_page_marks_is_in_all_nine_catalogs():
    """This page's OWN msgids, in every shipped catalog.

    The suite's global extraction gate compares the whole console against the catalogs, so a gap
    another page opens would hide this page's own missing entries behind its failure. This pin reads
    the msgids THIS module marks (they all live in Python — the template renders them through ``_``)
    and requires each one in all nine ``webui`` catalogs, which is what "a new msgid reaches every
    catalog" means for this page.
    """
    from test_webui_i18n import _catalog_msgids, _python_msgids

    msgids = _python_msgids(Path(users_page.__file__))
    assert len(msgids) > 60, f"the page marks only {len(msgids)} strings — the scan found nothing"
    for expected in ("User management", "Local accounts", "Discord sign-in", "Test connection",
                     "Nothing was saved: %(name)s is the last account holding Admin, and the console "
                     "would be left without one."):
        assert expected in msgids, f"{expected!r} is not marked for extraction"
    missing: dict[str, list[str]] = {}
    for language in ("de", "es", "ru", "cn", "tr", "fr", "it", "pl", "pt"):
        catalog = _catalog_msgids(language, Path("/tmp/unused.pot"))
        absent = sorted(msgids - catalog)
        if absent:
            missing[language] = absent
    assert missing == {}, f"catalogs without this page's msgids: {missing}"


def test_the_page_adds_no_css_of_its_own():
    """The mock's classes are the shipped ones; a ``.users-`` rule in the sheet would be new CSS."""
    sheet = (Path(users_page.__file__).parent.parent / "static" / "shell.css").read_text(
        encoding="utf-8")
    assert ".users-" not in sheet


def test_the_page_declares_its_two_capabilities_admin_only():
    users_page.declare()
    assert permissions.roles_for_capability(users_page.CAPABILITY_VIEW) == ("Admin",)
    assert permissions.roles_for_capability(users_page.CAPABILITY_WRITE) == ("Admin",)
    assert set(users_page.capabilities().values()) == {users_page.CAPABILITY_VIEW,
                                                       users_page.CAPABILITY_WRITE}


# --------------------------------------------------------------- 6. the reload entry point itself

def test_reload_auth_rebuilds_the_manager_and_reinstalls_all_three_resolvers(config_dir):
    app = build(config_dir)
    first = app.state.webui_auth
    _write(config_dir, _config_text(users=[_user("specialk", ["Admin"]),
                                           _user("later", ["Admin"])]))
    from services.webservice import auth as auth_module

    second = auth_module.reload_auth(app, config_dir=config_dir)
    assert second is not first and app.state.webui_auth is second
    assert second.backend("local").users["later"].roles == ("Admin",)
    assert permissions._ROLE_RESOLVER.__self__ is second, "the role resolver was not re-installed"
    assert permissions._SCOPE_RESOLVER.__self__ is second, "the scope resolver was not re-installed"
    assert permissions._MANAGER_RESOLVER.__self__ is second, \
        "the manager resolver was not re-installed"


def test_reload_auth_refuses_when_the_file_cannot_be_read(config_dir):
    app = build(config_dir)
    users_page.config_path(config_dir).write_text("DEFAULT: [unclosed\n", encoding="utf-8")

    with pytest.raises(ValueError):
        auth_module.reload_auth(app, config_dir=config_dir)


# ------------------------------- 7. a refused Discord save leaves the store exactly as it was

def _secret_file(config_dir: Path) -> Path:
    """The file the secret store keeps one key in (``core.utils.os.set_password``)."""
    return Path(config_dir) / ".secret" / f"{SECRET_KEY}.pkl"


def _store(config_dir: Path, value: str) -> None:
    from core.utils.os import set_password

    set_password(SECRET_KEY, value, config_dir=str(config_dir))


def _stored(config_dir: Path) -> str:
    from core.utils.os import get_password

    return get_password(SECRET_KEY, config_dir=str(config_dir))


def _discord_file(config_dir: Path, *, broken_schema: bool = False) -> None:
    """A service file carrying a Discord block, optionally one the schema must refuse."""
    _write(config_dir, _config_text(users=[_user("specialk", ["Admin"])],
                                    discord={"enabled": False,
                                             "client_secret_key": SECRET_KEY}))
    if broken_schema:
        path = users_page.config_path(config_dir)
        path.write_text(path.read_text(encoding="utf-8").replace(
            "DEFAULT:\n", "DEFAULT:\n  port: not-a-port\n", 1), encoding="utf-8")


def _discord_values(secret: str) -> dict:
    return {"client_id": "1184000000000000000", "client_secret": secret,
            "client_secret_key": SECRET_KEY, "public_base_url": "https://dcs.example.com",
            "auto_start": False}


def test_a_stale_discord_save_leaves_the_old_secret_in_the_store(config_dir):
    """The write is refused before it lands: the typed replacement must not survive it."""
    _discord_file(config_dir)
    _store(config_dir, "the-old-pairing")
    before_file = users_page.config_path(config_dir).read_bytes()
    before_store = _secret_file(config_dir).read_bytes()

    with pytest.raises(configwrite.StaleConfigRevision):
        users_page.save_discord(config_dir, _discord_values("a-new-secret"), enabled=True,
                                expect_revision="0" * 64)

    assert _stored(config_dir) == "the-old-pairing", \
        "a refused save replaced the secret the store held"
    assert _secret_file(config_dir).read_bytes() == before_store, \
        "a refused save rewrote the secret store"
    assert users_page.config_path(config_dir).read_bytes() == before_file


def test_a_discord_save_the_schema_refuses_leaves_the_old_secret_in_the_store(config_dir):
    """Same invariant for the other refusal the page meets: a document the schema will not have."""
    _discord_file(config_dir, broken_schema=True)
    _store(config_dir, "the-old-pairing")
    before_file = users_page.config_path(config_dir).read_bytes()
    before_store = _secret_file(config_dir).read_bytes()

    with pytest.raises(configwrite.ConfigWriteError):
        users_page.save_discord(config_dir, _discord_values("a-new-secret"), enabled=True,
                                expect_revision=configwrite.config_revision(
                                    users_page.config_path(config_dir)))

    assert _stored(config_dir) == "the-old-pairing", \
        "a refused save replaced the secret the store held"
    assert _secret_file(config_dir).read_bytes() == before_store
    assert users_page.config_path(config_dir).read_bytes() == before_file


def test_a_refused_discord_save_leaves_no_key_when_the_store_had_none(config_dir):
    """The rollback removes the key — an empty entry is a secret the file does not name."""
    _discord_file(config_dir)
    assert not _secret_file(config_dir).exists()

    with pytest.raises(configwrite.StaleConfigRevision):
        users_page.save_discord(config_dir, _discord_values("typed-once"), enabled=True,
                                expect_revision="0" * 64)

    assert not _secret_file(config_dir).exists(), "a refused save left a secret behind"
    assert users_page.secret_stored(config_dir, SECRET_KEY) is False


def test_a_discord_save_that_lands_stores_the_new_secret(config_dir):
    """THE CONTROL: the rollback only ever unwinds a refusal."""
    _discord_file(config_dir)
    _store(config_dir, "the-old-pairing")

    users_page.save_discord(config_dir, _discord_values("the-new-pairing"), enabled=True,
                            expect_revision=configwrite.config_revision(
                                users_page.config_path(config_dir)))

    assert _stored(config_dir) == "the-new-pairing"
    assert users_page.secret_stored(config_dir, SECRET_KEY) is True


@pytest.mark.asyncio
async def test_a_refused_discord_save_shows_the_same_refusal_and_keeps_the_secret(config_dir):
    """Through the page: the notice is unchanged and the store still holds the previous value."""
    _discord_file(config_dir)
    _store(config_dir, "the-old-pairing")
    before_file = users_page.config_path(config_dir).read_bytes()
    app = build(config_dir)
    async with client(app) as http:
        assert (await sign_in(http)).status_code == 303
        html = await page(http, f"{users_page.USERS_PATH}?tab=discord")
        response = await http.post(users_page.DISCORD_SAVE_PATH, data={
            "_csrf_token": token_of(html), "_revision": "0" * 64,
            "client_id": "1184000000000000000", "client_secret": "a-new-secret",
            "client_secret_key": SECRET_KEY,
            "public_base_url": "https://dcs.example.com"})
        assert response.status_code == 303
        message = await refusal_of(http, response, config_dir, before_file)
    assert message == access_page.SAVE_REFUSED_STALE, message
    assert _stored(config_dir) == "the-old-pairing", \
        "the refused save the page reported still replaced the stored secret"


# ---------------------------------- 8. a failed rebuild fails CLOSED (deny all, never fail-old)

def _raising_builder():
    def raise_it(*args, **kwargs):
        raise ValueError("auth.local.users 'specialk' has no password_hash")

    return raise_it


def test_a_failed_reload_installs_a_deny_all_manager(config_dir, monkeypatch, caplog):
    """The file is already written when the rebuild runs: the OLD rights must not stay in force."""
    app = build(config_dir)
    before = app.state.webui_auth
    assert before.backends, "this pin needs a working identity layer to start from"

    monkeypatch.setattr(local_auth, "local_backend", _raising_builder())
    caplog.set_level(logging.CRITICAL, logger="services.webservice.auth")
    with pytest.raises(ValueError):
        auth_module.reload_auth(app, config_dir=config_dir)

    installed = app.state.webui_auth
    assert installed is not before and installed.backends == (), \
        "a failed rebuild left the previous manager installed"
    assert permissions._ROLE_RESOLVER.__self__ is installed, "the role resolver is the old one"
    assert permissions._SCOPE_RESOLVER.__self__ is installed, "the scope resolver is the old one"
    assert permissions._MANAGER_RESOLVER.__self__ is installed, \
        "the manager resolver is the old one"
    critical = [record for record in caplog.records if record.levelno == logging.CRITICAL]
    assert critical, "a failed rebuild logged no CRITICAL line"
    assert "could not be rebuilt" in critical[-1].getMessage(), critical[-1].getMessage()


@pytest.mark.asyncio
async def test_a_failed_reload_makes_a_previously_valid_admin_answer_403(config_dir, monkeypatch):
    """Fail CLOSED: the same session, the next request, and every gated page is refused."""
    app = build(config_dir)
    async with client(app) as http:
        assert (await sign_in(http)).status_code == 303
        assert (await http.get(access_page.ACCESS_PATH)).status_code == 200

        monkeypatch.setattr(local_auth, "local_backend", _raising_builder())
        with pytest.raises(ValueError):
            auth_module.reload_auth(app, config_dir=config_dir)

        # the SAME session, no new sign-in: the rights the old manager granted are gone
        assert (await http.get(access_page.ACCESS_PATH)).status_code == 403, \
            "a demoted Admin kept its rights after the rebuild failed"
        assert (await http.get(users_page.USERS_PATH)).status_code == 403
        # and the door is still a page, not a 500
        assert (await http.get(auth_routes.LOGIN_PATH)).status_code == 200, \
            "a failed rebuild turned the login page into an error"

        # THE CONTROL: a rebuild that lands restores the Admin's access on its next request
        monkeypatch.undo()
        auth_module.reload_auth(app, config_dir=config_dir)
        assert (await http.get(access_page.ACCESS_PATH)).status_code == 200


# ------------------------------------- 9. users.view without users.write renders, and cannot write

@pytest.mark.asyncio
async def test_users_view_without_users_write_renders_but_refuses_every_write(config_dir):
    """The page's pair is two capabilities: Access can hand out the reader and never the writer."""
    _write(config_dir, _config_text(
        users=[_user("specialk", ["Admin"]), _user("mod1", ["DCS Admin"])],
        access={users_page.CAPABILITY_VIEW: {"add": ["DCS Admin"]}}))
    app = build(config_dir)
    assert permissions.roles_for_capability(users_page.CAPABILITY_VIEW) == ("Admin", "DCS Admin")
    assert permissions.roles_for_capability(users_page.CAPABILITY_WRITE) == ("Admin",)

    async with client(app) as http:
        assert (await sign_in(http, "mod1")).status_code == 303
        html = await page(http)                       # the list renders for a non-Admin reader
        assert "mod1" in html and users_page.PAGE_TITLE in html, \
            "the reader was shown something other than the account list"
        token, revision = token_of(html), revision_of(html)
        writes = {
            users_page.ACCOUNT_SAVE_PATH: {"view": "accounts", "subject": "",
                                           "username": "newbie", "password": PASSWORD,
                                           "password_repeat": PASSWORD, "roles": ["DCS Admin"]},
            users_page.ACCOUNT_DELETE_PATH: {"view": "accounts", "subject": "hoster",
                                             "username": "hoster"},
            users_page.DISCORD_SAVE_PATH: {"client_id": "1184000000000000000",
                                           "client_secret": "a-secret",
                                           "public_base_url": "https://dcs.example.com"},
            users_page.DISCORD_TEST_PATH: {"client_id": "1184000000000000000",
                                           "client_secret": "a-secret"},
        }
        before = users_page.config_path(config_dir).read_bytes()
        for path, data in writes.items():
            response = await http.post(path, data={"_csrf_token": token, "_revision": revision,
                                                   **data})
            assert response.status_code == 403, \
                f"{path} answered {response.status_code} to a reader without users.write"
    assert users_page.config_path(config_dir).read_bytes() == before, \
        "a refused write changed the configuration file"
