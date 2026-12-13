# Seed suite: 107 Python function tasks

A starter suite that is big enough for a regression gate (the platform needs 100 tasks) so the whole pipeline can run on real
tasks before a team has written its own. Every task is synthetic, written for this repository, and licensed with it (Apache-2.0).

| | |
| --- | --- |
| Tasks | 107, tier 1 (one function each), Python |
| Areas | strings, lists, math, dicts, parsing, dates, recursion, searching, matrix, bits, validation, transform |
| Difficulty | tagged `difficulty:easy`, `difficulty:medium` and `difficulty:hard` |
| Each file | `id`, `prompt`, hidden `tests`, a `reference` solution, tags `category:*`, `difficulty:*`, `seed`, sensitivity `public` |

## What it is for, and what it is not

- **For** exercising the platform end to end, and for noticing a regression when you change a prompt, a model or an agent: the
  same generator before and after, compared by a regression gate against an approved baseline.
- **Not** for ranking models, and not for deciding whether a model is good. The tasks and their reference solutions are in a
  public repository, so a model may have seen them; a score on this suite can be inflated by memorisation, and a drop can be real
  while a high score proves little. Put your team's own private tasks in a suite of their own for anything that matters.
- **Not** representative of your code: small standalone functions, no I/O, no libraries, one language.

## Using it

```
EVALRY_TOKEN=... uv run evalry suite-push suites/seed-python --api https://api.internal --project app --version seed-1
```

The suite version can never change afterwards: add or fix tasks, then push a new version. Then request runs of it with at
least 5 samples (`POST /run-requests`, `"samples": 5`), approve one as a baseline, and gate later runs against it.

## How it is checked

`tests/unit/tasks/test_seed_suite.py` (no Docker) checks the size, the spread over areas and difficulties, that every
reference passes its tests, that a do-nothing stub **fails** them (so no test is vacuous), that each prompt names its function, and
that no prompt pastes a test. `tests/sandbox/test_seed_rpc.py` runs every reference and stub through the real two-container
`rpc` sandbox (all 107 with `EVALRY_SEED_FULL=1`), and `tests/sandbox/test_seed_regression.py` runs a baseline and three candidates
through the API, the workers and the regression gate.

Tests call functions by name with JSON-friendly values, which is what `rpc` isolation needs: no classes, generators or callbacks.
