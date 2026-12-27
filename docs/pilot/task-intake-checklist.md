# Pilot task intake checklist

For the pilot team. Work through this before you hand tasks to the platform. The how-to for writing one task is in the
[team guide](team-guide.md#2-writing-a-task); this page is the list of what must be true for the whole set to be accepted.

## 0. Before you write anything

- [ ] A named **owner** for the set and a named **approver** (someone other than the author) who will review it.
- [ ] One sentence on the **use case** the tasks stand for, for example "regressions in our payment-parsing helpers when we
      change the model or the prompt".
- [ ] The **sensitivity** class you expect (public, internal, confidential, restricted). Ask the operator whether the model
      provider is allowed for that class. If it is not, the tasks cannot be run, whatever else is true.
- [ ] You have the right to use the code and text in the tasks (your own, or licensed for this). Write the licence or
      ownership down; the platform records it with the dataset.

## 1. How many, and how spread out

- [ ] **Enough tasks for what you want to do.** The pilot's pull request gate is a hard gate on deterministic tests and works
      with a smaller set. A **regression** gate (comparing a change against a baseline) needs **100 or more tasks and 5 or more
      samples per task**; below that it cannot fire. Say which you are aiming for.
- [ ] Spread over the areas your team really works on, not 100 variations of one function. Tag each task (`tags:`) so you
      can see the spread.
- [ ] A mix of difficulty: some tasks a decent model passes every time, some it passes sometimes, a few it usually fails. A
      task every attempt passes, or none passes, tells you nothing.
- [ ] Python function tasks only for the pilot (`language: python`). Each task is one function that **returns** its result.

## 2. Each task

- [ ] **Real origin**: comes from a real bug, review comment or spec, not a puzzle. Say which in `owner` or tags, without
      pasting ticket text that contains customer data.
- [ ] **Prompt is complete**: exact function name and signature, the behaviour, and every edge case the tests check. The
      prompt is the only thing the model sees. If a test checks something the prompt does not say, the task is unfair.
- [ ] **Tests are hidden and deterministic**: plain `assert`s, no clock, randomness, network or files. They finish well inside
      the 10-second limit.
- [ ] **Tests do not demand one implementation**, only the behaviour. They catch the common wrong answers (off-by-one, wrong
      error type, empty input).
- [ ] **Only simple values cross the boundary**: numbers, strings, booleans, `None`, lists, dicts, tuples, sets, bytes. No
      classes, callbacks, generators, modules or checks that an argument was changed in place. Such a task scores 0.
- [ ] **A reference solution** is kept with the task (`reference:`).

## 3. Check each task by hand, then in bulk

For every task, with Docker running:

- [ ] The reference solution **passes**: `uv run evalry run task.yaml reference.py` exits 0.
- [ ] A do-nothing stub **fails**: `uv run evalry run task.yaml stub.py` exits 1. If the stub passes, the tests prove nothing.
- [ ] Run the reference three times. Same result every time, so no flaky tests.

Then for the set:

- [ ] `uv run evalry dataset-from-tasks tasks/ --out dataset.json --source "<team, month>" --author "<name>" --licence <licence>`
- [ ] Push the dataset version and run the platform's checks (`dataset-validate`, see [usage](../usage.md)). It checks on
      every version: schema, duplicates and near-duplicates, that each reference passes and each stub fails, label
      consistency, contamination screening, and a PII and secret scan. **Fix every finding, or write down why it is
      acceptable.** The approver reads these results.
- [ ] No duplicate task ids, and no two tasks that are the same task reworded.

## 4. Data and secrets

- [ ] **No production data, customer data, credentials, keys, tokens, internal hostnames or real names** in any prompt, test,
      input or reference. Use synthetic or masked values. The scan is a safety net, not a licence to be careless.
- [ ] Tasks that touch anything sensitive carry the matching `sensitivity`, never a lower one to get past the provider check.
- [ ] Tests and expected values are never sent to the model, but the **prompt is**. Read every prompt as if a third party will
      see it.

## 5. Handing over

- [ ] A person other than the author has read every prompt, test and reference (the approver, or a second reviewer).
- [ ] The dataset version is submitted for review, and the approver has the check results and the list of anything accepted
      with a reason.
- [ ] Held-out tasks, if any, are marked as such. Held-out sets are readable only by the runner service, never by the generator.
- [ ] Tell the operator when you need a **baseline run**: an approved dataset, then a full run with 5 or more samples on the
      real generator, which the approver accepts as the baseline.

## What happens next

1. The approver approves the dataset version. Only approved versions can gate.
2. The operator builds a suite from it and requests a run with at least 5 samples.
3. An approver accepts that run as the **baseline**. Later runs are compared to it, and a regression gate fires only when the
   whole confidence interval is below the threshold.
4. A task found wrong later is fixed in a **new** version. Versions never change in place.

## Common reasons a set is sent back

- Too few tasks for the gate you asked for, or all from one area.
- A stub passes, a reference fails, or a test is flaky.
- The prompt leaves out something the tests check.
- A secret, real name or customer value somewhere in a task.
- Sensitivity set lower than the content deserves.
- No named approver, or the author approved their own set.
