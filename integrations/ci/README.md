# OmniQA in your CI

Each template starts a run for the current commit, waits for it, saves the reports and fails the build when the quality gate fails.

| System | Template |
| --- | --- |
| GitHub Actions | [github-actions/omniqa.yml](github-actions/omniqa.yml) |
| GitLab CI | [gitlab-ci/omniqa.gitlab-ci.yml](gitlab-ci/omniqa.gitlab-ci.yml) |
| Jenkins | [jenkins/Jenkinsfile](jenkins/Jenkinsfile) |
| CircleCI | [circleci/config.yml](circleci/config.yml) |
| Azure Pipelines | [azure-pipelines/azure-pipelines.yml](azure-pipelines/azure-pipelines.yml) |
| Bitbucket Pipelines | [bitbucket-pipelines/bitbucket-pipelines.yml](bitbucket-pipelines/bitbucket-pipelines.yml) |

## Set up

1. Copy `omniqa-ci.sh` to `.omniqa/omniqa-ci.sh` in your repository, and the template to the place named at its top.
2. In OmniQA, create an API key that can start and read runs.
3. Set these variables in your CI system:

| Variable | Value |
| --- | --- |
| `OMNIQA_API_KEY` | The API key. Store it as a secret |
| `OMNIQA_API_URL` | Address of OmniQA, such as `https://omniqa.example.com` |
| `OMNIQA_PROJECT`, `OMNIQA_ENVIRONMENT` | Their ids in OmniQA |
| `OMNIQA_REPOSITORY` | Optional. Id of the connected repository. Needed for results on the commit |
| `OMNIQA_CLI_PACKAGE` | Where to install the CLI from: the URL of a wheel, or `git+https://...@<commit>` |

OmniQA is not on PyPI. Do not set `OMNIQA_CLI_PACKAGE` to the plain name `omniqa`: somebody else could register it there.
Build a wheel with `python -m build --wheel` and keep it in your own package store.

If your repository is connected to OmniQA with a webhook, pushes and pull requests already start runs. Turn those triggers off in
the project's quality gate, or do not use a template. Otherwise each commit is tested twice.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | The quality gate passed |
| 1 | The quality gate failed |
| 2 | No verdict: cancelled, incomplete, or not finished in time |
| 3 | Wrong settings, or OmniQA refused the request |

The folder `omniqa-report` (`test-results` on Bitbucket) holds `junit.xml`, `report.html` and the log.

## Test after a deployment

GitHub and GitLab tell OmniQA about deployments when the environment has the same name or address there. For every other system:

1. Create a deployment trigger for the project in OmniQA. Store its URL as `OMNIQA_DEPLOY_URL` and its secret as `OMNIQA_DEPLOY_SECRET`.
2. Copy `omniqa-deployed.py` to `.omniqa/` and run `python3 .omniqa/omniqa-deployed.py` after the deployment.
   It also sends `OMNIQA_COMMIT`, `OMNIQA_BRANCH` and `OMNIQA_VERSION` if they are set.

Runs against a production environment wait until a person approves them.
