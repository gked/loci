---
uid: e2e00017
type: project
title: E2E Review Node Delete
author: self
state: active
created_at: '2026-01-01T00:00:00Z'
updated_at: '2026-01-01T00:00:00Z'
archived_at: null
tags: []
domains: []
summary: |
  A project carrying a node review item, so the review-page e2e spec can answer
  a node-item question with "Delete" and assert the project leaves the index.
needs_user_review:
- item: node
  reason: Confirm this is a project
  added: '2026-01-06'
relations: []
references: []
---

## E2E Review Node Delete

The spec deletes this node-item project from the review page and checks the count.
