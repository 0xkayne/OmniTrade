# AGENTS.md

Project guidance for Codex working with Omnitrade.

## Product and architecture

Omnitrade provides four applications: `omnitrade-arb`, `omnitrade-watch`,
`omnitrade-journal`, and `omnitrade-quant`. **oneFill** is the manual coordinated
execution feature under `omnitrade-quant onefill`.

Read the relevant parts of `docs/developer-guide/design/sys-architecture.md` before
changing application boundaries. L3 owns business decisions; real order actions
use the shared L2 coordinator. Monitoring and backtesting use L1 components directly.
The product contract is `docs/developer-guide/design/sys-product-requirements.md`;
the current implementation and limitations are in
`docs/developer-guide/reference/current-status.md`.

## Documentation and development workflow

Use `docs/developer-guide/harness/index.md` as the workflow guide. Project skills
are discovered through `.agents/skills/`; each is a relative link to its sole
source under `docs/developer-guide/harness/`.

- Before designing a change, use `omnitrade-plan` and read the affected design docs.
- Before editing code, use `omnitrade-implement` and read the directory, coding, and
  naming standards under `docs/developer-guide/standards/` for the decisions involved.
- After implementation, use `omnitrade-docs-sync` to reconcile affected documentation.
- Use the documentation, naming, directory, and architecture audit skills for their
  respective checks; use `omnitrade-skill-evolve` when a workflow needs correction.

Use `/skills` to inspect available skills and `$omnitrade-plan` (or another skill
name) for explicit invocation. Natural-language selection depends on each skill's
description; verify that the relevant skill was actually read when evaluating it.

Read `docs/docs-paradigm.md` before changing documentation or introducing a new
project concept. Shared rules live in the design and standards documents; read
the sections that apply instead of reproducing them in new files. Preserve existing
worktree changes and keep edits within the requested task.

## Execution constraints

For order, recovery, or inventory changes, read the key invariants in
`docs/developer-guide/design/sys-architecture.md` and the detailed contracts in
`base-execution-reliability.md` and `base-state-machine.md` in that directory.
Persist execution facts before sending orders. Unknown execution blocks trading;
failed closes must not reopen exposure. Native order quantities and base exposure
are distinct. Cross-venue coordination uses confirmation and compensation and does
not promise atomic exchange settlement.

Keep credentials out of source, documentation, test fixtures, and tool output.
Use only public example files when documenting configuration. Ordinary validation
uses offline tests; real exchange checks require the explicitly requested scope
and the documented testnet validation procedure.

## Environment and verification

Use uv with the committed lock file:

```bash
uv sync --locked --extra dev --group docs
./scripts/verify.sh lint format arch skills
./scripts/verify.sh
```

The full gate runs lint, format, architecture, skill discovery, diagram consistency,
offline tests, and the strict documentation build. See `scripts/README.md` for
individual tools and storage conventions. Source and small persistent files belong
under `/softhome/$USER`; environments, caches, logs, and generated state belong
under `/share/$USER`. Use one project environment and a `.venv` symlink; inspect its
existing target before changing it. Never automatically move existing databases or
environments. Trading applications sharing accounts must use the same execution
ledger through an explicit runtime profile.

For diagram changes, edit the `.dot` source, run `scripts/render_diagrams.sh` for
the affected diagram, and include its generated `.svg`. Report the checks actually
run and distinguish offline results from client or live-exchange verification.
