# How to Contribute

This project is [Apache-2.0 licensed] and accepts contributions through
GitHub pull requests.

[Apache-2.0 licensed]:
https://github.com/ansible/metrics-service/blob/devel/LICENSE

## Certificate of Origin

By contributing to this project you agree to the Developer Certificate of
Origin (DCO). This document was created by the Linux Kernel community and is a
simple statement that you, as a contributor, have the legal right to make the
contribution. See the [DCO] file for details.

[DCO]: https://github.com/ansible/metrics-service/blob/devel/DCO

## Principles

This repository adheres to the following principles:

- Open: Contribution is always welcome.
- Respectful: See the [Code of Conduct].
- Transparent and accessible: Work and collaboration should be done in public.
  See [Governance](#governance) section for details.
- Merit: Ideas and contributions are accepted according to their merit and
  alignment with the project objectives principles.

[Code of Conduct]:
https://github.com/ansible/metrics-service/blob/devel/CODE-OF-CONDUCT.md

## How to contribute

We are very happy to receive contributions from the community in any form!

Please use a GitHub pull request to submit your contributions. If you have a
question or are unsure if a contribution is wanted, please join us in
<!--TBD-->#channel-name-here on Matrix to discuss your change or on the Ansible
forum using the TBD tag if you prefer asynchronous discussion.
Open a GitHub issue to report bugs or request features.

### SonarCloud on fork and Dependabot PRs

For PRs targeting `devel`, use the PR sidebar to request a scan:

1. Review the latest commit and confirm that **Pytest tests** passed for that
   commit. Applying the label authorizes the scanner to process that revision
   with the upstream Sonar credential.
2. In the PR sidebar, open **Labels** and select **`run-sonar`**. A maintainer
   with write access must apply the label. GitHub finds the matching Pytest
   run; you do not need to look up a run ID.
3. In the PR's checks, open **SonarCloud Code Analysis** to see the quality
   gate result. If the check does not appear, open **Actions → Request
   SonarCloud scan by label** to see whether the request was dispatched.

**New push or label applied too early?** A label already on the PR does not
trigger another scan. Review the latest commit, wait for its Pytest run to
pass, then remove and reapply `run-sonar`. Other same-repository PRs scan
automatically after Pytest.

**Manual alternative:** From **Actions → SonarCloud Static Scans (PR) →
Run workflow**, select `devel` and enter the
successful Pytest run ID (the number after `/actions/runs/` in its URL) and
the full reviewed commit SHA. The CLI equivalent is:

```sh
gh workflow run sonar_checks.yml --repo ansible/metrics-service --ref devel \
  -f pytest_run_id=RUN_ID -f reviewed_sha=FULL_REVIEWED_SHA
```

## Governance

The Metrics Service project uses the following governance model:

---
- A patch SHOULD have a minimum of 2 reviews from Members before it is merged.
- Members SHOULD NOT review/merge their own patches except in exceptional
  cases.
---
- All Contributions MUST be done using the GitHub PR process.
- Any Contributor MAY submit any patches they feel are suitable for inclusion.
- Any Contributor MAY review the patches of other Contributors.
- Any Contributor who makes correct patches, writes good reviews, who clearly
  understands the project goals, and the process SHOULD be invited to become a
  Member of the WWG.
---

(inspired by the [C4 process](https://rfc.zeromq.org/spec/42))
