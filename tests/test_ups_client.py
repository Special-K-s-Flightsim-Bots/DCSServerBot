"""Pins for the NUT2 client reply parsing (services/ups/nut2.py).

Every case drives ``PyNUTClient`` through a stub transport: the client is built with
``__new__`` so no socket is ever opened, and the canned reply text is handed back by the
stub's ``read_until``. The defect under test is that a reply the parser cannot read must
raise ``PyNUTError`` — a caller catching it (services/ups/service.py) must never see
``ValueError``, ``IndexError``, ``TypeError`` or ``AttributeError``.

Not covered: a real NUT server reply over the wire, the telnetlib3 transport itself.
"""
import pytest

from services.ups.nut2 import PyNUTClient, PyNUTError

UPS = "ups"
BEGIN_VARS = "BEGIN LIST VAR %s\n" % UPS
END_VARS = "END LIST VAR %s\n" % UPS


class StubTransport:
    """Stand-in for the telnetlib3 handler: replays canned bytes, records commands."""

    def __init__(self, replies):
        self._replies = list(replies)
        self.written = []
        self.reads = []

    def read_until(self, expected, timeout):
        self.reads.append(expected)
        item = self._replies.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item.encode("ascii")

    def write(self, data):
        self.written.append(data)

    def close(self):
        pass


def make_client(replies):
    """A PyNUTClient wired to a stub transport, without touching a socket."""
    client = PyNUTClient.__new__(PyNUTClient)
    client._host = "stub-host"
    client._port = 3493
    client._login = None
    client._password = None
    client._timeout = 5
    client._persistent = True
    client._srv_handler = StubTransport(replies)
    return client


def list_vars_reply(body):
    return [BEGIN_VARS, body + END_VARS]


def test_healthy_reply_returns_var_map():
    """Control: the well-formed path keeps its exact contract."""
    client = make_client(list_vars_reply(
        'VAR %s battery.charge "100"\n'
        'VAR %s ups.status "OL"\n'
        'VAR %s battery.runtime "3600"\n' % (UPS, UPS, UPS)))
    assert client.list_vars(UPS) == {
        "battery.charge": "100",
        "ups.status": "OL",
        "battery.runtime": "3600",
    }
    assert client._srv_handler.written == [("LIST VAR %s\n" % UPS).encode("ascii")]


def test_value_is_stored_unstripped_and_key_is_stripped():
    """The value is the text between the quotes; the key is stripped."""
    client = make_client(list_vars_reply('VAR %s  battery.charge  "100 "\n' % UPS))
    assert client.list_vars(UPS) == {"battery.charge": "100 "}


def test_end_marker_only_reply_raises_pynuterror():
    client = make_client(list_vars_reply(""))
    with pytest.raises(PyNUTError) as exc:
        client.list_vars(UPS)
    assert "END LIST VAR ups" in str(exc.value)


def test_blank_line_before_end_raises_pynuterror():
    client = make_client(list_vars_reply('VAR %s battery.charge "100"\n\n' % UPS))
    with pytest.raises(PyNUTError) as exc:
        client.list_vars(UPS)
    # The message carries the raw reply, so the empty line shows up between the two newlines.
    assert "\\n\\nEND LIST VAR ups" in str(exc.value)


def test_line_without_quoted_value_raises_pynuterror_naming_the_line():
    bad = "VAR %s battery.charge 100" % UPS
    client = make_client(list_vars_reply(bad + "\n"))
    with pytest.raises(PyNUTError) as exc:
        client.list_vars(UPS)
    assert repr(bad) in str(exc.value)


def test_line_truncated_mid_value_raises_pynuterror():
    """An opening quote with no closing quote is not a value."""
    client = make_client([BEGIN_VARS, 'VAR %s battery.charge "10' % UPS])
    with pytest.raises(PyNUTError) as exc:
        client.list_vars(UPS)
    assert "VAR" in str(exc.value)


def test_transport_eof_raises_pynuterror_naming_the_host():
    client = make_client([BEGIN_VARS, EOFError("peer closed")])
    with pytest.raises(PyNUTError) as exc:
        client.list_vars(UPS)
    assert "stub-host" in str(exc.value)
    assert "peer closed" in str(exc.value)


def test_transport_broken_pipe_raises_pynuterror():
    client = make_client([BrokenPipeError("gone")])
    with pytest.raises(PyNUTError) as exc:
        client.list_vars(UPS)
    assert "stub-host" in str(exc.value)


def test_transport_returning_none_raises_pynuterror():
    """No reply at all is an error, never a parsed None."""
    client = make_client([])
    client._srv_handler.read_until = lambda expected, timeout: None
    with pytest.raises(PyNUTError) as exc:
        client.list_vars(UPS)
    assert "stub-host" in str(exc.value)


def test_healthy_list_ups_returns_description_map():
    client = make_client(["BEGIN LIST UPS\n",
                          'UPS main "Rack UPS"\nUPS spare "2nd "\nEND LIST UPS\n'])
    assert client.list_ups() == {"main": "Rack UPS", "spare": '2nd'}


def test_list_ups_line_without_quoted_description_raises_pynuterror():
    bad = "UPS spare"
    client = make_client(["BEGIN LIST UPS\n", 'UPS main "Rack UPS"\n' + bad +
                          "\nEND LIST UPS\n"])
    with pytest.raises(PyNUTError) as exc:
        client.list_ups()
    assert repr(bad) in str(exc.value)


def test_malformed_reply_never_raises_a_builtin():
    """The parser's failure mode is PyNUTError only."""
    payloads = ["", "\n", "VAR %s battery.charge 100\n" % UPS,
                'VAR %s battery.charge "10\n' % UPS, "garbage\n"]
    for body in payloads:
        client = make_client(list_vars_reply(body))
        try:
            client.list_vars(UPS)
        except PyNUTError:
            continue
        except Exception as ex:      # noqa: BLE001 - the assertion is the point
            pytest.fail("%r raised %s: %s" % (body, type(ex).__name__, ex))
        pytest.fail("%r parsed without error" % body)
