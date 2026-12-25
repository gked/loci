---
uid: e2e00016
type: task
subtype: chore
title: E2E Review Delete
author: self
state: active
created_at: '2026-01-01T00:00:00Z'
updated_at: '2026-01-01T00:00:00Z'
archived_at: null
status: todo
tags: []
domains: []
summary: |
  A review question the spec answers with "Delete", asserting the note leaves
  the index and the rail count drops (the refresh-all-queries fix).
needs_user_review:
- item: task
  reason: Confirm this can be deleted
  added: '2026-01-05'
relations: []
references: []
---

## E2E Review Delete

The spec deletes this note from the review page and checks the count.
