"""Squadron applications — the decision path and the panel states.

The site's HTTP surface for these routes needs a signed-in OAuth session and the whole squadron read
behind it; these pins cover the two pieces that carry the RULES instead: the statements (a decision
only ever touches a row that is still pending, and an approval is what puts a pilot on the roster) and
the join panel's states, which are pure and therefore cheap to pin exactly.
"""

import asyncio

import pytest

from services.webservice import site_reads
from services.webservice.pages import site_squads


class RecordedPool:
    """A pool that records every statement and answers with whatever the test declared."""

    def __init__(self, answers=None):
        self.answers = answers or {}
        self.statements = []
        #: the statements that ran without answering rows (a bare execute, as psycopg needs)
        self.executed = []

    class _Conn:
        def __init__(self, owner):
            self.owner = owner

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def execute(self, statement, params=None):
            # a statement that answers no rows (INSERT/UPDATE/DELETE without RETURNING) is EXECUTED,
            # never iterated: psycopg raises "the last operation didn't produce records" when a
            # cursor is fetched over one, and the fake below models that. A SELECT still has to go
            # through _fetch_all.
            head = statement.strip().split()[0].upper() if statement.strip() else ""
            if head in ("INSERT", "UPDATE", "DELETE") and "RETURNING" not in statement.upper():
                self.owner.statements.append((statement, params))
                self.owner.executed.append((statement, params))
                return None
            raise AssertionError("a statement that answers rows is read with _fetch_all")

    def connection(self):
        return RecordedPool._Conn(self)

    def answer_for(self, statement, params):
        self.statements.append((statement, params))
        for marker, rows in self.answers.items():
            if marker in statement:
                return rows(params) if callable(rows) else rows
        return []


@pytest.fixture(autouse=True)
def patch_fetch(monkeypatch):
    """Route the module's own ``_fetch_all`` through the recorded pool's answers."""

    async def fetch(conn, statement, params=None):
        # psycopg's own rule: a statement that produced no result set cannot be fetched. Modelling
        # it here is what turns every read test into a guard against the class of defect that
        # answered a live Approve with ProgrammingError and rolled the approval back.
        head = statement.strip().split()[0].upper() if statement.strip() else ""
        if head in ("INSERT", "UPDATE", "DELETE") and "RETURNING" not in statement.upper():
            raise AssertionError(
                "the last operation didn't produce records — execute it, do not fetch it")
        return conn.owner.answer_for(statement, params or {})

    async def exists(conn, table):
        return True

    monkeypatch.setattr(site_reads, "_fetch_all", fetch)
    monkeypatch.setattr(site_reads, "_table_exists", exists)


def run(coro):
    return asyncio.run(coro)


def test_an_approval_is_what_puts_a_pilot_on_the_roster():
    """Approving writes the membership in the same call; declining writes nothing."""
    pool = RecordedPool({"UPDATE squadron_applications": [{"id": 7, "ucid": "u-1",
                                                           "status": "approved",
                                                           "decision_note": None}]})
    decided = run(site_reads.decide_application(pool, 3, 7, "u-co", approve=True, note=""))
    assert decided and decided["status"] == "approved"
    markers = [statement.strip().split("\n")[0].strip() for statement, _params in pool.statements]
    assert any(marker.startswith("INSERT INTO squadron_members") for marker in markers), markers


def test_a_decline_writes_no_membership_and_keeps_the_note():
    pool = RecordedPool({"UPDATE squadron_applications": [{"id": 8, "ucid": "u-2",
                                                           "status": "declined",
                                                           "decision_note": "not now"}]})
    decided = run(site_reads.decide_application(pool, 3, 8, "u-xo", approve=False, note="not now"))
    assert decided and decided["status"] == "declined"
    markers = [statement.strip().split("\n")[0].strip() for statement, _params in pool.statements]
    assert not any(marker.startswith("INSERT INTO squadron_members") for marker in markers), markers


def test_a_second_decision_finds_nothing_to_decide():
    """The statement only updates a row still ``pending``; an empty answer is 'somebody was first'."""
    pool = RecordedPool({"UPDATE squadron_applications": []})
    assert run(site_reads.decide_application(pool, 3, 9, "u-xo", approve=True, note="")) is None


def test_the_pending_statement_carries_the_status_guard():
    """A decision is conditional in SQL, not in Python: the WHERE clause is the race's arbiter."""
    pool = RecordedPool({"UPDATE squadron_applications": [{"id": 1, "ucid": "u-1",
                                                           "status": "approved",
                                                           "decision_note": None}]})
    run(site_reads.decide_application(pool, 3, 1, "u-co", approve=True, note=""))
    statement = next(text for text, _params in pool.statements
                     if "UPDATE squadron_applications" in text)
    assert "AND status = 'pending'" in statement, statement


def test_a_withdraw_only_touches_the_viewers_own_pending_row():
    pool = RecordedPool({"UPDATE squadron_applications": [{"id": 4}]})
    assert run(site_reads.withdraw_application(pool, 3, ["u-1"])) is True
    statement, params = next((text, values) for text, values in pool.statements
                             if "UPDATE squadron_applications" in text)
    assert "status = 'withdrawn'" in statement and "u-1" in params["ucids"], (statement, params)


def test_an_application_with_no_message_is_still_an_application():
    pool = RecordedPool({"INSERT INTO squadron_applications": [{"id": 11}]})
    assert run(site_reads.apply_to_squadron(pool, 3, "u-1", "   ")) == 11
    _statement, params = next((text, values) for text, values in pool.statements
                              if "INSERT INTO squadron_applications" in text)
    assert params["message"] is None, params


def test_a_duplicate_pending_application_answers_nothing():
    """The partial unique index is the guarantee; an empty RETURNING is the caller's 'already in'."""
    pool = RecordedPool({"INSERT INTO squadron_applications": []})
    assert run(site_reads.apply_to_squadron(pool, 3, "u-1", "hello")) is None


# ------------------------------------------------------------------ the join panel's states

SQUADRON = 3


def panel(resolved=None, rank=None, mine=None, locked=False, signed_in=True):
    return site_squads.join_panel(resolved or {}, SQUADRON, rank, mine, locked, signed_in)


def test_a_stranger_is_offered_the_sign_in_door_and_nothing_else():
    answer = panel(signed_in=False)
    assert answer["state"] == "signed-out" and answer["action"] is None


def test_a_pending_application_is_offered_withdrawal_not_a_second_form():
    answer = panel(mine={"status": "pending", "created_at": "2026-11-12T09:00:00"})
    assert answer["state"] == "pending" and answer["action"] == "withdraw"
    assert answer["since"] == "2026-11-12"


def test_a_member_is_told_so_and_a_declined_pilot_may_apply_again():
    assert panel(mine={"status": "approved"})["action"] is None
    declined = panel(mine={"status": "declined", "decision_note": "not now"})
    assert declined["state"] == "declined" and declined["action"] == "apply"
    assert declined["note"] == "not now"


def test_a_locked_squadron_offers_no_application():
    assert panel(locked=True)["action"] is None


def test_a_commander_gets_the_management_door_instead_of_a_form():
    answer = panel(rank="CO", mine={"status": "pending"})
    assert answer["state"] == "command" and answer["action"] == "manage"


def test_an_open_squadron_offers_the_form():
    answer = panel()
    assert answer["state"] == "open" and answer["action"] == "apply"


def test_every_state_supplies_every_attribute_the_panel_reads():
    """The panel template reads ``model.join.<attr>``, and Jinja runs with StrictUndefined: a state
    that omits one 500s the whole squadron page. Every state is checked against the template's own
    list of reads, so a new read or a new state cannot leave the other side behind.
    """
    import re
    from pathlib import Path

    template = (Path(__file__).resolve().parent.parent / "services" / "webservice" / "templates"
                / "site_squadron.html").read_text(encoding="utf-8")
    reads = set(re.findall(r"model\.join\.(\w+)", template))
    assert reads, "the panel reads no join attribute — the template moved"

    states = {
        "signed-out": panel(signed_in=False),
        "command": panel(rank="CO"),
        "pending": panel(mine={"status": site_squads.STATUS_PENDING,
                               "created_at": "2026-11-12T09:00:00"}),
        "approved": panel(mine={"status": site_squads.STATUS_APPROVED}),
        "declined": panel(mine={"status": site_squads.STATUS_DECLINED,
                                "decision_note": "not now"}),
        "locked": panel(locked=True),
        "open": panel(),
    }
    for state, answer in states.items():
        missing = reads - set(answer)
        assert not missing, f"the {state} panel omits {sorted(missing)}: the page answers 500"


# ------------------------------------------------------------------ the applicant's name

def test_the_applicant_name_is_read_from_the_players_row():
    pool = RecordedPool({"FROM players": [{"name": "Pilot One"}]})
    assert run(site_reads.player_name(pool, "u-1")) == "Pilot One"
    statement, params = pool.statements[0]
    assert "FROM players" in statement and params["ucid"] == "u-1"


def test_a_pilot_with_no_players_row_answers_no_name():
    pool = RecordedPool({"FROM players": []})
    assert run(site_reads.player_name(pool, "u-1")) == ""


def test_no_ucid_reads_nothing():
    pool = RecordedPool()
    assert run(site_reads.player_name(pool, "")) == ""
    assert pool.statements == []


class _Request:
    """A POST whose form is already read."""

    method = "POST"

    def __init__(self, data=None):
        self._data = data or {}

    async def form(self):
        return self._data


def _apply_route(monkeypatch, applicant):
    """Run the real apply route for one submission; answer the applicant the DM was handed.

    Every read the route runs is stubbed, so what is pinned is the APPLICANT the route composes —
    the applicant is not a column of the squadron row (it has none), it is the submitting pilot's
    name off their ``players`` record.
    """
    import types

    from fastapi import APIRouter

    captured = {}

    def pool():
        return object()

    async def viewer(_request, _resolved, _db):
        return object(), ["u-1"]

    async def answer(_resolved, _db, _squadron_id):
        return {"id": 3, "name": "Vipers"}

    async def command(_db, _squadron_id, _ucids):
        return None

    async def mine(_db, _squadron_id, _ucids):
        return None

    async def apply(_db, _squadron_id, _ucid, _message):
        return 11

    async def name(_db, _ucid):
        return applicant

    async def notify(*args):
        captured["applicant"] = args[7]

    monkeypatch.setattr(site_squads, "resolve_site", lambda request, site: types.SimpleNamespace())
    monkeypatch.setattr(site_squads.site_pages, "pool", pool)
    monkeypatch.setattr(site_squads, "_bot", lambda: object())
    monkeypatch.setattr(site_squads, "_viewer", viewer)
    monkeypatch.setattr(site_squads, "_squadron_answer", answer)
    monkeypatch.setattr(site_squads, "_notify", notify)
    monkeypatch.setattr(site_reads, "squadron_command", command)
    monkeypatch.setattr(site_reads, "squadron_application_mine", mine)
    monkeypatch.setattr(site_reads, "apply_to_squadron", apply)
    monkeypatch.setattr(site_reads, "player_name", name)

    router = APIRouter()
    site_squads.apply_route(router, types.SimpleNamespace(key="group1"))
    endpoint = next(getattr(route, "endpoint") for route in router.routes
                    if str(getattr(route, "name", "")).startswith("site-squadron-apply"))
    run(endpoint(_Request({"message": "hello"}), "3"))
    return captured.get("applicant")


def test_the_dm_names_the_submitting_pilot_not_an_unknown(monkeypatch):
    assert _apply_route(monkeypatch, "Pilot One") == "Pilot One"


def test_a_pilot_without_a_players_row_is_named_by_their_ucid(monkeypatch):
    """The squadron row carries no applicant at all, so a blank name must not become "unknown"."""
    assert _apply_route(monkeypatch, "") == "u-1"


def test_an_approval_executes_the_join_instead_of_fetching_it():
    """The membership INSERT answers no rows, so psycopg refuses to fetch it: it must be run.

    The live symptom was an Approve that threw ``ProgrammingError: the last operation didn't
    produce records`` and rolled the approval back, leaving the row pending.
    """
    pool = RecordedPool({"UPDATE squadron_applications": [{"id": 7, "ucid": "u-1",
                                                           "status": "approved",
                                                           "decision_note": None}]})
    run(site_reads.decide_application(pool, 3, 7, "u-co", approve=True, note=""))
    joins = [(statement, params) for statement, params in pool.executed
             if "INSERT INTO squadron_members" in statement]
    assert joins, "the approval never joined the pilot to the roster"
    assert joins[0][1] == {"squadron_id": 3, "ucid": "u-1"}


def test_no_read_in_the_module_fetches_a_statement_that_answers_no_rows():
    """A module-wide ratchet: ``_fetch_all`` is only for statements that produce records.

    A statement ending in ``ON CONFLICT DO NOTHING`` (or any DML without ``RETURNING``) answers
    nothing, and iterating its cursor is a ``ProgrammingError`` at runtime that no unit double
    modelled until this pin existed.
    """
    import ast
    import pathlib

    source = pathlib.Path(site_reads.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    constants: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and \
                isinstance(node.targets[0], ast.Name):
            value = node.value
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                constants[node.targets[0].id] = value.value
            elif isinstance(value, (ast.JoinedStr, ast.BinOp)):
                constants[node.targets[0].id] = "{}"
    offenders = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "_fetch_all" and len(node.args) >= 2):
            continue
        if not isinstance(node.args[1], ast.Name):
            continue
        sql = constants.get(node.args[1].id)
        if not sql:
            continue
        head = sql.strip().split()[0].upper() if sql.strip() else ""
        if head in ("INSERT", "UPDATE", "DELETE") and "RETURNING" not in sql.upper():
            offenders.append((node.lineno, node.args[1].id))
    assert not offenders, f"fetched a statement that answers no rows: {offenders}"
