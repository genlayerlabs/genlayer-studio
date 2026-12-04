# AGENTS.md

Rules for anyone, human or agent (including Legatus), opening pull requests in
genlayer-studio. Owner: Daniel (@danieljrc888), DevExp. Review routing lives in
`.github/CODEOWNERS`.

## Where new work goes

- Base branch: the branch named in `support/ci/ACTIVE_DEV_BRANCH` (currently
  `v0.123-dev`). Read the file rather than trusting this line.
- Do not target `main`. It is a static alias; PRs opened against it are
  retargeted automatically by `retarget-main-prs.yaml`.
- Target a stable branch (`v0.121`, `v0.123`) only when the ticket says so.
  Stable branches require the cross-repo `E2E Tests` check.
- Branch model in full: `docs/BRANCHING.md`.

## Pull request format

- Title: Conventional Commits, `<type>(<optional scope>): <summary>`. Allowed
  types: `feat`, `fix`, `docs`, `test`, `ci`, `refactor`, `perf`, `chore`,
  `revert`. Example: `fix(rpc): return legacy status string`.
- Body: fill `.github/pull_request_template.md` (What, Why, Testing done).
  Link the Linear ticket.
- One topic per PR. Squash merge.

## Build and test

All commands run from the repo root of a clean checkout, Python 3.12, Node 24.
None of them need personal credentials.

| What | Command |
| --- | --- |
| Backend lint | `pip install ruff==0.15.22 && ruff check` |
| Backend unit tests | `pip install -r backend/requirements.txt pytest-xdist && pytest tests/unit -n auto` |
| DB tests (Docker) | `docker compose -f tests/db-sqlalchemy/docker-compose.yml --project-directory . run --build --rm tests` |
| Frontend type check + unit tests | `cp -r examples frontend/src/assets/examples && cd frontend && npm ci && npm run type-check && npm run test:unit` |
| Explorer | `cd explorer && npm ci --ignore-scripts && npm run test:fee-accounting && npm run lint && npm run build` |
| Contract lint | runs in CI (`genvm-lint.yml`) on changes under `examples/contracts/` and `tests/**/contracts/` |

Before opening a PR, run at least backend lint, backend unit tests and, if you
touched `frontend/`, the frontend tests. Formatting: `pre-commit run --all-files`
(Black for Python, Prettier + ESLint for the frontend).

Integration tests (`tests/integration/`, CI jobs `test` and `test-gasless`) and
load tests (`Load Tests`) need the full Docker stack and an LLM provider key, so
they run in CI only. Do not try to reproduce them locally with someone's key.

## CI checks

PR checks that start on their own: `Unit Tests / frontend`,
`backend-unit-tests`, `Backend lint`, `Explorer Unit Tests`, CodeQL,
branch policy.

Heavy checks (`test`, `test-gasless`, `db-integration-test`, `Load Tests`) run
when the PR is opened, when it is approved, or on any push while the PR carries
the `run-tests` label. A push to an open PR without that label does not re-run
them, so add `run-tests` before pushing follow-up commits.

## Do not touch without the owner

Legatus must not merge PRs that change these paths; leave them for a person
(CODEOWNERS routes them to the owner):

- `.github/` (CI, release and branch automation)
- `support/ci/`, `docs/BRANCHING.md` (release train)
- `docker/`, `docker-compose*.yml`, `nginx/`, `traefik/` (images and the
  hosted Studio deployment)
- `backend/database_handler/migration/` (Alembic migrations run against hosted
  databases)
- `requirements*.txt`, `backend/requirements.txt`, `frontend/package.json`,
  `frontend/package-lock.json`, `flake.nix`, `flake.lock`,
  `third_party/genvm/version` (dependency and GenVM version pins)

Never commit `.env`, API keys or provider credentials.

## Layout

- `backend/`: Python services. FastAPI app in `asgi.py`; consensus in
  `backend/consensus/`, JSON-RPC in `backend/protocol_rpc/`, GenVM integration
  in `backend/node/genvm/`, DB models and Alembic in `backend/database_handler/`.
- `frontend/`: Vue 3 + TypeScript (Vite). Pinia stores in `src/stores/`,
  Vitest specs in `test/unit/`.
- `explorer/`: Studio explorer UI.
- `tests/`: `unit/`, `db-sqlalchemy/`, `integration/`, `load/`, shared fixtures
  in `tests/common/`.
- `examples/contracts/`: sample intelligent contracts.
- `hardhat/`: Solidity used by the Hardhat profile.

## Style

- Python 3.12, Black, type hints. Name tests `test_<feature>.py` next to the
  scope they cover.
- Vue: Composition API with `<script setup>`; PascalCase components, camelCase
  stores and utilities.
- Commit messages follow the same Conventional Commits rule as PR titles.
