# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Infrastructure changes

Never change infrastructure from the CLI (aws, kubectl, argocd, gcloud, terraform apply, etc.). Everything is IaC: Terraform in `devexp-tf-infra` (applied by Atlantis on the PR) and workloads in `devexp-argocd-apps` (synced by ArgoCD). Use the CLI only for read-only inspection; for any change, open a PR in the right repo. If something can't wait, stop and ask a human.

## Commands

### Frontend Development
```bash
cd frontend/
npm run dev          # Start development server (port 5173)
npm run build        # Production build
npm run test         # Run unit tests with Vitest
npm run test:e2e     # End-to-end tests with Mocha/Selenium
npm run lint         # ESLint with auto-fix
npm run format       # Prettier formatting
```

### Backend & Full Stack
```bash
genlayer up          # Start all services via Docker Compose
genlayer init        # Initialize project database
genlayer down        # Stop all services
docker compose up    # Alternative: start services directly
docker compose down -v  # Stop and clear data
```

### Testing
```bash
# DB/SQLAlchemy tests (dockerized, self-contained - primary backend tests)
docker compose -f tests/db-sqlalchemy/docker-compose.yml --project-directory . run --build --rm tests

# Backend unit tests (requires local venv with deps installed)
# python -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt
.venv/bin/pytest tests/unit/ -v --tb=short --ignore=tests/unit/test_rpc_endpoint_manager.py

# Integration tests (requires venv + running containers via docker compose up)
.venv/bin/gltest --contracts-dir . tests/integration/ -svv

# Frontend tests
cd frontend && npm run test      # Unit tests (Vitest)
cd frontend && npm run test:e2e  # E2E tests (Mocha/Selenium)
```

### Database Operations
```bash
# Run from backend container
docker exec -it genlayer-studio-backend-1 bash
alembic upgrade head  # Apply migrations
alembic revision --autogenerate -m "description"  # Create migration
```

## Architecture

GenLayer Studio is a blockchain development sandbox for "Intelligent Contracts" - smart contracts that can interact with LLMs. It uses a microservices architecture with Docker Compose orchestration.

### Service Architecture
- **Frontend** (Vue 3 + TypeScript): SPA on port 8080, uses Pinia stores, TanStack Query, Socket.io for real-time updates
- **Backend** (Python Flask): JSON-RPC API on port 4000, handles consensus, contract execution
- **Database**: PostgreSQL with SQLAlchemy ORM, Alembic migrations
- **WebDriver**: Selenium service for contract execution sandboxing
- **GenVM**: Custom Python VM for executing intelligent contracts with LLM capabilities

### Key Directories
- `frontend/src/stores/`: Pinia state management (simulator, contracts, accounts)
- `frontend/src/components/Simulator/`: Contract execution UI components
- `backend/consensus/`: Custom PoS consensus with LLM validators
- `backend/node/genvm/`: GenLayer Virtual Machine implementation
- `backend/protocol_rpc/`: JSON-RPC endpoint handlers
- `backend/validators/`: LLM provider integrations (OpenAI, Anthropic, etc.)
- `examples/contracts/`: Sample intelligent contracts

### Contract Development
Intelligent contracts are Python classes inheriting from `gl.Contract`:
- Use `@gl.public.view` for read-only methods
- Use `@gl.public.write` for state-changing methods
- Use `@gl.public.llm_query` for non-deterministic LLM queries
- Contracts can make web requests and interact with multiple LLM providers

### Consensus System
- Uses multiple LLM providers as validators in a custom consensus mechanism
- Supports deterministic execution (all validators agree) and non-deterministic (majority vote)
- Validator rotation using VRF (Verifiable Random Function)
- Configurable validator sets in `backend/node/base/leader_election.py`

### Frontend State Management
- **SimulatorStore**: Main store for contract execution and state
- **ContractsStore**: Manages deployed contracts and their code
- **AccountsStore**: Handles user accounts and balances
- All stores persist to localStorage via pinia-plugin-persistedstate

### API Communication
- Primary: JSON-RPC over HTTP (port 4000)
- Real-time: Socket.io for consensus updates
- Frontend uses TanStack Query for caching and state synchronization
- API client: `frontend/src/services/api.ts`

### Environment Configuration
Key environment variables (see `.env.example`):
- `POSTGRES_*`: Database connection
- `PROVIDERS_*`: LLM provider API keys
- `DEFAULT_VALIDATORS_COUNT`: Consensus participants

### Testing Approach
- Backend: pytest with fixtures in `tests/common/`
- Frontend: Vitest for unit tests, Mocha/Selenium for E2E
- Integration tests use Docker Compose test profiles
- Contract tests in `tests/integration/test_contracts/`

### Code Style
- Python: Black formatter, type hints required
- TypeScript: ESLint + Prettier, strict mode enabled
- Pre-commit hooks enforce formatting (see `.pre-commit-config.yaml`)
- Vue: Composition API with `<script setup>` syntax