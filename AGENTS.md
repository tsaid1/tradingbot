# Agent development rules

Canonical repository: https://github.com/tsaid1/tradingbot (**public**).

## Safety rules (never relaxed by any task)

1. **One gateway.** Every order comes from an action that the deterministic gateway
   (`validator.py`) approved, through `ExecutionCoordinator`. No other path may create or increase
   exposure. Operator tools only record what a human established at the broker, or lift a block.
   LLM or interpreter output never bypasses the gateway.
2. **No paid source content and no credentials in this repo.** Do not commit post text,
   screenshots, subscriber material, tokens, account numbers or broker licences. Tests and
   fixtures use invented data only. Logs, journals and notifications carry identifiers and reason
   codes, never post text.
3. **No order submission without the owner's explicit authorization of a specific experiment.**
   The runtime service runs the simulated broker: `mode = "mock"` (invented market) or `mode = "shadow"` (simulated orders and fills at quotes from the read-only adapter `tradingbot.ibkr`, which cannot send orders). The one exception is `mode = "paper"`, for the experiment `paper-runtime-1`, or `paper-portfolio-1` (the paper portfolio session, DECIDED 80) when the private order config names it, in a session or campaign the Product Owner approved: the runtime then places that experiment's paper orders, within its locks (its code caps and submission journal with one opening per journal, the guard and its re-check before every frame, the committed paper mapping identified by content, a private replay file as its only source, its own build record checked before the session, the HALT, and every other mode refusing any order-capable broker; docs/RUNTIME.md, "Paper mode"; for `paper-portfolio-1` its balance rules, its runaway stop and its campaign journal replace the one-share caps, one opening per journal and the submission count: docs/RUNTIME.md, "Paper portfolio mode"). An order-capable module (`tradingbot.ibkr_orders`,
   `scripts/ibkr_paper_*`) defines five capped paper experiments, `paper-test-1`, `paper-test-3`,
   `paper-test-2`, `paper-runtime-1` and `paper-portfolio-1` (whose caps are its balance rules); each is disabled by default and may be run only with the
   Product Owner's explicit authorization of that experiment (docs/IBKR_PAPER_ORDERS.md).
4. **Independent review before any change to an order path.** That covers the coordinator, the
   broker protocol and adapters, reconciliation, settlement and the runtime service's broker
   handling. Protocol changes are additive.
5. **The funded account is out of scope.** Paper only, and only after rule 3.
6. Treat `models.py` and `event_models.py` as versioned contracts. Add a regression test for
   every parsing rule and every execution lifecycle change.
7. Read the publisher only through authorized access. No scraping of protected content.

## How work is organised

* Each task runs on its own branch and worktree, and lands as its own PR. Avoid unrelated
  refactors and reformatting.
* The core engineering agent owns `src/`, `dashboard/`, `tests/`, `scripts/`, `ops/` and `docs/`.
* The research agent owns `docs/research/` until a review accepts its work.
* Reviewers are independent of the author and record their findings under `orchestration/reviews/`
  (outside the repo).
* The product owner merges PRs, approves mappings and experiments, and owns every broker-side
  change.

Architecture: `README.md`, `docs/RUNTIME.md`, `docs/EXECUTION_CORE.md`. Operations:
`docs/OPERATIONS.md`.
