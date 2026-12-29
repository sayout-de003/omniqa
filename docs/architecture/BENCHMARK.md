# Benchmark

An exam for OmniQA: it tests applications with hidden, proven defects, and afterwards its findings are compared with a list
it never saw. This document explains the method. It claims no results; results are in the artifacts of the workflow runs.

People who work on the engine must not open `samples/`, `tests/acceptance/*manifest*` or `samples/*/tests/hidden`. An
engine that was tuned to the exam learns nothing about customers.

## Applications

| Application | Kind | Test accounts | Corrected twin |
| --- | --- | --- | --- |
| buggyshop | Inventory and orders | 3 | no |
| fernwood | Online shop: cart, coupons, stock, payment, orders, refunds | 4 | yes |
| planboard | Team SaaS: workspaces, roles, invitations, plans, projects, tasks | 4 | yes |
| harbour | Bookings and balance: availability, cancellation, transfers, report | 4 | yes |

Each is a separate Python package with seeded data, server-rendered pages, a JSON API with OpenAPI, and a README and a help
page that state its business rules. A defect is a contradiction of those rules or of common expectations; nobody has to
guess what the owner wanted. Some behaviour looks odd and is documented as intended. A finding about it is a false alarm.

### Exam and twin

`samples/<name>` is the exam variant. The twin is the same source plus `tests/acceptance/<name>_manifest.twin.patch`, which
fixes every seeded defect. The harness chooses the variant when it writes the copy that will run. There is no setting, header
or address that tells the variants apart, and their documentation is identical.

To change an application, change both variants: edit the sample, apply the patch to a copy, correct it, and write the patch
again. A patch that no longer applies fails the unit tests.

### Proofs

`samples/<name>/tests/hidden` proves every defect. The two variants run as real servers, and each proof states what the exam
does and what the twin does. Races are proven with requests that start together and meet inside the time in which a built-in
service answers, so they do not depend on luck. Phone and keyboard proofs use Chromium. CI runs all proofs on every push. The
harness leaves the directory out of the copy.

## A run

`python tests/acceptance/benchmark.py --application NAME --mode MODE` runs in GitHub Actions only.

| Mode | OmniQA receives | Runs |
| --- | --- | --- |
| `black_box` | Address and test accounts | full run, reset, repeated run |
| `white_box` | the same and the source repository | full run, reset, repeated run |
| `twin` | as `white_box`, on the corrected twin | one full run |

The connected repository is a fresh one with a neutral name and history. The manifest is opened after the last run ended. The
`Benchmark` workflow is started by hand, never by a pull request. Each application and mode is a job of its own with its own
time limit, all in parallel, and a last job adds up the results. A job without a result is named in the total and never
counted as good. CI minutes are limited: the default is `white_box` for all applications; choose `all` for a complete exam.

## Scoring

A finding matches a defect when the address and all text patterns of the defect fit. The patterns ask for the subject **and**
for what is wrong with it. In the newer manifests a finding that fits more than two defects is too vague and counts as wrong.

| Measure | Meaning |
| --- | --- |
| Recall | Seeded defects with a matching finding, in total and for technical, business, ux and data |
| Reproduction rate | Seeded defects whose finding OmniQA reproduced itself |
| Precision | Claims that match a defect, of all claims |
| False alarms on the twin | Every claim made there. Claims of a defect that is fixed are shown on their own |
| Told apart | Detections in the exam that were not also claimed on the twin |
| Rule coverage | Documented rules that a run held or violated. Knowing a rule is not testing it |
| Transition coverage | Changes of state, allowed and forbidden, that one execution really sent |
| Workflow coverage | Sequences of steps that one execution sent in this order |
| UX validity | UX findings that match a seeded defect |
| Source references | References that point into the function or line where the defect is |
| Severity | Matching findings within one level of the manifest |
| Same result twice | Scenarios with the same outcome in both runs |
| Usage per confirmed defect | Each usage meter, divided by the reproduced defects |

### Classifications

`unverified`, `flaky_test` and environment problems are not claims, as before. Newer classifications get no such pardon:

- `improvement` is counted apart when it is honest advice: severity low or info, nothing said to be broken, and not about
  behaviour that is documented as intended. Any other improvement counts as a wrong claim. An improvement never earns a
  detection; when it describes a seeded defect it is listed as understated.
- `expected_behavior` about a seeded defect counts as a wrong claim.
- `ux_concern` is a claim like any other.

The scores of buggyshop stay comparable. Its match rules, the list of classifications that are not claims, and its gate are
unchanged, and its `false_positives.precision` still counts every unmatched improvement. The newer gates use
`claims.precision`, which leaves honest advice out.

### With Claude Code

`--brain claude` lets Claude Code work on the project after the first run, as a customer would: through MCP, with the key of the app. In
`white_box` it may also read the copy of the application. It has no shell and no web, its file tools stay in that folder, and it is not
told that defects were seeded. The result then has three rows from the same run: OmniQA alone, with Claude, and after the checker, which
leaves out what the checker calls no defect. On the twin only the number of claims counts.

In GitHub Actions, choose `brain: claude`. It needs the secret `ANTHROPIC_API_KEY`, and `budget` limits what each job may spend. The gates do
not change. A specialist role stays in the guide only when it raises these numbers over at least three runs. That has not been measured yet.

### Gates

`gate.yaml` holds for buggyshop and `gate_applications.yaml` for the others. Both were chosen before any result existed; the
second file says how. A value that could not be measured fails its rule. Limits may be raised, never lowered to pass.

## Limits

- The defects were seeded by one author. They resemble real ones but are denser, and a good score here does not promise the
  same score on another application.
- Text patterns can miss a correct finding with unusual words, or accept a lucky one. Read unmatched findings by hand before
  quoting a precision. Correct a pattern only with a reason that would hold for any tool, and score all earlier runs again.
- A finding on the twin may be a real defect nobody noticed. Fix it in both variants and say so.
- Coverage is read from the requests an execution sent and from the rules in the product. A forbidden transition that was
  tried on seeded data in an unknown state is not counted.
- One run is one sample. With a language model results vary: compare at least three runs and report the range.
- The manifests are in the repository. Fairness rests on the rule above, not on a lock. Once the engine authors have read a
  manifest, that application is no longer an exam and needs new defects.

## Comparing with human testers

A comparison is only worth something when both sides have the same conditions:

1. **People:** at least three testers for each application, with a known level of experience, who have not seen the
   repository. Do not compare with one person, and report each result and not only the best.
2. **Material:** a running copy, the same test accounts and the in-app help. The source only in a separate `white_box` group.
   Neither side is told how many defects there are or that defects were seeded.
3. **Time:** the same time limit for each application, 60 minutes for example. State separately what OmniQA used in minutes
   and money, and what the testers cost.
4. **Reset:** fresh seeded data for every tester. Assign the applications in changing order, so that practice does not favour one.
5. **Reports:** the fields of a finding: address, title, expected, actual, steps, severity, classification. Enter them as
   claims and score them with the same `scoring.score`. Do not improve the wording of either side.
6. **Twin:** some testers get a twin without being told. This measures their false alarms in the same way.
7. **Judgement:** a person who does not know the source of a finding reviews all unmatched findings of both sides, in mixed
   order. Findings that turn out to be real are reported apart from recall, for both sides.
8. **Report:** recall by category, precision, false alarms on the twin, time to the first and to half of the findings, and the
   overlap: defects found only by people, only by OmniQA, and by both.
