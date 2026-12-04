"""The executions reader's script (``scripts/ibkr_paper_executions.py``) without the SDK: its one
config (the order session's private file, read with the read-only adapter's file-safety checks and
connection validation), every refusal before any connect with the loaders' own errors, its
arguments, its help, its row format, and who may import the reader. Runs with and without
``ibapi``. Invented data only; nothing here opens a socket or reads anything under ``~/.config``."""
from __future__ import annotations

import ast
import importlib.util
import os
import socket
import tomllib
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_ibkr_paper_orders_pure import PAPER, write_cfg

from tradingbot.ibkr import errors as E
from tradingbot.ibkr.config import validate_config
from tradingbot.ibkr_orders.config import load_order_config

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("ibkr_paper_executions_pure_load",
                                               ROOT / "scripts" / "ibkr_paper_executions.py")
script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(script)

CLIENT_ID = 23  # invented

# --- no test of the reader may reach the network ---------------------------------------------------
# The owner's paper TWS may be listening on the paper port of this machine. Every test of the
# reader's two modules runs with every socket connect, connectionless send and name lookup
# refused, whatever the code under test does (autouse; the SDK module uses the same block).
NETWORK_CALLS = (("socket.socket", "connect"), ("socket.socket", "connect_ex"),
                 ("socket.socket", "sendto"), ("socket", "create_connection"),
                 ("socket", "getaddrinfo"), ("socket", "gethostbyname"),
                 ("socket", "gethostbyname_ex"), ("socket", "gethostbyaddr"),
                 ("socket", "getnameinfo"))


def _refuse_network(*args, **kwargs):
    raise AssertionError("network access attempted in an offline test")


def _owner(where: str):
    return socket.socket if where == "socket.socket" else socket


def block_network(monkeypatch) -> None:
    for where, name in NETWORK_CALLS:
        monkeypatch.setattr(_owner(where), name, _refuse_network)


def assert_network_blocked() -> None:
    """Checks the block by identity only: nothing here calls a real network function."""
    for where, name in NETWORK_CALLS:
        assert getattr(_owner(where), name) is _refuse_network, f"{where}.{name} is not blocked"


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    block_network(monkeypatch)


def test_no_test_of_this_module_can_reach_the_network():
    assert set(NETWORK_CALLS) == {  # by value: dropping one is seen here
        ("socket.socket", "connect"), ("socket.socket", "connect_ex"),
        ("socket.socket", "sendto"), ("socket", "create_connection"), ("socket", "getaddrinfo"),
        ("socket", "gethostbyname"), ("socket", "gethostbyname_ex"), ("socket", "gethostbyaddr"),
        ("socket", "getnameinfo")}
    assert_network_blocked()  # identity first; the calls below only run once it holds
    with pytest.raises(AssertionError, match="network access attempted"):
        socket.create_connection(("127.0.0.1", 7497), timeout=0.01)
    with pytest.raises(AssertionError, match="network access attempted"):
        socket.getaddrinfo("localhost", 7497)


@pytest.fixture
def offline(monkeypatch):
    """No socket can connect (the block, again), and the connecting step must never be reached."""
    block_network(monkeypatch)
    reached = []
    monkeypatch.setattr(script, "read_executions", lambda *a, **k: reached.append(a) or 0)
    return reached


def _main(capsys, *argv):
    code = script.main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


# --- the one config: the order session's file, only its connection keys -------------------------
def test_the_connection_is_the_order_loaders_connection(tmp_path):
    path = write_cfg(tmp_path, client_id=CLIENT_ID)
    conn = script.order_connection(path)
    assert conn == load_order_config(path).connection  # every field, the client id included
    assert conn.client_id == CLIENT_ID and conn.account == PAPER and conn.mode == "paper"


def test_a_file_without_an_orders_entry_is_refused(tmp_path, offline, capsys):
    # the read-only paper.toml (every connection key, no order entry) cannot stand in for it
    path = write_cfg(tmp_path, client_id=CLIENT_ID, orders=None, state_dir=None)
    validate_config(tomllib.loads(path.read_text()))  # a valid read-only config, nothing more
    with pytest.raises(E.ConfigInvalid, match="no 'orders' entry"):
        script.order_connection(path)
    code, out, err = _main(capsys, "--order-config", str(path))
    assert code == 2 and offline == []
    assert "order config refused: ConfigInvalid" in err and out == ""


# Every connection rule, refused with the loader's own error before any connect. The order loader
# raises the same type for the same file.
CONNECTION_RULES = [
    ({"mode": "live"}, E.ModeNotPaper),
    ({"host": "10.0.0.5"}, E.NonLoopbackHost),
    ({"host": "localhost"}, E.NonLoopbackHost),
    ({"port": 7496}, E.PortNotAllowed),  # the live TWS port
    ({"port": 4001}, E.PortNotAllowed),  # the live Gateway port
    ({"account": "U9990002"}, E.NonPaperAccount),  # live-style
    ({"account": "not-an-account"}, E.ConfigInvalid),
    ({"client_id": 0}, E.ConfigInvalid),
    ({"client_id": 2**31}, E.ConfigInvalid),
    ({"read_only_check": "none"}, E.ConfigInvalid),
    ({"tws_os_user": None}, E.ConfigInvalid),  # a connection key missing
]


@pytest.mark.parametrize(("over", "error"), CONNECTION_RULES,
                         ids=[f"{next(iter(o))}={next(iter(o.values()))}"
                              for o, _ in CONNECTION_RULES])
def test_each_connection_rule_is_refused_with_the_loaders_own_error(tmp_path, offline, capsys,
                                                                    over, error):
    path = write_cfg(tmp_path, **{"client_id": CLIENT_ID, **over})
    with pytest.raises(error):
        load_order_config(path)
    with pytest.raises(error):
        script.order_connection(path)
    code, out, err = _main(capsys, "--order-config", str(path))
    assert code == 2 and offline == [] and out == ""
    assert f"order config refused: {error.__name__}" in err
    assert "U9990002" not in err and PAPER not in err  # masked in the refusal too


def test_the_file_safety_checks_apply(tmp_path, offline, capsys):
    path = write_cfg(tmp_path, client_id=CLIENT_ID)
    os.chmod(path, 0o644)
    code, _, err = _main(capsys, "--order-config", str(path))
    assert code == 2 and "ConfigPermissionsTooOpen" in err
    os.chmod(path, 0o600)
    link = tmp_path / "link.toml"
    link.symlink_to(path)
    code, _, err = _main(capsys, "--order-config", str(link))
    assert code == 2 and "ConfigIsSymlink" in err
    code, _, err = _main(capsys, "--order-config", str(tmp_path / "absent.toml"))
    assert code == 2 and "ConfigNotFound" in err
    assert offline == []


def test_only_connection_keys_are_used_no_order_value_is_read(tmp_path, offline, capsys):
    # an order entry naming no experiment, a state_dir that does not exist: the order loader
    # refuses both; neither bears on the read, and neither value appears anywhere
    path = write_cfg(tmp_path, client_id=CLIENT_ID, orders="zz-invented-experiment",
                     state_dir="/zz/invented/state")
    with pytest.raises(E.ConfigError):  # order-only checks: the order loader makes them
        load_order_config(path)
    conn = script.order_connection(path)
    assert conn.client_id == CLIENT_ID
    assert "zz-invented" not in repr(conn) and "zz/invented" not in repr(conn)
    code, out, err = _main(capsys, "--order-config", str(path))
    assert code == 0 and len(offline) == 1
    assert "zz-invented" not in out + err and "zz/invented" not in out + err


# --- the order config's key schema, pinned by value (fix-up item 5) -------------------------------
# Every key the order loader accepts, written out. The reader takes its connection from the order
# config with the order loader's own two functions (read_private_toml, then validate_config over
# the connection keys); that equals the loader's `connection` only while the loader derives the
# connection from those keys alone. A NEW KEY IN THE ORDER CONFIG (an override of any connection
# value, say) REQUIRES RE-CHECKING THE READER (scripts/ibkr_paper_executions.py, order_connection)
# BEFORE THIS SET IS CHANGED.
# Re-checked on main 44391b3 (#111 and its follow-ups, paper-portfolio-1): the loader's key set is
# UNCHANGED. A portfolio order config carries these same eleven keys, with orders =
# "paper-portfolio-1" (file "e" below); nothing was added, so nothing new reaches the reader, whose
# connection still comes from the eight connection keys alone. The only new value is the
# experiment's name, which the reader never reads.
CONNECTION_KEYS = frozenset({"mode", "host", "port", "client_id", "account", "tws_profile_ini",
                             "tws_os_user", "read_only_check"})
ORDER_CONFIG_KEYS = frozenset({"mode", "host", "port", "client_id", "account", "tws_profile_ini",
                               "tws_os_user", "read_only_check", "orders", "state_dir",
                               "stage3_entry_allowance_ticks"})


def test_the_order_config_key_schema_is_pinned_by_value(tmp_path):
    from tradingbot.ibkr.config import _KEYS
    from tradingbot.ibkr_orders.config import OPTIONAL_ORDER_KEYS, ORDER_KEYS

    assert _KEYS == CONNECTION_KEYS
    assert _KEYS | ORDER_KEYS | OPTIONAL_ORDER_KEYS == ORDER_CONFIG_KEYS
    # and as the loader behaves: a file with every key loads, and the set is closed
    path = write_cfg(tmp_path, client_id=CLIENT_ID, stage3_entry_allowance_ticks=2)
    assert set(tomllib.loads(path.read_text())) == ORDER_CONFIG_KEYS
    load_order_config(path)
    for extra in ("client_id_override", "connection_client_id", "api_client_id"):
        path = write_cfg(tmp_path, client_id=CLIENT_ID, stage3_entry_allowance_ticks=2,
                         **{extra: 99})
        with pytest.raises(E.ConfigInvalid, match="unknown"):
            load_order_config(path)


# Invented order configs: every connection key varied (mode and read_only_check have one legal
# value each), every order key carried (state_dir by write_cfg), every experiment named once.
ORDER_FILES = {
    "a": {"host": "127.0.0.1", "port": 7497, "client_id": 23, "account": "DU9990001",
          "tws_profile_ini": "/Users/someone/Jts/jts.ini", "tws_os_user": "someone",
          "orders": "paper-test-1", "stage3_entry_allowance_ticks": 0},
    "b": {"host": "::1", "port": 4002, "client_id": 1, "account": "DF1234",
          "tws_profile_ini": "/Users/other.user/Jts/jts.ini", "tws_os_user": "other.user",
          "orders": "paper-test-2", "stage3_entry_allowance_ticks": 5},
    # 2**31 - 2: the largest id the SDK sends, and the largest validate_config accepts
    # (MAX_CLIENT_ID). 2**31 - 1 is ibapi's UNSET_INTEGER, which the SDK leaves out of START_API
    # (TWS would see no client id); the shared validation refuses it (test_ibkr_client_id_bound.py).
    "c": {"host": "127.0.0.2", "port": 7497, "client_id": 2**31 - 2,
          "account": "DUX999999999999", "tws_profile_ini": "/opt/tws/jts.ini",
          "tws_os_user": "_tws", "orders": "paper-test-3", "stage3_entry_allowance_ticks": 3},
    "d": {"host": "127.0.0.1", "port": 4002, "client_id": 9001, "account": "D0000",
          "tws_profile_ini": "/Users/paperuser/Jts/jts.ini", "tws_os_user": "paperuser",
          "orders": "paper-runtime-1", "stage3_entry_allowance_ticks": 1},
    # the PORTFOLIO campaign's order config (invented): every key the loader accepts for it, named
    # (state_dir by write_cfg; mode and read_only_check have one legal value each)
    "e": {"host": "127.0.0.1", "port": 7497, "client_id": 4242, "account": "DU7770001",
          "tws_profile_ini": "/Users/portfolio.user/Jts/jts.ini", "tws_os_user": "portfolio.user",
          "orders": "paper-portfolio-1", "stage3_entry_allowance_ticks": 2},
}
PORTFOLIO_FILE = "e"


def test_the_invented_files_vary_every_connection_key_and_name_every_experiment():
    from tradingbot.ibkr_orders.caps import EXPERIMENTS

    for key in CONNECTION_KEYS - {"mode", "read_only_check"}:
        assert len({f[key] for f in ORDER_FILES.values()}) >= 2, key
    assert {f["orders"] for f in ORDER_FILES.values()} == set(EXPERIMENTS)
    assert len({f["stage3_entry_allowance_ticks"] for f in ORDER_FILES.values()}) >= 2


@pytest.mark.parametrize("name", sorted(ORDER_FILES))
def test_the_connection_equals_the_order_loaders_over_several_files(tmp_path, name):
    path = write_cfg(tmp_path, **ORDER_FILES[name])
    raw = tomllib.loads(path.read_text())
    assert set(raw) == ORDER_CONFIG_KEYS  # every order key carried
    loaded = load_order_config(path)
    conn = script.order_connection(path)
    assert conn == loaded.connection
    assert {k: getattr(conn, k) for k in CONNECTION_KEYS} == {k: raw[k] for k in CONNECTION_KEYS}


def test_the_portfolio_order_config_is_the_portfolio_experiment(tmp_path):
    path = write_cfg(tmp_path, **ORDER_FILES[PORTFOLIO_FILE])
    loaded = load_order_config(path)
    assert loaded.experiment.name == "paper-portfolio-1"
    assert loaded.experiment.portfolio is not None  # the portfolio's rules bind in that mode


def test_the_script_reads_the_portfolio_order_config(tmp_path, offline, capsys):
    # The script as built accepts the portfolio campaign's order config: the loader's file-safety
    # read, the orders entry present, the connection keys validated; nothing else is read.
    path = write_cfg(tmp_path, **ORDER_FILES[PORTFOLIO_FILE])
    conn = script.order_connection(path)
    assert conn == load_order_config(path).connection and conn.client_id == 4242
    code, out, err = _main(capsys, "--order-config", str(path))
    assert code == 0 and err == "" and len(offline) == 1
    assert offline[0][0] == conn  # read_executions(cfg, timeout) got exactly that connection
    assert "paper-portfolio-1" not in out + err  # the experiment's name is never read or printed


# --- arguments -----------------------------------------------------------------------------------
def test_the_order_config_option_is_required(offline, capsys):
    with pytest.raises(SystemExit) as ei:
        script.main([])
    assert ei.value.code == 2 and offline == []


@pytest.mark.parametrize("value", ["0", "-1", "121", "nan", "inf"])
def test_a_bad_timeout_is_refused(tmp_path, offline, capsys, value):
    path = write_cfg(tmp_path, client_id=CLIENT_ID)
    code, _, err = _main(capsys, "--order-config", str(path), "--timeout", value)
    assert code == 2 and "arguments refused" in err and offline == []


def test_a_timeout_that_is_not_a_number_is_refused(tmp_path, offline):
    path = write_cfg(tmp_path, client_id=CLIENT_ID)
    with pytest.raises(SystemExit) as ei:
        script.main(["--order-config", str(path), "--timeout", "soon"])
    assert ei.value.code == 2 and offline == []


def test_the_help_says_what_the_owner_does_and_the_usage_rule(capsys):
    with pytest.raises(SystemExit) as ei:
        script.main(["--help"])
    assert ei.value.code == 0
    text = " ".join(capsys.readouterr().out.split())
    for phrase in (
            "Part B1", "make one tiny manual trade in TWS",
            "with the service stopped",
            "Stop the service first: two clients cannot hold one client id",
            "only on a day with no campaign session",
            "Never start the service while this tool is connected",
            "fail on the duplicate client id", "error 326", "the service is running: stop it",
            "never retries with another id",
            '"Read-Only API" setting must be ON', "It writes NOTHING",
            "cannot place, cancel or modify an order", "Never a price",
            "Exit 0", "1: the connection", "2: bad arguments or a refused config",
            # fix-up item 4 (the review's sections 3, 5, 6 and 7)
            "client_id=0 and order_id=0 is what is EXPECTED",
            "not what is known: record whatever TWS shows",
            "THE PROOF'S CRITERION: both of your manual execution ids appear",
            "Compare it with the client id the service's paper mode uses",
            "reads correctly but proves the wrong thing",
            "IF YOUR MANUAL EXECUTIONS DO NOT APPEAR: stop.",
            "Do not change TWS's \"Master API client ID\" to make them appear",
            "the first-session package's decision, taken before the proof",
            "THE PROOF COUNTS ONLY UNDER THE CAMPAIGN'S OWN TWS SETTINGS",
            "Record the settings at the read: Read-Only API, the Master API client ID",
            "and the TWS version",
            "WHAT IT SHOWS: the request path", "It does not show live pushes",
            # decided (integration item D): the request path is what the proof needs
            "The request path is what the proof needs",
            "the settlement of a sale by hand relies on a restart of the",
            "service in the same session, which asks for the day's executions again",
            "an execution naming another account included",
            "poisons itself on such a row",
            "makes a foreign row impossible on a single-account login"):
        assert phrase in text, phrase
    for gone in ("must then be the order config's client id",  # the master id is not a remedy
                 "its executions show client_id=0 and order_id=0",  # expected, not known
                 "necessary but not sufficient",  # decided: the request path is what it needs
                 "the portfolio review decides which path matters"):
        assert gone not in text, gone


# --- the row format -------------------------------------------------------------------------------
def test_a_row_line_carries_exactly_the_seven_fields():
    row = SimpleNamespace(exec_id="0000aaaa.00000001.01.01", time="20261203 10:00:01 US/Eastern",
                          con_id=100000123, side="SLD", quantity=Decimal("2.0"), client_id=0,
                          order_id=0)
    assert script.format_row(4, row) == (
        'execution 4: exec_id=0000aaaa.00000001.01.01 time="20261203 10:00:01 US/Eastern" '
        "con_id=100000123 side=SLD quantity=2 client_id=0 order_id=0")
    bare = SimpleNamespace(exec_id="", time="", con_id=0, side="", quantity=None, client_id=0,
                           order_id=0)
    assert script.format_row(1, bare) == ('execution 1: exec_id=(none) time="" con_id=0 '
                                          "side=(none) quantity=absent client_id=0 order_id=0")


# --- who may import the reader -------------------------------------------------------------------
def _imports_of(tree: ast.AST) -> set[str]:
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
            names |= {f"{node.module}.{a.name}" for a in node.names}
    return names


def test_only_the_script_imports_the_executions_reader():
    importers = set()
    for base in (ROOT / "src", ROOT / "scripts"):
        for p in sorted(base.rglob("*.py")):
            if "tradingbot.ibkr.executions_read" in _imports_of(ast.parse(p.read_text())):
                importers.add(p.relative_to(ROOT).as_posix())
    assert importers == {"scripts/ibkr_paper_executions.py"}


def test_the_script_imports_no_order_package_and_no_other_session():
    names = _imports_of(ast.parse((ROOT / "scripts" / "ibkr_paper_executions.py").read_text()))
    assert not [n for n in names if n.startswith("tradingbot.ibkr_orders")]
    assert not [n for n in names if n.startswith(("tradingbot.runtime", "tradingbot.execution"))]
    assert "tradingbot.ibkr.session" not in names
