#!/bin/sh
# Starts an OmniQA run for the current commit, waits, saves the reports and exits by the quality gate:
# 0 passed, 1 gate failed, 2 no verdict, 3 usage or API error.
#
# Required: OMNIQA_API_KEY, OMNIQA_API_URL, OMNIQA_PROJECT, OMNIQA_ENVIRONMENT
# Optional: OMNIQA_REPOSITORY, OMNIQA_KIND, OMNIQA_COMMIT, OMNIQA_BRANCH, OMNIQA_PULL_REQUEST, OMNIQA_TIMEOUT_MINUTES,
#           OMNIQA_REPORT_DIR
set -u

for name in OMNIQA_API_KEY OMNIQA_API_URL OMNIQA_PROJECT OMNIQA_ENVIRONMENT; do
  eval "value=\${$name:-}"
  if [ -z "$value" ]; then
    echo "OmniQA: set $name in your CI settings." >&2
    exit 3
  fi
done

out="${OMNIQA_REPORT_DIR:-omniqa-report}"
mkdir -p "$out" || exit 3
rm -f "$out/exit-code"

set -- --project "$OMNIQA_PROJECT" --environment "$OMNIQA_ENVIRONMENT" --kind "${OMNIQA_KIND:-regression}" \
  --timeout-minutes "${OMNIQA_TIMEOUT_MINUTES:-60}"
[ -n "${OMNIQA_REPOSITORY:-}" ] && set -- "$@" --repository "$OMNIQA_REPOSITORY"
[ -n "${OMNIQA_COMMIT:-}" ] && set -- "$@" --commit "$OMNIQA_COMMIT"
[ -n "${OMNIQA_BRANCH:-}" ] && set -- "$@" --branch "$OMNIQA_BRANCH"
case "${OMNIQA_PULL_REQUEST:-}" in
  '' | *[!0-9]*) ;; # some systems say "false" when there is none
  *) set -- "$@" --pull-request "$OMNIQA_PULL_REQUEST" ;;
esac

# Plain sh has no pipefail, so the exit code goes through a file.
{
  omniqa run "$@"
  echo $? >"$out/exit-code"
} | tee "$out/omniqa.log"
code=$(cat "$out/exit-code" 2>/dev/null || echo 3)

run_id=$(sed -n 's/^Started run \(run_[a-z0-9]*\).*/\1/p' "$out/omniqa.log" | head -n 1)
if [ -n "$run_id" ]; then
  # A missing report must not change the verdict.
  omniqa report "$run_id" --format junit --output "$out/junit.xml" --no-gate >/dev/null || echo "OmniQA: no JUnit report." >&2
  omniqa report "$run_id" --format html --output "$out/report.html" --no-gate >/dev/null || echo "OmniQA: no HTML report." >&2
fi
exit "$code"
