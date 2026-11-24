# Transactional campaign CPU test fixture

This package is test infrastructure. Its file-based scores are synthetic. Its
optional composer mode exercises real mock device actions, not a model or
RoboCasa benchmark. It is not installed by `metaos-harness`.

Build and noneditable-install this wheel alongside the current `metaos-harness`
wheel into a new isolated test environment. Install `metaos-runtime` and
`metaos-mock-arm` there for the actual composition test. Do not install these
test components into historical evaluation environments.

From the repository root, with that interpreter as `TEST_PY`:

```bash
"$TEST_PY" -B -m unittest discover -s tests -p 'test_transactional_campaign*.py' -v
"$TEST_PY" -I -B -m metaos_harness.campaign_cli plan \
  --spec tests/fixtures/campaign-executor/example.harness.yaml
```

The CLI test suite includes a scheduler process exiting while its owned child
remains live with the inherited campaign flock. It verifies exclusion, then
recovers the same attempt's score without another launch. The real composer
test checks normal, cancelled and lease-expired commands and Manager shutdown.

`mode=blocked` intentionally leaves a score with unconfirmed cleanup; `mode=infra`
returns classified retryable infrastructure failure after confirmed child exit.
`crash_scheduler` and `gate` exist solely for process fault injection.
