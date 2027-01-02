---
uid: aaa00004
type: task
subtype: feature
title: Setup CI pipeline
author: self
state: active
created_at: '2026-01-05T00:00:00Z'
updated_at: '2026-01-08T00:00:00Z'
archived_at: null
status: done
tags:
- python
- testing
domains:
- technology-engineering
summary: |
  Configure a continuous integration pipeline using GitHub Actions that runs
  the test suite on every push and pull request.
# Its parent is the open task aaa00001 so the derived archive-candidate review
# entry (closed + untouched >= 90 days, no active parent task) never matches
# this static, long-done fixture note and shifts review_list totals in tests.
relations:
- type: belongs-to
  uid: aaa00001
references: []
---


## Setup CI pipeline

GitHub Actions workflow configured. Runs pytest on push and pull_request events.
