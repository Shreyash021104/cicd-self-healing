# Contributing

Thanks for your interest in improving Helm!

## Getting set up

1. Install Python 3.11+. No database server is needed (SQLite is the default).
2. `python -m venv .venv && source .venv/bin/activate`
3. `pip install -r requirements.txt pytest ruff`
4. `python scripts/devrun.py` and open http://localhost:8097

Or run everything in Docker: `docker compose up --build`.

## Before opening a pull request

Run lint and the full test suite. CI runs the tests on SQLite and on Postgres:

```bash
ruff check app scripts examples tests
python -m pytest -q                                            # SQLite
DATABASE_URL=postgres://localhost/deploydb python scripts/migrate.py \
  && DATABASE_URL=postgres://localhost/deploydb python -m pytest -q   # if you touched app/db.py
```

The rollout / rollback / self-healing state machine is the point of this project, so keep it
covered. The tests use **fake pods** (`app/pod.py`) so they're deterministic — new behavior should
be testable the same way, without spinning up real subprocesses.

## Guidelines

- The controller talks to replicas only through the `Pod` interface (`ready`/`alive`/`smoke`/
  `stop`). Keep it that way so the logic stays testable with fakes and runnable with real pods.
- Preserve the safety invariant: **never retire old replicas until the new set has passed both
  readiness and the smoke test.** That's what makes rollback zero-downtime.

Everyone taking part is expected to follow the [Code of Conduct](CODE_OF_CONDUCT.md).

By contributing, you agree that your contributions will be licensed under the MIT License.
