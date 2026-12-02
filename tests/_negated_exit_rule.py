"""Test helper: the NEGATED EXITS rule of tkl_interpreter.py switched off, in this process only.

With it off no negation is ever found, the bare verb after a double negation is not read, the sentence
rule holds nothing and no idea of the book is marked as kept open, so every reading is the one main had
before the rule. The identity tests use it to show that a record of aa7a902 which the rule changes differs
ONLY because of the rule.
"""

from __future__ import annotations

import contextlib
import re

from tradingbot import tkl_interpreter as TI


@contextlib.contextmanager
def negated_exit_rule_off():
    saved = (TI._negation_of, TI._UNCLEAR_BARE_EXIT_RE, TI._hold_sentence_partners, TI._kept_open)
    TI._negation_of = lambda text, m, *args, **kwargs: (None, m.start())
    TI._UNCLEAR_BARE_EXIT_RE = re.compile(r"(?!x)x")
    TI._hold_sentence_partners = lambda out, marks, *diverted: None
    TI._kept_open = lambda *args, **kwargs: None
    try:
        yield
    finally:
        TI._negation_of, TI._UNCLEAR_BARE_EXIT_RE, TI._hold_sentence_partners, TI._kept_open = saved
