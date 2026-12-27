# Product

OmniQA answers three questions about an application: what does it do, what is broken, and is a fix good. The product
requirements document (PRD) is the source of truth; this page records how the product interprets it.

## Main workflow

1. Connect a URL, a repository, or both. Private applications are reached through the local agent.
2. Discovery visits pages in each role that has a test account and records pages, forms, controls and requests.
3. Repository analysis parses the source without running it and extracts routes, handlers, models and tests.
4. Both are joined in the application map. A feature that was only seen in source is never shown as working.
5. OmniQA generates scenarios. People can add, edit, approve and archive them.
6. A run executes the scenarios, repeats each failure, and turns it into a finding or marks it as flaky.
7. The quality gate gives a verdict, which can be returned to GitHub.
8. A fix can be proposed, tested in a sandbox, approved by a person, and opened as a pull request.

## Rules that every feature follows

- A finding states its classification, severity (impact) and confidence (strength of evidence) separately.
- "Could not be tested" is its own result. It never counts as a pass or as a defect.
- A retry that passes does not turn a failure into a pass.
- A language model is optional. Its output is marked as a hypothesis and can never confirm a defect.
- Feature, scenario, execution and source-route coverage are reported separately. None is called complete coverage.
- Production, destructive and intrusive runs wait for a person. OmniQA never merges or deploys.

## Autonomy

| Level | OmniQA may |
| --- | --- |
| Observe | Look only. It sends no request that changes data, except the sign-in |
| Test | Create and change test data in the environment |
| Repair | Also propose fixes. Opening a pull request still needs approval |
