"""Funded lock census (SDK-free): live-style routes refused on main, reach-defining sets pinned."""
# THE FUNDED LOCK CENSUS. Tests only: nothing here enables, prepares or approves a funded (live)
# account. Every route by which a request could reach a funded account is driven with INVENTED
# live-style values (an account id not of the paper form, live ports, modes and environments
# named live or funded, a funded key) and must be refused by its own lock, named by its own code
# or message. A later change that edits this file changes what can be reached: it needs the
# product owner's review. The locks themselves: docs/IBKR_PAPER_ORDERS.md ("What is disabled by
# default"), docs/RISK_GATES.md (G9) and docs/RUNTIME.md ("Paper mode").
#
# This module (no broker SDK):
#   A. THE SETS THAT DEFINE REACH, pinned by value and, where the code could stop consulting the
#      constant, by behaviour: the paper ports (every port swept), the D prefix (every letter),
#      the loopback hosts, the profile's trading mode, the connection mode, the runtime modes,
#      the BrokerEnvironment members and their classification by G9, the trading and anchor
#      environments, the risk table's and the mapping anchor's literals, and the experiments'
#      names (a tripwire: a new experiment must extend this census for its routes).
#   B. ROUTES no existing test drives with a live-style value: the identity gate, the row check,
#      runtime modes named live or funded, a risk table naming LIVE or carrying a funded key, the
#      service locking itself out of a session that reports a live-style account (at the first
#      cycle, in a later one, after a reconnect), a live-style expected account per mode, and an
#      AST scan of where the connection and order configs are built. Two known gaps are recorded
#      as STRICT expected failures with their reasons (one here, one in the SDK module).
#   C. THE REFERENCE TABLE: locks already pinned by existing tests, listed by node id. It proves
#      that each named test still exists, not what it asserts: it never counts as a pin.
# The routes that need the broker SDK are in test_funded_lock_census_sdk.py. No broker, no
# network (every socket connect is refused), no private file: every config is under tmp_path.
from __future__ import annotations

import ast
import os
import pwd
import socket
import string
import typing
from pathlib import Path

import pytest
from _risk_fixture import INVENTED_RISK_TABLE
from runtime_harness import COMMENTARY, ENTRY, Runtime, post
from test_ibkr_paper_disabled_by_default import _runtime_raw
from test_ibkr_pure import GOOD
from test_risk_gates import baseline, etf

from tradingbot.execution import broker as XB
from tradingbot.execution.sim_broker import SimBroker
from tradingbot.ibkr import config as IC
from tradingbot.ibkr import errors as E
from tradingbot.ibkr.environment import confirm_paper_profile
from tradingbot.ibkr.identity import check_managed_accounts, check_row_account
from tradingbot.ibkr_orders.caps import EXPERIMENTS
from tradingbot.risk import gates as G
from tradingbot.risk.policy import RiskPolicy
from tradingbot.runtime import mapping as RM
from tradingbot.runtime import paper as RP
from tradingbot.runtime.app import build_service
from tradingbot.runtime.config import ACCEPTED_MODES, ConfigError, parse_config
from tradingbot.runtime.operator_apply import LOCKED_OUT, session_state

ROOT = Path(__file__).resolve().parents[1]
PAPER = GOOD["account"]  # the invented paper id of the pure adapter tests (D form)
LIVE_ID = "U9990002"  # invented, live-style: not of the paper form
SIMULATED_MODES = ("mock", "shadow")


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    # Every test of this module, whatever the product does: no socket can connect.
    def refuse(*args, **kwargs):
        raise AssertionError("network access attempted in an offline test")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)  # a name lookup is network too


# ============================================================ A. the sets that define reach
def test_the_paper_ports_are_exactly_7497_and_4002():
    # ibkr/config.py PAPER_PORTS: a live port added here would pass the connection config.
    assert IC.PAPER_PORTS == frozenset({7497, 4002})


@pytest.mark.parametrize("letter", list(string.ascii_uppercase))
def test_only_the_letter_d_opens_an_account_id(letter):
    # ibkr/config.py: the id pattern, then the D prefix. Every other first letter is refused with
    # its own type, so a prefix widened to any second letter fails here.
    for account in (f"{letter}9990001", f"{letter}U9990001"):
        if letter == "D":
            assert IC.validate_config({**GOOD, "account": account}).account == account
        else:
            with pytest.raises(E.NonPaperAccount):
                IC.validate_config({**GOOD, "account": account})


@pytest.mark.parametrize("mode", ["LIVE", "funded", "FUNDED", "Paper", "paper "])
def test_the_connection_mode_is_the_literal_paper(mode):
    # ibkr/config.py: mode must be the literal "paper" (the lower-case "live" is pinned by
    # tests/test_ibkr_pure.py::test_mode_must_be_paper).
    with pytest.raises(E.ModeNotPaper):
        IC.validate_config({**GOOD, "mode": mode})


def test_the_trading_environments_are_paper_and_live():
    # runtime/paper.py: every mode but paper refuses a broker that declares one of these.
    envs = RP._TRADING_ENVIRONMENTS
    assert len(envs) == 2
    assert set(envs) == {XB.BrokerEnvironment.PAPER, XB.BrokerEnvironment.LIVE}


def test_the_anchor_environments_are_sim_and_paper():
    # execution/broker.py and risk/gates.py: the only environments an anchored entry may reach.
    assert XB.ANCHOR_ENVIRONMENTS == frozenset({XB.BrokerEnvironment.SIM,
                                                XB.BrokerEnvironment.PAPER})
    assert G.ANCHOR_ENVIRONMENTS == frozenset({"SIM", "PAPER"})


def _literal_values(annotation) -> tuple:
    # list[Literal[...]] -> the literal's values; Literal[...] -> its values
    args = typing.get_args(annotation)
    if typing.get_origin(annotation) is list:
        return typing.get_args(args[0])
    return args


def test_the_risk_table_environments_literal_is_sim_and_paper():
    # risk/policy.py: G9's table names SIM and PAPER only; LIVE is not a value.
    annotation = RiskPolicy.model_fields["environments"].annotation
    assert set(_literal_values(annotation)) == {"SIM", "PAPER"}


def test_the_mapping_anchor_environment_literal_is_paper():
    # runtime/mapping.py: an anchor rule's environment has exactly one value.
    annotation = RM.EntryAnchorRules.model_fields["environment"].annotation
    assert typing.get_origin(annotation) is typing.Literal
    assert set(typing.get_args(annotation)) == {"PAPER"}


def test_the_runtime_modes_are_exactly_mock_shadow_and_paper():
    # runtime/config.py ACCEPTED_MODES, pinned here by value (also pinned by an existing test: a
    # change that edits that test in the same diff still fails here).
    assert set(ACCEPTED_MODES) == {"mock", "shadow", "paper"}
    assert len(ACCEPTED_MODES) == 3


def test_the_broker_environments_are_exactly_sim_paper_and_live():
    # execution/broker.py BrokerEnvironment, pinned by value; and every member that is not a
    # trading environment (refused outside paper mode, runtime/paper.py) is exactly SIM, so a new
    # member must be classified here before it can be declared.
    assert {e.value for e in XB.BrokerEnvironment} == {"SIM", "PAPER", "LIVE"}
    assert set(XB.BrokerEnvironment) - set(RP._TRADING_ENVIRONMENTS) == {XB.BrokerEnvironment.SIM}


# G9 with no [risk] table (risk/gates.py, docs/RISK_GATES.md "Disabled by default"): for each
# declaration, (an anchored entry passes G9, an explicit entry passes G9). None is a broker that
# declares nothing.
G9_BASELINE = {"SIM": (True, True), "PAPER": (True, True), "LIVE": (False, False),
               # THE KNOWN GAP, pinned as TODAY's behaviour: a broker that declares nothing may
               # still take an explicit entry (on main only the service's binding checks keep an
               # undeclared order-capable broker out). A funded mode must require a declaration
               # and make G9 an allow-list; that edit of this row is a TIGHTENING.
               None: (False, True)}


def _g9_passes(env, *, anchored: bool) -> bool:
    report = baseline(etf(units=1, anchored=anchored), env=env)
    return not any(r.gate == "G9" for r in report.failed)


def test_g9_without_a_table_classifies_every_declared_environment():
    # a new BrokerEnvironment member fails here until it is classified in G9_BASELINE
    assert {e.value for e in XB.BrokerEnvironment} | {None} == set(G9_BASELINE)
    for env, (anchored_ok, explicit_ok) in G9_BASELINE.items():
        assert _g9_passes(env, anchored=True) is anchored_ok, env
        assert _g9_passes(env, anchored=False) is explicit_ok, env


def test_an_anchored_entry_passes_g9_for_sim_and_paper_only():
    # risk/gates.py ANCHOR_ENVIRONMENTS by behaviour, whatever constant the code consults: every
    # declaration a broker could send through (and a few it cannot) is swept.
    swept = ["SIM", "PAPER", "LIVE", "FUNDED", "paper", "Paper", "", "UNDECLARED", None]
    assert {e for e in swept if _g9_passes(e, anchored=True)} == {"SIM", "PAPER"}


def test_only_ports_7497_and_4002_pass_the_connection_config():
    # ibkr/config.py by behaviour: every TCP port through the pure validator.
    accepted = set()
    for port in range(1, 65536):
        try:
            IC.validate_config({**GOOD, "port": port})
        except E.PortNotAllowed:
            continue
        accepted.add(port)
    assert accepted == {7497, 4002}


def test_only_loopback_ip_literals_pass_the_connection_config():
    # ibkr/config.py by behaviour: a sweep of first octets and IPv6 forms; names never pass.
    hosts = [f"{a}.0.0.1" for a in range(256)] + [
        "127.255.255.254", "::1", "::", "::2", "fe80::1", "localhost", "0.0.0.0", "tws.invalid"]
    accepted = set()
    for host in hosts:
        try:
            IC.validate_config({**GOOD, "host": host})
        except E.NonLoopbackHost:
            continue
        accepted.add(host)
    assert accepted == {"127.0.0.1", "127.255.255.254", "::1"}


def test_only_trading_mode_p_passes_the_profile_check(tmp_path):
    # ibkr/environment.py confirm_paper_profile by behaviour: every one-character value and a few
    # words in the profile's [Logon] tradingMode; only "p" passes (a live profile says "l").
    me = pwd.getpwuid(os.getuid()).pw_name
    ini = tmp_path / "jts.ini"
    accepted = set()
    for value in [*string.ascii_letters, *string.digits, "paper", "live", "pp", "P "]:
        ini.write_text(f"[Logon]\ntradingMode={value}\n", encoding="utf-8")
        try:
            confirm_paper_profile(str(ini), me)
        except E.PaperModeNotConfirmed:
            continue
        accepted.add(value)
    assert accepted == {"p"}


def test_the_experiments_are_exactly_the_four_on_main():
    # ibkr_orders/caps.py EXPERIMENTS and the runtime's one experiment, pinned here by value. A
    # TRIPWIRE as well: the pull request that adds an experiment (the paper portfolio session, or
    # any later one) fails here and must extend this census for its routes.
    assert set(EXPERIMENTS) == {"paper-test-1", "paper-test-2", "paper-test-3",
                                "paper-runtime-1"}
    assert RP.EXPERIMENT_NAME == "paper-runtime-1"


# ============================================================ B. routes with live-style values
@pytest.mark.parametrize(("raw", "reason"), [
    (LIVE_ID, "MISMATCH"), (f"{PAPER},{LIVE_ID}", "MULTIPLE"), (f"{LIVE_ID},{PAPER}", "MULTIPLE"),
    (f"{LIVE_ID},", "MISMATCH")])
def test_a_live_login_fails_the_identity_gate(raw, reason):
    # ibkr/identity.py: a live login reports a live-style id; the gate refuses it with its reason
    # and never echoes it.
    with pytest.raises(E.AccountIdentityError) as ei:
        check_managed_accounts(raw, PAPER)
    assert ei.value.reason == reason
    assert LIVE_ID not in str(ei.value)


def test_the_row_check_refuses_a_live_style_account():
    # ibkr/identity.py check_row_account, the pure function only: the paper id passes, a
    # live-style id is FOREIGN_ROW. The callbacks that call it are driven through the real decoder
    # in test_funded_lock_census_sdk.py.
    check_row_account(PAPER, PAPER, "execDetails")
    with pytest.raises(E.AccountIdentityError) as ei:
        check_row_account(LIVE_ID, PAPER, "execDetails")
    assert ei.value.reason == "FOREIGN_ROW"


@pytest.mark.parametrize("mode", ["LIVE", "funded", "FUNDED", "shadow-live"])
def test_the_runtime_refuses_a_live_or_funded_mode(tmp_path, mode):
    # runtime/config.py ACCEPTED_MODES (the lower-case "live" is pinned by the existing
    # test_the_runtime_accepts_its_simulated_modes_and_paper_only, listed in section C).
    raw = _runtime_raw(tmp_path, "mock")
    raw["mode"] = mode
    with pytest.raises(ConfigError, match="is not accepted by this build"):
        parse_config(raw, base=tmp_path)


@pytest.mark.parametrize("mode", SIMULATED_MODES)
@pytest.mark.parametrize(("key", "value", "where"), [
    # the funded validator's own refusal: a model-level error, rendered at "risk"
    ("funded_authorization", True, "risk (value_error)"),
    # the environments literal
    ("environments", ["SIM", "LIVE"], "environments.1 (literal_error)"),
    ("environments", ["LIVE"], "environments.0 (literal_error)"),
    # the contrast: the strict model's unknown-key refusal renders the key itself; it is what a
    # funded key would meet if its own validator were removed
    ("census_unknown_key", True, "census_unknown_key (extra_forbidden)"),
])
def test_each_risk_table_refusal_is_its_own_rule(tmp_path, mode, key, value, where):
    # risk/policy.py through runtime/config.py: the control table parses; the same table with a
    # funded key, a LIVE environment or an unknown key refuses the whole runtime config, each
    # with its own full message (field paths only), compared whole: no prefix match.
    raw = _runtime_raw(tmp_path, mode)
    raw["risk"] = dict(INVENTED_RISK_TABLE)
    assert parse_config(raw, base=tmp_path).policy.risk is not None  # the control
    raw = _runtime_raw(tmp_path, mode)
    raw["risk"] = {**INVENTED_RISK_TABLE, key: value}
    with pytest.raises(ConfigError) as ei:
        parse_config(raw, base=tmp_path)
    assert str(ei.value) == f"invalid [risk] table: 1 error(s) at {where}"


def _runtime_with_entry(folder: Path) -> Runtime:
    return Runtime(folder, [post("census-1", 0, ENTRY)])


def test_without_another_account_the_same_entry_is_sent(tmp_path):
    # The control of the next test: the invented entry reaches the simulated broker.
    rt = _runtime_with_entry(tmp_path)
    rt.run(6)
    assert rt.broker.submit_calls >= 1
    assert session_state(rt.store)["state"] != LOCKED_OUT
    rt.service.close()


def test_the_service_locks_itself_out_of_a_session_reporting_a_live_account(tmp_path):
    # runtime/service.py _identity_problem: a session whose identity names another account than
    # execution.expected_account locks the service out (ACCOUNT_MISMATCH) before any order.
    rt = _runtime_with_entry(tmp_path)
    real = rt.broker.session_identity
    rt.broker.session_identity = lambda: {**real(), "account": LIVE_ID}
    rt.run(6)
    state = session_state(rt.store)
    assert state["state"] == LOCKED_OUT and state["reason"] == "ACCOUNT_MISMATCH"
    assert rt.broker.submit_calls == 0
    assert rt.store.get("broker_identity") is None  # never accepted
    rt.service.close()


@pytest.mark.parametrize("how", ["control", "later_cycle", "reconnect"])
def test_a_later_identity_naming_a_live_account_locks_the_service_out(tmp_path, how):
    # runtime/service.py _probe_broker and _identity_problem: the identity is read every cycle,
    # and again after a reconnect. A session accepted at the first cycle that later reports a
    # live-style account (in a later cycle, or after the broker reconnected) locks the service
    # out with ACCOUNT_MISMATCH, and the entry posted afterwards is never sent. The control: the
    # same timeline, no change, the entry is sent.
    # the replay releases its first post at once and the rest at their recorded spacing: an
    # invented commentary first, the entry 30 s later (after the change below)
    rt = Runtime(tmp_path, [post("census-0", 0, COMMENTARY), post("census-2", 30, ENTRY)])
    rt.step()
    assert rt.broker.submit_calls == 0
    accepted = rt.store.get("broker_identity")
    assert accepted is not None and session_state(rt.store)["state"] != LOCKED_OUT
    checks = rt.broker.identity_checks  # counted by the simulated broker's reconnect only
    if how == "later_cycle":  # the same session starts reporting another account
        real = rt.broker.session_identity
        rt.broker.session_identity = lambda: {**real(), "account": LIVE_ID}
    elif how == "reconnect":  # the session drops and comes back under another account
        rt.broker.next_session_account = LIVE_ID
        rt.broker.disconnect()
    rt.step()  # the cycle that first sees the change (and, for "reconnect", reconnects)
    first = session_state(rt.store)
    # the lockout comes IN THAT CYCLE, not one later (the identity is read every cycle, so a
    # check skipped only after a reconnect would otherwise be caught one cycle late and hidden)
    if how == "control":
        assert first["state"] != LOCKED_OUT
    else:
        assert first["state"] == LOCKED_OUT and first["reason"] == "ACCOUNT_MISMATCH"
    rt.run(9)
    reconnects = [e for e in rt.store.events() if e["event"] == "BROKER_RECONNECT_ATTEMPT"]
    if how == "reconnect":  # the service DID reconnect, and the session it got back is live-style
        assert reconnects and rt.broker.identity_checks == checks + 1
        assert rt.broker.connected() and rt.broker.account_id() == LIVE_ID
    else:  # no reconnect in the other two cases
        assert not reconnects and rt.broker.identity_checks == checks
    state = session_state(rt.store)
    if how == "control":
        assert state["state"] != LOCKED_OUT and rt.broker.submit_calls >= 1
    else:
        assert state["state"] == LOCKED_OUT and state["reason"] == "ACCOUNT_MISMATCH"
        assert rt.broker.submit_calls == 0
        assert rt.store.get("broker_identity") == accepted  # the live identity never accepted
    rt.service.close()


# execution.expected_account (runtime/config.py ExecutionSettings: any non-empty text) per mode.
def test_a_live_style_expected_account_in_mock_mode_reaches_only_the_simulated_broker(tmp_path):
    # The SAFETY PROPERTY, not today's permissiveness: with a live-style expected account (and
    # the simulated account of the same name) mock mode either refuses the config, or runs on the
    # simulated broker, which declares SIM. On main it runs: a name, not an account. A later
    # change that refuses live-form ids in every mode still passes here.
    raw = _runtime_raw(tmp_path, "mock")
    raw["execution"]["expected_account"] = LIVE_ID
    raw["mock"] = {"account": LIVE_ID}
    (tmp_path / "posts.jsonl").write_text("", encoding="utf-8")
    try:
        config = parse_config(raw, base=tmp_path)
    except ConfigError:
        return  # refused where the value enters: safe
    service = build_service(config)
    try:
        assert type(service.broker) is SimBroker
        assert XB.broker_environment(service.broker) is XB.BrokerEnvironment.SIM
    finally:
        service.close()


@pytest.mark.parametrize(("shadow_account", "message"), [
    (None, "execution.expected_account must be the simulated shadow account"),
    (LIVE_ID, "shadow.account: String should match pattern"),
])
def test_a_live_style_expected_account_is_refused_in_shadow_mode(tmp_path, shadow_account,
                                                                  message):
    # runtime/config.py: shadow mode's expected account must be the simulated shadow account,
    # whose own pattern is SIM-...; a live-style value is refused either way.
    raw = _runtime_raw(tmp_path, "shadow")
    raw["execution"]["expected_account"] = LIVE_ID
    if shadow_account is not None:
        raw["shadow"]["account"] = shadow_account
    with pytest.raises(ConfigError) as ei:
        parse_config(raw, base=tmp_path)
    assert message in str(ei.value)


def _paper_raw(tmp_path: Path, expected_account: str) -> dict:
    raw = _runtime_raw(tmp_path, "mock")
    raw["mode"] = "paper"
    raw["paper"] = {"order_config": "orders.toml"}
    raw["execution"]["expected_account"] = expected_account
    return raw


def test_paper_mode_parses_with_a_paper_form_expected_account(tmp_path):
    # the control of the expected failure below: the same config, a paper-form value
    assert parse_config(_paper_raw(tmp_path, PAPER), base=tmp_path).mode == "paper"


@pytest.mark.xfail(strict=True, raises=pytest.fail.Exception, reason=(
    "KNOWN, not fixed in this test-only change: paper mode accepts an expected account that is "
    "not of the paper form. The form is checked where the value is compared (the core and the "
    "service refuse every order and lock out), not where it enters. A fix makes this pass, and "
    "the strict marker then fails until it is removed."))
def test_paper_mode_refuses_an_expected_account_not_of_the_paper_form(tmp_path):
    with pytest.raises(ConfigError):
        parse_config(_paper_raw(tmp_path, LIVE_ID), base=tmp_path)


# Where the connection and order configs are constructed (the in-process route around the
# loaders): under src/, only by their own validators.
CONSTRUCTORS = {"PaperConnectionConfig": {("tradingbot/ibkr/config.py", "validate_config")},
                "PaperOrderConfig": {("tradingbot/ibkr_orders/config.py",
                                      "_validate_order_config")}}


def _calls_by_function(tree: ast.AST, names: set[str]) -> set[tuple[str, str]]:
    found = set()

    def visit(node, where):
        for child in ast.iter_child_nodes(node):
            inner = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                else where
            if isinstance(child, ast.Call):
                f = child.func
                name = f.id if isinstance(f, ast.Name) else getattr(f, "attr", None)
                if name in names:
                    found.add((name, inner))
            visit(child, inner)

    visit(tree, "<module>")
    return found


def test_the_connection_and_order_configs_are_built_only_by_their_validators():
    # An AST scan of every module under src/: a direct construction anywhere else fails here.
    # It sees constructor calls (by name or attribute); it cannot see a copy made another way.
    src = ROOT / "src"
    seen = {name: set() for name in CONSTRUCTORS}
    for path in sorted(src.rglob("*.py")):
        rel = path.relative_to(src).as_posix()
        for name, where in _calls_by_function(ast.parse(path.read_text(encoding="utf-8")),
                                              set(CONSTRUCTORS)):
            seen[name].add((rel, where))
    assert seen == CONSTRUCTORS


# ============================================================ C. locks already pinned elsewhere
# lock (as it exists on this tree) -> the existing tests that pin it, by module. The census's own
# tests for each lock are in sections A and B above and in the SDK module.
EXISTING = {
    "runtime-modes": {
        "test_ibkr_paper_disabled_by_default.py": (
            "test_the_runtime_accepts_its_simulated_modes_and_paper_only",
            "test_the_runtime_config_has_no_key_that_selects_another_broker",
        ),
    },
    "paper-tables": {
        "test_r2p_locks.py": (
            "test_the_paper_config_is_its_table_and_a_replay_file",
            "test_no_other_mode_takes_a_paper_table",
        ),
        "test_r2p_provenance.py": (
            "test_a_paper_config_with_compression_is_refused_with_its_own_code",
        ),
    },
    "file-safety": {
        "test_ibkr_paper_orders_pure.py": (
            "test_order_config_file_safety_is_the_read_only_one",
        ),
    },
    "connection-config": {
        "test_ibkr_pure.py": (
            "test_live_style_accounts_rejected_without_leaking",
            "test_only_paper_ports_allowed",
            "test_mode_must_be_paper",
            "test_non_loopback_host_rejected",
        ),
        "test_ibkr_paper_orders_pure.py": (
            "test_live_ports_refused_in_order_mode",
            "test_non_paper_accounts_refused_in_order_mode",
        ),
        "test_ibkr_paper_disabled_by_default.py": (
            "test_only_a_paper_account_id_can_be_configured",
        ),
    },
    "experiment-registry": {
        "test_ibkr_paper_orders_pure.py": (
            "test_paper_test_1_caps_are_the_specified_constants",
            "test_unknown_experiment_refused",
            "test_no_environment_override_or_forbidden_call_in_order_package",
        ),
        "test_ibkr_paper_disabled_by_default.py": (
            "test_no_orders_entry_no_state_dir_or_no_journal_means_no_order_capability",
        ),
    },
    "runtime-experiment": {
        "test_r2p_locks.py": (
            "test_the_assembly_refuses_an_order_config_naming_another_experiment",
            "test_the_binding_serves_paper_runtime_1_only",
        ),
    },
    "build-record": {
        "test_r2p_build_record.py": (
            "test_paper_mode_is_refused_without_this_experiments_record_before_any_session",
            "test_a_paper_test_3_record_of_the_same_commit_does_not_serve",
            "test_every_paper_start_runs_the_check_for_paper_runtime_1",
        ),
    },
    "session-constructor": {
        "test_ibkr_paper_orders_sdk.py": (
            "test_order_session_needs_a_loaded_order_config",
        ),
        "test_ibkr_paper_orders_pure.py": (
            "test_the_order_session_constructor_takes_only_the_config_and_timeouts",
        ),
    },
    "journal-header": {
        "test_ibkr_paper_orders_pure.py": (
            "test_a_header_for_another_account_or_caps_refuses",
        ),
    },
    "preflight": {
        "test_ibkr_environment.py": (
            "test_live_mode_is_named",
            "test_paper_profile_refusals_do_not_echo_file",
            "test_two_users_on_the_port_is_refused",
        ),
        "test_ibkr_paper_orders_sdk.py": (
            "test_the_production_constructor_always_runs_the_local_checks",
        ),
    },
    "identity-gate": {
        "test_ibkr_pure.py": (
            "test_identity_gate_rejects",
        ),
        "test_ibkr_session_sdk.py": (
            "test_any_bad_managed_accounts_fails_gate_permanently",
            "test_bad_managed_accounts_after_ready_poisons",
        ),
        "test_ibkr_paper_orders_sdk.py": (
            "test_the_broker_account_list_must_be_exactly_the_paper_account",
        ),
    },
    "order-mode-setting-read": {
        "test_ibkr_paper_orders_sdk.py": (
            "test_order_mode_refuses_unless_read_only_is_explicitly_off",
        ),
    },
    "service-binding-checks": {
        "test_r2p_locks.py": (
            "test_every_other_mode_refuses_an_order_capable_or_trading_broker",
            "test_paper_mode_rechecks_the_binding_it_is_given",
            "test_paper_mode_runs_only_the_experiment_binding_from_a_replay_file",
        ),
    },
    "committed-mapping": {
        "test_r2p_locks.py": (
            "test_the_committed_paper_mapping_is_pinned_by_content",
            "test_one_byte_changed_and_the_paper_mapping_is_refused",
        ),
        "test_entry_rule_paper_only.py": (
            "test_the_mapping_file_accepts_only_paper",
        ),
    },
    "account-identity-service-core": {
        "test_execution_coordinator.py": (
            "test_account_mismatch_is_refused",
        ),
        "test_operations_controls.py": (
            "test_clearing_a_lockout_needs_the_accepted_session_identity_too",
        ),
        "test_r2p_lockout.py": (
            "test_under_a_lockout_only_reads_and_the_cancels_of_watch_reach_the_broker",
        ),
    },
    "risk-gate-g9": {
        "test_risk_gates.py": (
            "test_baseline_environment_is_todays_rule",
            "test_g9_environment_under_a_table",
            "test_an_invalid_value_refuses_and_names_no_value",
        ),
        "test_risk_gates_wiring.py": (
            "test_baseline_refuses_any_entry_to_a_broker_declaring_live",
        ),
    },
    "anchored-entry-paper-only": {
        "test_entry_rule_paper_only.py": (
            "test_the_environment_is_a_closed_declaration",
            "test_an_anchored_entry_never_reaches_a_live_or_undeclared_broker",
            "test_the_shipped_bond_etf_never_reaches_a_broker_declaring_live",
        ),
    },
    "guard": {
        "test_ibkr_paper_orders_pure.py": (
            "test_wrong_symbol_contract_id_account_sec_type_currency_refused",
        ),
    },
    "wire": {
        "test_ibkr_paper_orders_sdk.py": (
            "test_direct_sends_without_a_guard_permit_never_reach_the_wire",
        ),
        "test_ibkr_paper_test_3_sdk.py": (
            "test_the_wire_refuses_what_the_guard_would",
        ),
    },
    "order-mode-allow-list": {
        "test_ibkr_order_mode_allowlist_sdk.py": (
            "test_order_mode_set_is_exactly_what_it_was_on_main",
            "test_order_mode_client_methods_are_exactly_what_they_were_on_main",
        ),
        "test_ibkr_paper_orders_sdk.py": (
            "test_order_mode_allowlist_is_exactly_the_read_set_plus_six_ids",
        ),
        "test_ibkr_paper_disabled_by_default.py": (
            "test_read_only_allowlist_is_exactly_the_reviewed_read_set",
        ),
    },
    "foreign-rows": {
        "test_ibkr_pure.py": (
            "test_foreign_row_rejected",
        ),
        "test_ibkr_paper_orders_sdk.py": (
            "test_foreign_account_callback_poisons_the_session",
        ),
    },
    "import-boundary": {
        "test_ibkr_paper_disabled_by_default.py": (
            "test_only_the_order_package_its_two_scripts_and_the_runtime_paper_module_import_it",
            "test_runtime_execution_core_and_read_only_adapter_do_not_load_the_order_package",
            "test_no_shipped_non_test_file_names_the_order_package_dynamically",
        ),
    },
}


def _module_test_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}


def test_each_referenced_test_name_still_exists_in_its_module():
    # A rename or a deletion of a referenced test fails here, naming its lock and node id. This
    # proves that a module-level test function of that name exists, NOT what it asserts, nor that
    # it runs (a skip, an xfail or a weakened body is invisible here): it is never a pin.
    missing = []
    for lock, files in EXISTING.items():
        assert files and all(files.values()), lock
        for rel, names in files.items():
            path = ROOT / "tests" / rel
            present = _module_test_names(path) if path.is_file() else set()
            missing += [(lock, f"tests/{rel}::{n}") for n in names if n not in present]
    assert missing == []
