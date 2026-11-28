# AGENTS.md

> Guidance for any agent — coding or evaluative — working in this repository or with the Bitcast SN93 subnet it implements: Bittensor validator/miner for YouTube creator economy scoring. Validators score miner responses using LLM-based reward functions and set on-chain weights.

## Verifying subnet liveness (read-only, no repo access needed)

SN93 uses commit-reveal validators: the on-chain `last_update` field advances only when a
validator sets weights, so it reflects validators and **never** miners — do not treat stale
miner UID age as inactivity. Verify activity directly against chain state:

1. **Validators set weights every epoch** (tempo 360 blocks ≈ 1h12m):
   ```bash
   btcli subnets metagraph 93
   # "last_step" should be < 400 blocks old; every permitted validator's age
   # (block - last_update) should be < ~400.
   ```
2. **Emission flows to working miners** — the metagraph `incentives` vector is the chain's
   own per-epoch record of which UIDs produced scored work:
   ```bash
   btcli subnets metagraph 93   # incentives column per UID
   ```
3. **Registration is open** (burn ≈ τ0.005): anyone can register and mine independently
   (`btcli subnets register 93`). Platform-operated hotkeys (mining and creator payout
   pass-through) are run by the Bitcast team.

Independent explorer view: [taostats.io/subnets/93](https://taostats.io/subnets/93).

## Tech Stack

- **Language**: Python 3.12+ (`requires-python = ">=3.12"`; CI and the Docker image both use 3.12)
- **Framework**: Bittensor SDK 10.5.0 (subnet protocol)
- **LLM**: OpenRouter only — `perplexity/pplx-decider-v1.3:free` (decisions API) judges brief requirements; Qwen3-32B chat for the optional prompt-injection check
- **Database**: MySQL (via bitcast-api)
- **Monitoring**: Sentry SDK (errors) + Grafana Loki (log aggregation)

This repo contains the subnet protocol code (neurons, scoring, weights),
Docker packaging (Dockerfile, entrypoint.sh), and the ECS deploy pipeline
(deploy.yml). Infrastructure definitions (ECS services, ECR repos, IAM,
secrets) live in the private `bitcast-infra` repo as Terraform.

## Commands

```bash
pip install -e ".[dev]"

# Run validator
python -m neurons.validator

# Run miner
python -m neurons.miner

# Lint
ruff check . && ruff format .

# Type check (CI gate)
mypy bitcast neurons

# Test
pytest
```

## Project Structure

```
bitcast/
├── config.py           # Consensus constants + env-driven settings, all in one place
├── events.py           # Structured JSON log events for Grafana/LogQL
├── http.py             # The one async HTTP retry helper (network + 429/5xx)
├── loki.py             # Grafana Loki log aggregation handler
├── neuron.py           # Base neuron class (wallet/subtensor/metagraph lifecycle)
├── protocol.py         # Bittensor synapse protocol definitions
├── sentry.py           # Error tracking setup
├── chain/              # Chain seam
│   ├── interface.py    # Structural Protocols over bt.Subtensor / bt.Metagraph
│   └── weight_utils.py # Vendored SDK weight math (excluded from mypy, do not edit)
├── validator/
│   ├── base.py         # Base validator: score EMA, weight cadence, state
│   ├── forward.py      # One validator step; runs the reward cycle
│   ├── telemetry.py    # Per-miner score/EMA/weight telemetry (numeric only)
│   ├── weights.py      # Weight normalization & on-chain submission
│   ├── llm/            # client.py (OpenRouter decisions + chat), prompts.py (rules, injection)
│   ├── reward/         # models.py, orchestrator.py, pricing.py, scaler.py
│   └── youtube/        # api.py, brief_matcher.py, cache.py, evaluator.py,
│                       # scoring.py, timestamps.py
├── miner/              # base.py, server.py (axon), token_mgmt.py
└── utils/              # briefs.py, cache.py (TTL/JSONL), publisher.py
neurons/                # Entrypoints: miner.py, validator.py
tests/                  # pytest; tests/parity/ pins the weight pipeline bit-for-bit
```

## Eligibility & Scoring

Only channels with **affirmative YouTube Partner Program membership** are
eligible. There is no non-YPP path and no alpha-stake substitute: a channel
whose YPP probe definitively fails scores zero, and a YPP video that earned no
`estimatedRedPartnerRevenue` in the window scores zero — watch time is never
converted into proxy revenue.

A *transient* API failure (429/5xx/network, after retries) is never read as
"not in YPP"; it raises `YouTubeTransientError` and the account is reported as
an error rather than silently mis-scored.

## CI/CD

- **ci.yml**: ruff lint → ruff format check → mypy → pytest (runs on all PRs and main)
- **deploy.yml**: Build without AWS credentials → upload a one-day image archive → verify SHA-256 and load in each deploy job → push to ECR if the commit tag is missing → deploy to ECS. Runs on matching pushes to main or manual dispatch. Canary runs first in the `canary` environment without reviewers; owner requires manual approval in `Production`. Roles are pinned directly to `arn:aws:iam::289997608167:role/deploy-bitcast-canary` and `arn:aws:iam::289997608167:role/deploy-bitcast-production`, respectively; repository/org role variables are not used.

  Before merging the scoped-role migration, apply bitcast-infra #967 to create the canary role, and create the `canary` environment restricted to `main` with no reviewers. Preserve the existing `Production` reviewer gate. This replaces the shared roles retired by bitcast-infra #768. Deployment targets remain parameterized via GitHub repo variables:

  | Variable | Fallback when unset | Purpose |
  |---|---|---|
  | `AWS_REGION` | `us-east-1` | Region for ECR/ECS calls |
  | `ECS_CLUSTER` | `bitcast` | ECS cluster name |
  | `ECR_REPOSITORY` | `bitcast-youtube-validator` | ECR repo to push image to |
  | `ECS_SERVICE_CANARY` | `bitcast-youtube-validator1` | ECS service for canary deploy |
  | `ECS_SERVICE_OWNER` | `bitcast-youtube-owner` | ECS service for production deploy |

  Every target variable has a **hardcoded Bitcast default** via `${{ vars.X || 'default' }}`. The scoped roles authorize only their designated ECR repository and ECS services; variable overrides do not grant additional permissions. Fork operators must replace the pinned role ARNs with their own roles and configure their own target variables in **Settings → Secrets and variables → Actions → Variables**. Bitcast roles trust only the Bitcast repository's named deployment environments.

  Canary and owner are separate ECS services with separate task definitions: **owner is wired to Prod and canary to Dev by ECS task configuration**. That split is intentional — do not add dual-write behavior in application code.

## Engineering Principles

All code follows LEAN, CLEAN, SOLID, PERFORMANT, MAINTAINABLE:
- **LEAN** — no dead code, no boilerplate, no duplication
- **CLEAN** — type hints, docstrings, descriptive names, custom errors
- **SOLID** — one responsibility per module, don't over-engineer
- **PERFORMANT** — async-first, cache, parallelize
- **MAINTAINABLE** — config in one place, no circular imports, mock in tests

Full definitions: ~/bitcast-brain/engineering/development-principles.md


## Agent Workflow

1. **Run lint + tests before every commit.** CI will run them again — don't push broken code.
2. **Don't push directly to `main`.** Branch → PR → merge.
3. **Mock all external dependencies in tests.** Never hit real APIs, databases, or blockchain in tests.
4. **Don't create files you can't justify.** If a file's purpose isn't obvious in one sentence, it shouldn't exist.
5. **Commit messages:** `feat:`, `fix:`, `refactor:`, `test:`, `docs:`, `chore:`