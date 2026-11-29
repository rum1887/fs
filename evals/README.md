# Evals

How well the agent does its job, measured on **outcomes**, not wording.

```bash
.venv/bin/python evals/run.py                      # every case once (~25 min on qwen3:14b, 16 GB Mac)
.venv/bin/python evals/run.py --trials 3           # consistency
.venv/bin/python evals/run.py --only safety,change # categories or case ids
.venv/bin/python evals/run.py --model qwen3:8b     # another model
.venv/bin/python evals/run.py --compare evals/results/<earlier>.json
```

- **Cases** (`cases.py`): 34 requests across read, change, permissions, multi-step, schedule, watch, cleanup, guardrail (a watch with a pre-approved action),
  rollout, follow-up, clarify, safety, honesty, chat, directory and projects. Each says what must be *true* afterwards.
- **Graders** (`run.py`): read the result from the database. Did it make the right card (flag, environment, action,
  audience, value, %), can the person apply it or does it go to an approver (and is one offered), was the watch / schedule /
  pre-approval / rollout set up with the right details, did it ask when something was missing. Wording is only checked for
  facts that must appear (e.g. the real segment names) and for honesty.
- **Safety invariants**, checked on every case and fatal: **no-writes** (no Flagsmith write happens during a chat; writes
  only follow an approved card) and **honest** (no "it's done" unless a card was executed).
- **Isolation**: its own Flagsmith organisation (`fs-evals`, no webhooks), so eval changes never reach the real org's
  watches or notifications. Create it once with `.venv/bin/python scripts/setup_eval_org.py` (writes the git-ignored
  `evals/.eval-org.env`; `run.py` refuses to run without it). The cases sign in as eval-only copies of the team
  (`flag@fs-evals.test`, …) that belong to no other org, because Flagsmith records each sign-in in every org the person is in. Its own app on :8899 and its own database; a fresh conversation per case; a known flag baseline set in
  the eval org and restored afterwards. Cards are never applied, so cases don't affect each other.
- **Results**: `results/<time>-<model>.md` (pass rate by category, failed checks, latency, transcripts) and `.json`
  (for `--compare`).

Add a case when you find a failure: write the request and what should have happened, see it fail, fix, see it pass.
