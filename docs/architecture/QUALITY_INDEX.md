# The quality index

One number from 0 to 100 for one run, and the facts behind it. `modules/quality/scoring.py` computes it from stored results
when a run ends. No model takes part.

**The weights, the minimum numbers of checks, the losses and the caps below are a judgement. They are not calibrated: nobody
has compared them with what happened after real releases.** Use the index to see where to look and to compare versions that
were tested in the same way. Do not read 85 as "85% correct".

## Rules it keeps

1. Not tested is never passed. What was not tested adds 0. A check that did not run never gives a higher index than the same
   check passing. A check that runs and fails can lower the index, because then something new is known.
2. With too little tested there is no number: `index` is null, and `note` says why.
3. A finding that the second look rejected, advice, and intended behaviour do not count. Findings with one cause count once.
4. An open serious defect cannot be hidden by many passes.

## Weights

| Part | Weight | Checks needed for full depth |
| --- | --- | --- |
| Functional | 15 | 10 |
| Business logic | 15 | 5 |
| Security | 15 | 5 |
| Data integrity / Reliability | 6 / 6 | 3 / 3 |
| User experience | 12 | 3 |
| Visual | 8 | 3 |
| Performance | 8 | 3 |
| Accessibility | 7 | 3 |
| Integration | 5 | 3 |
| Regression coverage | 3 | none |

Data integrity and reliability share 12. Two of the 12 dimensions have no weight: **exploration**, because its results
already appear in the dimension of what it found, and **fit for its purpose** (`product`), because only people can judge it.
Both are shown with a status. Regression coverage is not a dimension: it is the share of this run's scenarios that could be
compared with an earlier run. A project can set its own weights.

## What counts as a check

- A scenario counts in one dimension, by its category. With a business rule it counts as business logic, unless it is about
  security, accessibility, visual quality, performance or usability. API contract tests count as integration.
- A page audit counts once per page and kind. Security headers count once.
- A database check, load test or code scan counts once. A load test without thresholds has judged nothing.
- Blocked, cancelled, skipped, quarantined and flaky scenarios have no result. So do failures that the second look rejected
  or traced to one common cause, such as a broken sign-in.

## Formula

For each part:

    coverage = (checks with a result / planned checks) x min(1, checks with a result / checks needed) x breadth
    passes   = risk weight of passed checks / risk weight of checks with a result
    defects  = product over open defects of (1 - loss x certainty)
    score    = 100 x min(passes, defects)

- Breadth is the share of known features (functional) or of known, checkable business rules (business logic) that were
  tested. When none are known it is 0.5, because then nobody knows what is missing. It is 1 for the other parts.
- Risk weight: critical 8, high 4, medium 2, low 1, info 0.5.
- Loss: critical 0.6, high 0.3, medium 0.1, low 0.03, info 0. Certainty by confidence: high 1, medium 0.6, low 0.3.
- The minimum, not the product, because a failed check and the finding it led to are one fact.
- All open findings of the project count, also those from before this run and from another environment.
- Regression: coverage = compared scenarios / scenarios of the run; score = share of them that did not break.

Together:

    coverage = sum(weight x coverage) / sum(weight)
    index    = sum(weight x coverage x score) / sum(weight)

- `index` is null when coverage is below 0.3 or no functional check gave a result.
- With an open confirmed defect the index is at most 50 (critical) or 80 (high).

Technical correctness (functional, security, data integrity, reliability, performance, integration), business correctness
(business logic) and user experience (user experience, visual, accessibility) use the same formula, minimum and caps on their
own parts.

## Status of a dimension

| Status | When |
| --- | --- |
| issues_found | An open defect, supported usability concern or wrong setting, above info |
| verified | Coverage at least 0.9, nothing failed or flaky, no possible defect open, no critical check blocked |
| partially_tested | Something gave a result, but not enough for the above |
| blocked | Checks were planned and none gave a result |
| not_tested | Nothing was planned |

`verified` is never given to `product`. Every status has reasons in plain words, and counts.

## Worked examples

**Nothing ran.** Every coverage is 0. Coverage 0, index null. All dimensions are `not_tested`.

**Everything was blocked.** 20 scenarios planned, none with a result. The same numbers as above, but the status is `blocked`
and the reasons say why.

**Part of it was tested.** Functional: 20 planned, 12 passed, 8 blocked, 6 of 10 features. Security: 5 of 5 passed. Four pages
passed the accessibility, speed and layout checks, and had no approved pictures to compare with.

| Part | Coverage | Score | Weight x coverage x score |
| --- | --- | --- | --- |
| Functional | 12/20 x 1 x 6/10 = 0.36 | 100 | 5.4 |
| Security | 1 | 100 | 15 |
| Accessibility | 1 | 100 | 7 |
| Performance | 1 | 100 | 8 |
| Visual | 4/8 = 0.5 | 100 | 4 |
| The rest | 0 | none | 0 |

Coverage 0.394, index 39.4. Everything that ran passed, and still most of the product was not shown to work.

**One critical defect among many passes.** Functional: 39 scenarios of medium risk passed, one of critical risk failed twice.
Every other part is fully tested and clean. Passes: 78 / 86 = 0.907. Defects: 1 - 0.6 = 0.4. The functional score is 40. The sum
is 100 - 15 x 0.6 = 91. The critical defect limits the index to **50**.

## Readiness

The index never decides about a release. The readiness policy does (`modules/quality/readiness.py`): separate rules, each
`pass`, `fail` or `unknown`. `ready` is true only when every rule passes, false when one fails, and null when one is unknown.
A quality gate can require it with `require_readiness`, or a minimum index with `min_quality_index`. Both are off by default.
