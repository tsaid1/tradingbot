"""SHARED (A9; the reviews of 6c6dcdf and 2fece86): IN A DELIVERY SESSION (paper mode on the
collector's delivery file, where every post of the publisher arrives) each refused exit or
amendment is classified once, when it is first seen, from the ledger at that moment: one of a
family the ledger holds keeps today's key and schedule under its own title, "HELD FAMILY: exit or
amendment of <family> (you hold <contract>) not executed", fixed from then on; one of a family it
does not hold is told ONCE (``EXIT_REFUSED_NOT_HELD``) and never re-sent. Every other session is
byte for byte as before: mock, shadow and paper mode on the owner's own ``posts`` format give the
same notifications, alerts, signals, actions and journal with the line as without it (the seam:
``RuntimeService._delivery_session`` answering False, the code before the line). Invented posts
only; no socket."""
from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from runtime_harness import CLOSE, ENTRY, RAISE_STOP, Runtime, post

from tradingbot.runtime import notify as N
from tradingbot.runtime import service as S

GENERIC = "Exit or amendment not executed"
REDUCE_TEXT = "Selling half of our $SPX long here."  # the shipped interpreter: REDUCE of half
NOT_HELD_TEXTS = ("Closing our $TLT long.", "Closing our $GLD long.",
                  "Raising our $TLT stop to 87.90.")  # families the paper mapping never holds


def _without_the_line(m) -> None:
    m.setattr(S.RuntimeService, "_delivery_session", property(lambda self: False))


def test_mock_mode_is_the_same_with_the_line(tmp_path, monkeypatch):
    """Mock mode: an entry, a stop move, an unverified close of the HELD position (blocked: a
    refused exit, alerted), the close, the HALT."""

    def lifecycle(folder, line: bool) -> dict:
        with monkeypatch.context() as m:
            if not line:
                _without_the_line(m)
            posts = [post("9101", 0, ENTRY), post("9102", 30, RAISE_STOP),
                     post("9103", 60, CLOSE, verified=False), post("9104", 90, CLOSE)]
            folder.mkdir()
            rt = Runtime(folder, posts)
            try:
                rt.run(40)
                rt.halt()
                rt.run(3)
                result = {"sent": list(rt.notifier.sent),
                          "alerts": [(a["key"], a["kind"], a["detail"], a["opened_at"],
                                      a["resolved_at"], a["notified"]) for a in rt.store.alerts()],
                          "signals": [{k: v for k, v in s.items() if k != "seq"}
                                      for s in rt.signals()],
                          "actions": [{k: v for k, v in a.items() if k != "seq"}
                                      for a in rt.actions()],
                          "events": [(e["event"], e["detail"]) for e in rt.store.events()
                                     if e["event"] != "SERVICE_START"]}
                return json.loads(json.dumps(result).replace(str(folder), "<the run's folder>"))
            finally:
                rt.service.close()

    before = lifecycle(tmp_path / "before", line=False)
    after = lifecycle(tmp_path / "after", line=True)
    refused = [t for k, t, _ in after["sent"] if k == N.EXIT_REFUSED]
    assert refused and set(refused) == {GENERIC}  # a refused exit of a held position, as before
    assert after == before


def test_shadow_mode_is_the_same_with_the_line(tmp_path, monkeypatch):
    """Shadow mode on the fake read-only session: the same lifecycle at simulated fills."""
    pytest.importorskip("ibapi")
    import socket

    import ibapi.client
    from _ibkr_fake_tws import FakeTws
    from test_shadow_mode_sdk import EXPLICIT, Mono, Shadow

    from tradingbot.ibkr import session as session_mod

    def lifecycle(folder, line: bool) -> dict:
        with monkeypatch.context() as m:
            for name in ("connect", "connect_ex"):
                m.setattr(socket.socket, name, lambda *a, **k: pytest.fail("network"))
            m.setattr(socket, "create_connection", lambda *a, **k: pytest.fail("network"))
            server = FakeTws()
            server.server_version = 226
            m.setattr(ibapi.client, "Connection", server.connection_factory)
            mono = Mono()
            m.setattr(session_mod, "_side_clock", mono)
            if not line:
                _without_the_line(m)
            folder.mkdir()
            sh = Shadow(folder, server, mono, [post("1", 0, EXPLICIT), post("2", 30, RAISE_STOP),
                                               post("3", 60, CLOSE, verified=False),
                                               post("4", 90, CLOSE)])
            try:
                moves = iter(range(100000))
                for _ in range(110):  # the posts released at 0, 30, 60 and 90 s
                    i = next(moves) % 2  # real changes on both sides, as the shadow tests do
                    sh.live(88.40, 88.42 + i / 100)
                    sh.live(88.40 - i / 100, 88.42)
                    sh.step()
                store = sh.service.store
                result = {"sent": list(sh.notifier.sent),
                          "alerts": [(a["key"], a["kind"], a["detail"], a["opened_at"],
                                      a["resolved_at"], a["notified"]) for a in store.alerts()],
                          "signals": [{k: v for k, v in s.items() if k != "seq"}
                                      for s in store.signals()],
                          "actions": [{k: v for k, v in a.items() if k != "seq"}
                                      for a in store.signal_actions()],
                          "positions": [(p.idea_id, str(p.quantity), p.contract_key)
                                        for p in sh.service.coordinator.ledger()]}
            finally:
                sh.close()
            return json.loads(json.dumps(result, default=str).replace(str(folder), "<folder>"))

    before = lifecycle(tmp_path / "before", line=False)
    after = lifecycle(tmp_path / "after", line=True)
    refused = [t for k, t, _ in after["sent"] if k == N.EXIT_REFUSED]
    statuses = [(a["action"], a["status"], a["reasons"]) for a in after["actions"]]
    assert refused and set(refused) == {GENERIC}, statuses  # the held position's unverified close
    assert [s for a, s, _ in statuses if a == "OPEN"] == ["EXECUTED"]
    assert after == before


def _paper_lifecycle(run, *, realert: float | None = None) -> None:
    """Paper mode: an exit refused while flat, the share opened, a refused reduction of it, three
    refused exits of families not held, the HALT; then five minutes of cycles."""
    from r2p_harness import CLOSE_TEXT, ENTRY_TEXT

    if realert is not None:
        run.service.alerter.realert_seconds = realert
    run.cycle()
    run.advance(1)
    run.post(CLOSE_TEXT)  # nothing held yet
    run.cycle()
    run.cycles(1)
    run.post(ENTRY_TEXT)
    run.cycle()
    run.cycles(2)
    assert run.ledger() == [1], run.explain()
    for text in (REDUCE_TEXT, *NOT_HELD_TEXTS):
        run.post(text)
        run.cycle()
        run.cycles(1)


def test_paper_mode_on_the_posts_format_is_the_same_with_the_line(tmp_path, monkeypatch):
    """Paper mode on the owner's own replay file (the format of his first campaign): the same
    notifications (kinds, titles, messages), alerts, decisions and frames with the line as
    without it, refusals of the held family and of families not held included."""
    pytest.importorskip("ibapi")
    from r2p_harness import PaperRun

    def lifecycle(folder, line: bool) -> dict:
        with monkeypatch.context() as m:
            if not line:
                _without_the_line(m)
            with PaperRun(folder) as run:
                assert run.config.source.format == "posts"
                _paper_lifecycle(run)
                run.cycles(3, every=3600.0)  # re-sent on the default schedule
                result = {"sent": list(run.notifier.sent),
                          "alerts": [(a["key"], a["kind"], a["detail"], a["resolved_at"] is None,
                                      a["notified"]) for a in run.service.store.alerts()],
                          "decisions": [(d["action"], d["status"], d["reasons"])
                                        for d in run.decisions()],
                          "frames": len(run.frames()), "ledger": run.ledger()}
                return json.loads(json.dumps(result).replace(str(folder), "<folder>"))

    before = lifecycle(tmp_path / "before", line=False)
    after = lifecycle(tmp_path / "after", line=True)
    refused = [t for k, t, _ in after["sent"] if k == N.EXIT_REFUSED]
    assert len({k for k, *_ in after["alerts"] if k.startswith("EXIT_REFUSED:")}) == 5
    assert set(refused) == {GENERIC, f"Still open: {GENERIC}"}
    assert N.EXIT_REFUSED_NOT_HELD not in [k for k, _, _ in after["sent"]]
    assert after == before


@pytest.mark.parametrize("session", ["paper-portfolio-1 on posts",
                                     "paper-runtime-1 on operator lines"])
def test_the_portfolio_and_the_operator_sessions_are_the_same_with_the_line(tmp_path,
                                                                             monkeypatch, session):
    """On the new main (brief DLV5, E): the paper portfolio's session and an operator session, on
    the posts format, give the same notifications, alerts, decisions, journal events (and the
    portfolio's campaign journal, or the frames sent) with the line as without it, their refused
    exits included (step 5 reached: exits refused while flat, of families not held, and of the
    held share). The sessions are tests/test_dlv_one_input.py's (the portfolio's measured times
    masked there: two runs of the same code differ in them)."""
    pytest.importorskip("ibapi")
    from test_dlv_one_input import SESSIONS

    with monkeypatch.context() as m:
        _without_the_line(m)
        before = SESSIONS[session](tmp_path / "before")
    after = SESSIONS[session](tmp_path / "after")
    assert {a[0] for a in after["alerts"] if a[0].startswith("EXIT_REFUSED:")}  # step 5 reached
    assert N.EXIT_REFUSED_NOT_HELD not in [k for k, _, _ in after["sent"]]
    assert {t for k, t, _ in after["sent"] if k == N.EXIT_REFUSED} \
        == {GENERIC, f"Still open: {GENERIC}"}
    assert after == before


def _delivery(tmp_path, *, line: bool = True, realert: float | None = None, monkeypatch=None):
    """A paper run on the collector's delivery file whose posts the test appends as the
    collector would (the ``run.post`` of the harness writes them as delivery lines)."""
    from dlv_handoff import Handoff, event_line, post_line, snowflake
    from r2p_harness import PaperRun

    handoff = Handoff(tmp_path / "collector")
    handoff.append(event_line("START_POINT", at="x", mode="WINDOW_START", since_id_set=False),
                   event_line("START", at="2026-12-16T14:59:00Z", test=False))
    run = PaperRun(tmp_path / "runtime", source=handoff.source_table())
    count = iter(range(1, 1000))

    def deliver(text: str, *, age: float = 1.0) -> str:
        now = run.clock()
        published = now - timedelta(seconds=age)
        line_ = post_line(snowflake(published, next(count)), published, now, text=text)
        handoff.append(line_)
        run.delivered()
        return line_["post_id"]

    run.post = lambda text, *, age=1.0: deliver(text, age=age)  # the delivery file, not posts
    if realert is not None:
        run.service.alerter.realert_seconds = realert
    return handoff, run


def _sent(run, kind: str) -> list[str]:
    return [t for k, t, _ in run.notifier.sent if k == kind]


def test_a_delivery_session_tells_refused_exits_of_families_not_held_once(tmp_path,
                                                                          monkeypatch):
    """THE FLOOD (the review of 2fece86, section 3), at the runbook's [notify] realert_seconds =
    60: three refused exits of families the session does not hold give THREE notifications in
    total, not three a minute (each told once, under its own kind; its exception kept); the held
    family's refusal is re-sent every minute under its title, as often as without the line; the
    HALT's re-sends are unchanged."""
    pytest.importorskip("ibapi")

    def session(folder, line: bool) -> dict:
        with monkeypatch.context() as m:
            if not line:
                _without_the_line(m)
            folder.mkdir()
            _, run = _delivery(folder, realert=60.0)
            with run:
                _paper_lifecycle(run)
                (folder / "runtime" / "HALT").write_text("")  # the emergency halt engaged
                run.cycles(5, every=60.0)
                per_refusal: dict[str, list[str]] = {}
                for k, t, msg in run.notifier.sent:
                    if k in (N.EXIT_REFUSED, N.EXIT_REFUSED_NOT_HELD):
                        per_refusal.setdefault(msg.split(" ", 3)[2], []).append(t)
                return {"per_refusal": per_refusal, "halt": _sent(run, N.HALT_ENGAGED),
                        "family": run.service._held_families(),
                        "not_held": _sent(run, N.EXIT_REFUSED_NOT_HELD),
                        "exceptions": sorted(e["id"] for e in run.service.store.exceptions(
                            open_only=True) if e["kind"].startswith("SIGNAL_"))}

    with_line = session(tmp_path / "with", line=True)
    without = session(tmp_path / "without", line=False)
    ((family, contract),) = with_line["family"].items()
    held_title = f"HELD FAMILY: exit or amendment of {family} (you hold {contract}) not executed"
    assert with_line["exceptions"] == without["exceptions"] and len(with_line["exceptions"]) == 5
    assert set(with_line["per_refusal"]) == set(without["per_refusal"])  # the same five
    held = [i for i, titles in with_line["per_refusal"].items() if titles[0] == held_title]
    assert len(held) == 1  # the refused reduction of the held share
    for i, titles in with_line["per_refusal"].items():
        if i in held:  # re-sent every minute, exactly as often as without the line
            assert titles == [held_title] + [f"Still open: {held_title}"] * (len(titles) - 1)
            assert len(titles) == len(without["per_refusal"][i]) >= 6
        else:  # told once, never again; before, re-sent every minute
            assert len(titles) == 1 and len(without["per_refusal"][i]) >= 6
    assert len(with_line["not_held"]) == 4  # in total, over the five minutes
    assert with_line["halt"] == without["halt"] and len(with_line["halt"]) >= 5


def test_a_title_is_fixed_when_the_refusal_is_first_seen(tmp_path, monkeypatch):
    """The review of 2fece86 (section 2b): an exit refused while flat stays a refusal of a family
    not held (told once, never re-sent) when the family is opened later; the held family's
    refusal keeps its title after the share is closed, at every re-send."""
    pytest.importorskip("ibapi")
    from r2p_harness import CLOSE_TEXT, ENTRY_TEXT

    _, run = _delivery(tmp_path, realert=60.0)
    with run:
        run.cycle()
        run.advance(1)
        run.post(CLOSE_TEXT)  # refused while flat
        run.cycle()
        run.cycles(1)
        assert len(_sent(run, N.EXIT_REFUSED_NOT_HELD)) == 1 and _sent(run, N.EXIT_REFUSED) == []
        run.post(ENTRY_TEXT)
        run.cycle()
        run.cycles(2)
        ((family, contract),) = run.service._held_families().items()
        held = f"HELD FAMILY: exit or amendment of {family} (you hold {contract}) not executed"
        run.cycles(2, every=60.0)  # the family now held: the old refusal is NOT re-sent as held
        assert len(_sent(run, N.EXIT_REFUSED_NOT_HELD)) == 1 and _sent(run, N.EXIT_REFUSED) == []
        run.post(REDUCE_TEXT)  # refused while held
        run.cycle()
        assert _sent(run, N.EXIT_REFUSED) == [held]
        run.post(CLOSE_TEXT)  # the share closed
        run.cycle()
        run.cycles(2)
        assert run.ledger() == [0], run.explain()
        run.cycles(3, every=60.0)
        assert set(_sent(run, N.EXIT_REFUSED)) == {held, f"Still open: {held}"}
        assert len(_sent(run, N.EXIT_REFUSED)) >= 3


@pytest.mark.parametrize("case", ["late", "after netting"])
def test_the_known_refusals_of_the_held_share_carry_the_held_family_title(tmp_path,
                                                                           monkeypatch, case):
    """The review of 2fece86 (sections 4 and 5d), in a delivery session. The late publisher close
    blocked by the age rule is a refused exit of step 5: titled as the held family's. The close
    refused after its netting (no usable quote for its re-price once both exits are cancelled) is
    NOT a step-5 refusal: its signal ends EXCEPTION (SIGNAL_EXCEPTION), and the owner is told by
    step 2 (UNPROTECTED_POSITION) and step 3 (the execution exception EXIT_WITHOUT_QUOTE, kind
    EXIT_REFUSED, titled "Exit without quote"), both re-sent on the schedule and untouched by this
    change (never told once). Pinned as it is; the reviewer expected the held-family title here."""
    pytest.importorskip("ibapi")
    from r2p_harness import CLOSE_TEXT, ENTRY_TEXT

    _, run = _delivery(tmp_path / case.replace(" ", "_"))
    with run:
        run.cycle()
        run.advance(1)
        run.post(ENTRY_TEXT)
        run.cycle()
        run.cycles(2)
        ((family, contract),) = run.service._held_families().items()
        held = f"HELD FAMILY: exit or amendment of {family} (you hold {contract}) not executed"
        if case == "late":
            run.advance(120)
            run.post(CLOSE_TEXT, age=95)
            run.cycle()
            reasons = run.decisions()[-1]["reasons"]
            assert "SOURCE_STALE_OR_FUTURE" in reasons, run.explain()
        else:
            core, cancel = run.service.coordinator, run.session.cancel
            usable = core._usable_quote

            def stale_after_the_cancels(order_id, *args, **kw):
                # from the first cancel on, no usable quote (the production-timings test's
                # case at the tests' timings: a seam on the read, not on the product)
                monkeypatch.setattr(core, "_usable_quote",
                                    lambda *a, **k: (None, "BROKER_QUOTE_STALE"))
                return cancel(order_id, *args, **kw)

            run.session.cancel = stale_after_the_cancels
            run.advance(5)
            run.post(CLOSE_TEXT)
            run.cycle()
            monkeypatch.setattr(core, "_usable_quote", usable)
            run.session.cancel = cancel
            reasons = run.decisions()[-1]["reasons"]
            assert reasons[-3:] == ["EXIT_WITHOUT_QUOTE", "AFTER_NETTING",
                                    "BROKER_QUOTE_STALE"], run.explain()
        assert run.ledger() == [1]
        if case == "late":
            assert _sent(run, N.EXIT_REFUSED) == [held], run.notifier.sent
            return
        assert _sent(run, N.EXIT_REFUSED) == ["Exit without quote"], run.notifier.sent
        assert _sent(run, N.UNPROTECTED_POSITION) == ["Position without confirmed stop"]
        assert [e["kind"] for e in run.service.store.exceptions(open_only=True)] == [
            "SIGNAL_EXCEPTION"]
        assert _sent(run, N.EXIT_REFUSED_NOT_HELD) == []
        run.service.alerter.realert_seconds = 60.0
        run.cycles(2, every=60.0)  # both re-sent on the schedule, as before
        assert _sent(run, N.EXIT_REFUSED).count("Still open: Exit without quote") == 2


# ------------------------------------------------------------------ DLV7: a family the session cannot tell

NOT_MAPPED = "SOURCE_ASSET_NOT_MAPPED"  # the mapping's reason when nothing matched the asset


def _paper_mapping(*, entry: dict | None = None, lexicon: dict | None = None):
    """The committed paper mapping (one family, SPX: the index SPX, the ETF SPY), or a stand-in
    for it with that entry changed (``entry``) or the private lexicon's aliases added."""
    from tradingbot.runtime import paper as P
    from tradingbot.runtime.mapping import AnchorLexicon, MappingPolicy

    real = P.load_mapping(P.MAPPING_FILE)
    if entry is None and lexicon is None:
        return real
    m = SimpleNamespace(entries={"SPX": real.entries["SPX"].model_copy(update=entry or {})},
                        anchor_lexicon=AnchorLexicon(family_aliases=lexicon or {}))
    m.vocabulary = lambda: MappingPolicy.vocabulary(m)
    return m


def _verdict(row: dict | None, mapping=None, ledger=(), intents=()):
    """``_exception_family`` on one journal row (None: no row), with the service's reads (the
    journal, the mapping, the ledger: flat unless ``ledger`` is given, and the coordinator's
    intents with the fills the store holds for each: none unless ``intents`` is given) stood
    in."""
    rows = [] if row is None else [{"action_id": "a1", **row}]
    stand_in = SimpleNamespace(
        store=SimpleNamespace(signal_actions=lambda seq: rows),
        mapping=mapping or _paper_mapping(),
        coordinator=SimpleNamespace(ledger=lambda: list(ledger), store=SimpleNamespace(
            intents=lambda states=None: [i for i in intents
                                         if states is None or i.state in states],
            filled_quantity=lambda ref: next(i.applied for i in intents if i.order_ref == ref))))
    return S.RuntimeService._exception_family(stand_in, {"signal_seq": 7, "action_id": "a1"})


def _row(asset, family, reason=NOT_MAPPED) -> dict:
    return {"asset": asset, "mapping_family": family, "mapping_reason": reason}


@pytest.mark.parametrize(("row", "verdict"), [
    (None, (None, S.EXIT_FAMILY_NOTHING_RECORDED)),  # no journal row
    (_row(None, None, "SOURCE_ASSET_UNRESOLVED"), (None, S.EXIT_FAMILY_NOTHING_RECORDED)),
    (_row("SPX", "SPX", ""), ("SPX", None)),  # placed in the carried family: compared, as today
    (_row("TLT", "TLT"), ("TLT", None)),  # an asset outside the mapping: no held share possible
    (_row("SPYX", "SPYX"), ("SPYX", None)),  # whole tokens: SPYX is not SPY
    (_row("SPY", "SPY"), ("SPY", S.EXIT_FAMILY_NAMES_A_CARRIED_FAMILY)),  # the traded symbol
    (_row("spy", None, None), ("spy", S.EXIT_FAMILY_NAMES_A_CARRIED_FAMILY)),  # any case
    (_row("SPX", "SPX.OPT"), ("SPX", S.EXIT_FAMILY_NAMES_A_CARRIED_FAMILY)),  # the index's code
    (_row("NDX", "NDX", ""), ("NDX", S.EXIT_FAMILY_NOT_CARRIED)),  # a family placed, not carried
])
def test_what_the_session_can_tell_of_a_refused_exits_family(row, verdict):
    """DLV7 (the runtime reviewer's finding; the lead's decision B): a refused exit is told once
    as "not held" only where no held share is possible: placed in a family the mapping carries
    (then compared with the ledger), or placed in no family while its asset names none of the
    carried families. Unresolved (the common title, re-sent, never told once): no journal row; a
    family recorded for any other reason that the mapping does not carry; no family placed while
    the asset is one of the names the mapping ties to a carried family (here SPX's code and
    reference symbol SPX, its traded symbol SPY), case-insensitively on whole tokens."""
    assert _verdict(row) == verdict


def test_an_alias_of_the_carried_family_is_one_of_its_names():
    """Its aliases (the mapping entry's and the private lexicon's) count as its names, as whole
    tokens: an exit placed in no family whose asset is one of them is unresolved."""
    with_entry = _paper_mapping(entry={"aliases": ["s and p"]})
    assert _verdict(_row("S and P", "S and P"), with_entry) == (
        "S and P", S.EXIT_FAMILY_NAMES_A_CARRIED_FAMILY)
    assert _verdict(_row("S", "S"), with_entry) == ("S", None)  # one word of it is not the alias
    with_lexicon = _paper_mapping(lexicon={"SPX": ["standard poors"]})
    assert _verdict(_row("Standard Poors", "Standard Poors"), with_lexicon) == (
        "Standard Poors", S.EXIT_FAMILY_NAMES_A_CARRIED_FAMILY)
    assert _verdict(_row("TLT", "TLT"), with_lexicon) == ("TLT", None)


@pytest.mark.parametrize("missing", ["execution", "reference"])
def test_names_that_cannot_be_read_make_every_asset_placed_in_no_family_unresolved(missing):
    """The cautious side: when a carried family's traded or reference symbol cannot be read, no
    asset placed in no family can be shown to name no carried family, so every such one is
    unresolved for the session; a refusal placed in the carried family is still compared."""
    mapping = _paper_mapping(entry={missing: None})
    assert _verdict(_row("TLT", "TLT"), mapping) == ("TLT", S.EXIT_FAMILY_NAMES_UNREADABLE)
    assert _verdict(_row("SPX", "SPX", ""), mapping) == ("SPX", None)


def test_a_delivery_session_never_tells_once_a_refusal_whose_family_it_cannot_tell(tmp_path):
    """DLV7 on the fake SDK session, at the runbook's realert_seconds = 60. While flat: an exit of
    the traded symbol ($SPY, placed in no family) and an exit naming no asset keep the common
    title and are re-sent, never told once; an exit of an asset outside the mapping ($TLT) and of
    the carried family ($SPX, not held) are told once, as before. Holding the share: an exit of
    $SPY keeps the common title (never the held family's) and is re-sent. Unresolved refusals are
    never stored in the classification map; across a restart they are raised again; an old
    store's NOT_HELD mark (an earlier head's) is not honoured for one of them."""
    pytest.importorskip("ibapi")
    from r2p_harness import ENTRY_TEXT

    _, run = _delivery(tmp_path, realert=60.0)

    def ids_of(texts):  # the refusal each text gave, in order
        out = []
        for text in texts:
            before = {e["id"] for e in run.service.store.exceptions(open_only=True)}
            run.post(text)
            run.cycle()
            run.cycles(1)
            (new,) = {e["id"] for e in run.service.store.exceptions(open_only=True)} - before
            out.append(str(new))
        return out

    def sends(i) -> dict:
        refused = [t for k, t, m in run.notifier.sent
                   if k == N.EXIT_REFUSED and m.startswith(f"held signal {i} ")]
        once = [m for k, _, m in run.notifier.sent
                if k == N.EXIT_REFUSED_NOT_HELD and m.startswith(f"held signal {i} ")]
        return {"refused": refused, "once": len(once)}

    with run:
        run.cycle()
        run.advance(1)
        spy, bare, tlt, spx = ids_of(["Closing our $SPY long.", "Closing our position.",
                                      "Closing our $TLT long.", "Closing our $SPX long."])
        run.cycles(3, every=60.0)
        for i in (spy, bare):  # unresolved: the common title, re-sent, never told once
            s = sends(i)
            assert s["once"] == 0 and len(s["refused"]) >= 4, s
            assert set(s["refused"]) == {GENERIC, f"Still open: {GENERIC}"}
        for i in (tlt, spx):  # resolved, not held: told once, never raised
            assert sends(i) == {"refused": [], "once": 1}
        stored = run.service.store.get(S.EXIT_REFUSED_CLASSIFIED_KEY)
        assert set(stored) == {tlt, spx}  # nothing stored for an unresolved refusal
        run.post(ENTRY_TEXT)
        run.cycle()
        run.cycles(2)
        assert run.ledger() == [1], run.explain()
        (held_spy,) = ids_of(["Closing our $SPY long."])
        run.cycles(2, every=60.0)
        s = sends(held_spy)
        assert s["once"] == 0 and set(s["refused"]) == {GENERIC, f"Still open: {GENERIC}"}, s
        # an earlier head's store: a NOT_HELD mark for an unresolved refusal is not honoured
        run.service.store.put(S.EXIT_REFUSED_CLASSIFIED_KEY,
                              {**stored, spy: S.EXIT_REFUSED_NOT_HELD_MARK}, run.clock())
        run.restart()  # the harness starts the service anew, with a fresh notifier
        run.service.alerter.realert_seconds = 60.0
        run.cycles(2, every=60.0)
        for i in (spy, bare, held_spy):  # raised again after the restart, never told once
            s = sends(i)
            assert s["refused"] and s["once"] == 0, (i, s)
        assert sends(tlt) == sends(spx) == {"refused": [], "once": 0}  # told, before the restart
        assert {a["key"] for a in run.service.store.alerts(open_only=True)} >= {
            f"EXIT_REFUSED:{i}" for i in (spy, bare, held_spy)}


# ------------------------------------------------------------------ DLV8: R1 and the carried names


def _held(terms: str | None, quantity: int = 1) -> SimpleNamespace:
    """A ledger position as ``_exception_family`` reads it: its quantity and mapping terms."""
    return SimpleNamespace(quantity=quantity, mapping_terms=terms)


def _recorded_terms() -> str:
    """The paper mapping's SPX entry as ``_record_idea_mappings`` records it on an opening."""
    entry = _paper_mapping().entries["SPX"]
    return entry.model_dump_json(exclude=entry.unset_risk_fields())


@pytest.mark.parametrize(("ledger", "unresolved"), [
    ([], None),  # flat: compared with the ledger, as before
    ([_held("readable")], None),  # the held share's terms read: compared
    ([_held(None)], S.EXIT_FAMILY_HELD_TERMS_UNREADABLE),  # missing (the gap's state)
    ([_held("{not json")], S.EXIT_FAMILY_HELD_TERMS_UNREADABLE),  # unreadable
    ([_held("readable"), _held(None)], S.EXIT_FAMILY_HELD_TERMS_UNREADABLE),  # any one of them
    ([_held(None, quantity=0)], None),  # a position at zero is not held
])
def test_a_held_share_whose_terms_cannot_be_read_leaves_its_familys_refusals_unresolved(
        ledger, unresolved):
    """DLV8 (the runtime reviewer's round 3, 2(b): R1). ``_held_families`` skips a position whose
    mapping terms are missing or unreadable, so while one is held a refusal recorded in a family
    the mapping carries cannot be compared with the ledger: unresolved (the common title, re-sent,
    never stored). An asset placed in no family that names no carried family is not affected."""
    ledger = [_held(_recorded_terms(), p.quantity) if p.mapping_terms == "readable" else p
              for p in ledger]
    assert _verdict(_row("SPX", "SPX", ""), ledger=ledger) == ("SPX", unresolved)
    assert _verdict(_row("TLT", "TLT"), ledger=ledger) == ("TLT", None)


def test_only_the_names_of_families_the_mapping_carries_count():
    """DLV8 (the lead's decision 2): the private lexicon's alias of a family the mapping does not
    carry is not one of the carried names (an asset equal to it stays quiet, told once); the same
    alias filed under the carried family is one of them (loud)."""
    outside = _paper_mapping(lexicon={"GOLD": ["gold"]})
    assert _verdict(_row("GOLD", "GOLD"), outside) == ("GOLD", None)
    inside = _paper_mapping(lexicon={"SPX": ["gold"]})
    assert _verdict(_row("GOLD", "GOLD"), inside) == ("GOLD", S.EXIT_FAMILY_NAMES_A_CARRIED_FAMILY)


def test_a_delivery_session_counts_only_the_carried_familys_names(tmp_path):
    """DLV8 (decision 2) on the fake SDK session, at realert_seconds = 60: with the private
    lexicon giving "gold" to a family the paper mapping does not carry, a refused gold exit is told
    once (the flood rule); with "gold" filed under the carried family SPX (a second lexicon), it
    keeps the common title and is re-sent."""
    pytest.importorskip("ibapi")
    from tradingbot.runtime.mapping import AnchorLexicon

    _, run = _delivery(tmp_path, realert=60.0)
    mapping = run.service.mapping

    def refused(text: str) -> str:
        before = {e["id"] for e in run.service.store.exceptions(open_only=True)}
        run.post(text)
        run.cycle()
        run.cycles(1)
        (new,) = {e["id"] for e in run.service.store.exceptions(open_only=True)} - before
        return str(new)

    def sends(i: str) -> tuple[list[str], int]:
        mine = [(k, t) for k, t, m in run.notifier.sent if m.startswith(f"held signal {i} ")]
        return ([t for k, t in mine if k == N.EXIT_REFUSED],
                sum(k == N.EXIT_REFUSED_NOT_HELD for k, _ in mine))

    with run:
        run.cycle()
        run.advance(1)
        mapping.anchor_lexicon = AnchorLexicon(family_aliases={"GOLD": ["gold"]})
        outside = refused("Closing our gold long.")
        run.cycles(2, every=60.0)
        assert sends(outside) == ([], 1)  # told once, never raised
        # a process's lexicon never changes; the swap stands in for a second session (the first
        # refusal, now unresolved too, is raised again from here: a stored mark is not honoured
        # for an unresolved refusal, DLV7)
        mapping.anchor_lexicon = AnchorLexicon(family_aliases={"SPX": ["gold"]})
        inside = refused("Closing our gold long.")
        run.cycles(2, every=60.0)
        titles, once = sends(inside)
        assert once == 0 and set(titles) == {GENERIC, f"Still open: {GENERIC}"}, titles


def test_a_held_share_whose_terms_cannot_be_read_keeps_a_refusal_of_its_family_loud(tmp_path):
    """DLV8 (R1) on the fake SDK session: the share held, its recorded mapping terms missing (the
    state a crash or an exception leaves between the opening's write-ahead and the terms' write,
    until its post is handled again). A refused reduction of the share keeps the common title and
    is re-sent, never told once and never stored; once the terms can be read it is classified
    from the ledger (the held family's title, fixed and stored)."""
    pytest.importorskip("ibapi")
    from r2p_harness import ENTRY_TEXT

    _, run = _delivery(tmp_path, realert=60.0)
    with run:
        run.cycle()
        run.advance(1)
        run.post(ENTRY_TEXT)
        run.cycle()
        run.cycles(2)
        assert run.ledger() == [1], run.explain()
        ((family, contract),) = run.service._held_families().items()
        held = f"HELD FAMILY: exit or amendment of {family} (you hold {contract}) not executed"
        ledger = run.service.coordinator.store
        (pos,) = [p for p in run.service.coordinator.ledger() if p.quantity > 0]
        terms = pos.mapping_terms
        assert terms
        ledger.update_position(pos.idea_id, run.clock(), mapping_terms=None)  # the gap's state
        assert run.service._held_families() == {}
        run.post(REDUCE_TEXT)  # refused while held
        run.cycle()
        run.cycles(2, every=60.0)
        assert _sent(run, N.EXIT_REFUSED_NOT_HELD) == []
        assert _sent(run, N.EXIT_REFUSED) == [GENERIC, f"Still open: {GENERIC}",
                                              f"Still open: {GENERIC}"], run.notifier.sent
        assert not run.service.store.get(S.EXIT_REFUSED_CLASSIFIED_KEY)  # nothing stored
        ledger.update_position(pos.idea_id, run.clock(), mapping_terms=terms)  # handled again
        run.cycles(2, every=60.0)
        assert list(run.service.store.get(S.EXIT_REFUSED_CLASSIFIED_KEY).values()) == [held]
        assert _sent(run, N.EXIT_REFUSED)[3:] == [f"Still open: {held}"] * 2
        assert _sent(run, N.EXIT_REFUSED_NOT_HELD) == []


# ------------------------------------------------------------------ DLV9: an opening that may still fill


def _intent(action: str = "OPEN", state: str = "WORKING", symbol: str = "SPY", *,
            quantity: int = 1, applied: int | None = None) -> SimpleNamespace:
    """A coordinator intent as ``_exception_family`` reads it: its action, state, symbol and
    quantity, and the fills the store holds for it (``applied``: all of them unless given)."""
    from tradingbot.execution.store import IntentState
    from tradingbot.models import Action

    return SimpleNamespace(action=Action(action), state=IntentState(state), symbol=symbol,
                           idea_id="7301:a1", quantity=quantity,
                           order_ref=f"{action}-{state}-{symbol}-{quantity}-{applied}",
                           applied=quantity if applied is None else applied)


@pytest.mark.parametrize(("intents", "unresolved"), [
    ([], None),  # no opening: compared with the ledger, as before
    ([_intent()], S.EXIT_FAMILY_OPENING_WORKING),  # acknowledged, unfilled or its fill unread
    ([_intent(state="RECORDED")], S.EXIT_FAMILY_OPENING_WORKING),  # written ahead, not yet sent
    ([_intent(state="UNRESOLVED")], S.EXIT_FAMILY_OPENING_WORKING),  # its outcome unknown
    ([_intent(action="ADD")], S.EXIT_FAMILY_OPENING_WORKING),  # an add opens exposure too
    ([_intent(symbol="QQQ")], S.EXIT_FAMILY_OPENING_WORKING),  # any family's opening counts
    ([_intent(state="FILLED")], None),  # ended: its fill applied to the ledger
    ([_intent(state="CANCELLED")], None),
    ([_intent(state="REJECTED")], None),
    ([_intent(action="CLOSE")], None),  # an exit working is no opening
])
def test_an_opening_that_may_still_fill_leaves_a_carried_familys_refusals_unresolved(
        intents, unresolved):
    """DLV9 (the delivery reviewer's 3(a)): while an opening or add the coordinator sent may
    still fill (its intent RECORDED, UNRESOLVED or WORKING), a refusal recorded in a family the
    mapping carries is unresolved: the share may be held a moment later. An asset placed in no
    family that names no carried family is not affected (the flood rule)."""
    assert _verdict(_row("SPX", "SPX", ""), intents=intents) == ("SPX", unresolved)
    assert _verdict(_row("TLT", "TLT"), intents=intents) == ("TLT", None)


@pytest.mark.parametrize("key", ["SPX", "spx", "Spx", "SPX.OPT", "spx.opt"])
def test_a_lexicon_key_of_the_carried_family_counts_in_any_case(key):
    """DLV9 (the runtime reviewer's round 4, section 3): the lexicon's family keys are not checked
    against the mapping's codes, so a key names the carried family in any case and with or
    without ".OPT"; a key of a family the mapping does not carry still does not."""
    assert _verdict(_row("GOLD", "GOLD"), _paper_mapping(lexicon={key: ["gold"]})) == (
        "GOLD", S.EXIT_FAMILY_NAMES_A_CARRIED_FAMILY)
    assert _verdict(_row("GOLD", "GOLD"), _paper_mapping(lexicon={"GLD": ["gold"]})) == (
        "GOLD", None)


@pytest.mark.parametrize(("follow_up", "end"), [("close", "filled"), ("close", "cancelled"),
                                                ("stop move", "filled")])
def test_a_refusal_while_the_opening_may_still_fill_is_never_told_once(tmp_path, follow_up,
                                                                        end):
    """DLV9 (the delivery reviewer's 3(a)) on the fake SDK session, at realert_seconds = 60. An
    exit refused while flat and no opening works is told once at once. Then the opening rests
    unfilled and the broker confirms no cancel: the publisher's close (or stop move) of that
    idea cancels the entry first, unconfirmed, and is held (ENTRY_CANCEL_UNCONFIRMED). While
    the opening may still fill, that refusal keeps the common title and is re-sent, never told
    once and never stored, and the earlier refusal keeps its class (not re-sent). The entry then
    FILLS: the refusal takes the held family's title (and a close naming no asset, the share
    held, keeps the common title); or it is CANCELLED: the refusal is told once then."""
    pytest.importorskip("ibapi")
    from r2p_harness import CLOSE_TEXT, ENTRY_TEXT, STOP_MOVE_TEXT

    _, run = _delivery(tmp_path, realert=60.0)

    def refused(text: str) -> str:
        before = {e["id"] for e in run.service.store.exceptions(open_only=True)}
        run.post(text)
        run.cycle()
        (new,) = {e["id"] for e in run.service.store.exceptions(open_only=True)} - before
        return str(new)

    def sends(i: str) -> tuple[list[str], int]:
        mine = [(k, t) for k, t, m in run.notifier.sent if m.startswith(f"held signal {i} ")]
        return ([t for k, t in mine if k == N.EXIT_REFUSED],
                sum(k == N.EXIT_REFUSED_NOT_HELD for k, _ in mine))

    with run:
        run.tws.autofill = False  # the opening rests unfilled at the broker
        run.cycle()
        run.advance(1)
        early = refused(CLOSE_TEXT)  # flat, no opening: told once at once
        assert sends(early) == ([], 1)
        run.post(ENTRY_TEXT)
        run.cycle()
        assert run.ledger() == [0], run.explain()
        entry = min(run.tws.orders)
        real_cancel, lost = run.tws.on["CANCEL_ORDER"], []
        run.tws.on["CANCEL_ORDER"] = lambda s, conn, req: lost.append(req.orderId)
        late = refused({"close": CLOSE_TEXT, "stop move": STOP_MOVE_TEXT}[follow_up])
        assert entry in lost  # the follow-up's cancel of the entry: never confirmed
        assert "ENTRY_CANCEL_UNCONFIRMED" in run.decisions()[-1]["reasons"], run.explain()
        run.cycles(1, every=60.0)
        assert sends(late) == ([GENERIC, f"Still open: {GENERIC}"], 0)
        assert str(late) not in (run.service.store.get(S.EXIT_REFUSED_CLASSIFIED_KEY) or {})
        run.tws.on["CANCEL_ORDER"] = real_cancel
        if end == "filled":
            run.tws.fill(entry, 1, run.tws.ask)
            run.cycles(1)
            assert run.ledger() == [1], run.explain()
            ((family, contract),) = run.service._held_families().items()
            held = f"HELD FAMILY: exit or amendment of {family} (you hold {contract}) not executed"
            run.cycles(1, every=60.0)
            assert sends(late) == ([GENERIC, f"Still open: {GENERIC}", f"Still open: {held}"], 0)
            assert run.service.store.get(S.EXIT_REFUSED_CLASSIFIED_KEY)[late] == held
            bare = refused("Closing our position.")  # names no asset, the share held
            run.cycles(1, every=60.0)
            assert sends(bare) == ([GENERIC, f"Still open: {GENERIC}"], 0)
        else:
            run.advance(35)  # past the entry's validity: the core cancels it, confirmed now
            run.cycle()
            run.cycles(1)
            assert run.ledger() == [0], run.explain()
            run.cycles(2, every=60.0)
            assert sends(late) == ([GENERIC, f"Still open: {GENERIC}"], 1)  # told once, then
            assert run.service.store.get(S.EXIT_REFUSED_CLASSIFIED_KEY)[late] == \
                S.EXIT_REFUSED_NOT_HELD_MARK
        assert sends(early) == ([], 1)  # classified before the opening: never re-sent


# ------------------------------------------------------------------ DLV10: a fill not yet applied


@pytest.mark.parametrize(("intents", "unresolved"), [
    ([_intent(state="FILLED")], None),  # its fill in the ledger: compared, as before
    ([_intent(state="FILLED", applied=0)], S.EXIT_FAMILY_OPENING_FILL_UNAPPLIED),
    ([_intent(state="FILLED", quantity=2, applied=1)], S.EXIT_FAMILY_OPENING_FILL_UNAPPLIED),
    ([_intent(action="ADD", state="FILLED", applied=0)], S.EXIT_FAMILY_OPENING_FILL_UNAPPLIED),
    ([_intent(state="FILLED", symbol="QQQ", applied=0)], S.EXIT_FAMILY_OPENING_FILL_UNAPPLIED),
    ([_intent(action="CLOSE", state="FILLED", applied=0)], None),  # an exit is no opening
    ([_intent(state="CANCELLED", applied=0)], None),  # one share: cancelled with none filled
])
def test_an_opening_filled_before_its_fill_is_applied_leaves_a_carried_familys_refusals_unresolved(
        intents, unresolved):
    """DLV10 (the delivery reviewer's C2): the coordinator's sync reads the executions before
    the orders, so an opening can be FILLED by its broker status while the fills the store holds
    for it are below its quantity (its share not yet in the ledger, until the next sync applies
    the execution). Meanwhile a refusal recorded in a carried family is unresolved; an asset
    placed in no family that names no carried family is not affected (the flood rule)."""
    assert _verdict(_row("SPX", "SPX", ""), intents=intents) == ("SPX", unresolved)
    assert _verdict(_row("TLT", "TLT"), intents=intents) == ("TLT", None)


def test_a_refusal_while_the_openings_fill_is_not_yet_applied_is_never_told_once(tmp_path):
    """DLV10 (C2) on the fake SDK session, at realert_seconds = 60. An exit refused while flat
    is told once at once. The opening rests, then fills at the broker, and the coordinator's
    reads show its order Filled while its execution is not yet read (a seam on the executions
    read): the intent is FILLED with the ledger at 0. A close refused in that cycle keeps the
    common title and is re-sent, never told once and never stored, and the earlier refusal keeps
    its class. Once the execution is read and applied, the share is held and the refusal takes
    the held family's title."""
    pytest.importorskip("ibapi")
    from r2p_harness import CLOSE_TEXT, ENTRY_TEXT

    from tradingbot.execution.store import IntentState
    from tradingbot.models import Action

    _, run = _delivery(tmp_path, realert=60.0)

    def refused(text: str) -> str:
        before = {e["id"] for e in run.service.store.exceptions(open_only=True)}
        run.post(text)
        run.cycle()
        (new,) = {e["id"] for e in run.service.store.exceptions(open_only=True)} - before
        return str(new)

    def sends(i: str) -> tuple[list[str], int]:
        mine = [(k, t) for k, t, m in run.notifier.sent if m.startswith(f"held signal {i} ")]
        return ([t for k, t in mine if k == N.EXIT_REFUSED],
                sum(k == N.EXIT_REFUSED_NOT_HELD for k, _ in mine))

    with run:
        run.tws.autofill = False
        run.cycle()
        run.advance(1)
        early = refused(CLOSE_TEXT)  # flat, no opening: told once at once
        assert sends(early) == ([], 1)
        run.post(ENTRY_TEXT)
        run.cycle()
        core = run.service.coordinator
        (opening,) = [i for i in core.store.intents() if i.action == Action.OPEN]
        reads = core.broker.executions
        core.broker.executions = lambda *a, **k: [f for f in reads(*a, **k)
                                                  if f.order_ref != opening.order_ref]
        run.tws.fill(min(run.tws.orders), 1, run.tws.ask)
        late = refused(CLOSE_TEXT)  # nothing held for the idea in the ledger: refused
        assert core.store.intent(opening.order_ref).state == IntentState.FILLED
        assert run.ledger() == [0], run.explain()
        run.cycles(1, every=60.0)
        assert sends(late) == ([GENERIC, f"Still open: {GENERIC}"], 0)
        assert late not in (run.service.store.get(S.EXIT_REFUSED_CLASSIFIED_KEY) or {})
        core.broker.executions = reads  # the execution read: applied at the next sync
        run.cycles(1)
        assert run.ledger() == [1], run.explain()
        ((family, contract),) = run.service._held_families().items()
        held = f"HELD FAMILY: exit or amendment of {family} (you hold {contract}) not executed"
        run.cycles(1, every=60.0)
        assert sends(late) == ([GENERIC, f"Still open: {GENERIC}", f"Still open: {held}"], 0)
        assert run.service.store.get(S.EXIT_REFUSED_CLASSIFIED_KEY)[late] == held
        assert sends(early) == ([], 1)  # classified before the opening: never re-sent
