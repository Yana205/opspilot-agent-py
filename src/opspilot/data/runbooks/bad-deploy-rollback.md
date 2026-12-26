---
id: bad-deploy-rollback
title: Error surge after a release
tags: 5xx, errors, error rate, deploy, release, rollout, rollback, regression, exception, stack trace, version, typeerror
---

# Error surge after a release

## When this applies

- The error rate jumps within minutes of a rollout completing.
- Errors share one stack trace and are tagged with the new version.
- Traffic and dependencies look normal.

## When it does not apply

- Errors started before the rollout, or pods on the old version fail too.

## Steps

1. Confirm error onset lines up with the rollout and that errors carry the new version.
2. Roll back to the previous version. Do not debug forward while customers are failing.
3. Confirm the error rate returns to baseline.
4. Keep the release blocked until the fix is verified.

## Cautions

- Check the release did not include a schema migration the old version cannot read.
- A correlation in time is a lead, not proof: read the error first.

## Follow up

- Add a canary stage and a regression test for the failing input.
