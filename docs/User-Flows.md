---
doc_type: user_flows
version: "1.0"
last_updated: "2026-12-21"
---

# User flows

## FLOW-002 — Confirm shard compatibility

**Persona** — Test operator

**Related story** — [US-002](UserStories.md)

**Implementation plan** — [Task list](ToDos.md)

1. Read the candidate manifest and identify the selected protocol.
2. Confirm each validator image and expected genesis.
3. Run the protocol suite on the approved test shard and retain the Protocol 1 control.
4. Send the evidence record to the node release owner.

**Acceptance** — The release owner can match every result to the candidate and the tested shard.
