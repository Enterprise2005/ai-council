---
name: ai-council
description: Consult the user's local DeepSeek Harness through the AI Council MCP bridge for an independent second opinion, critique, or bounded code review. Use when the user asks DeepSeek/DSH to participate, asks multiple AIs to discuss a project, or explicitly asks for an independent local-agent review.
---

# AI Council

Use the AI Council MCP tools for an advisory response from local DSH Desktop.

## Working method

1. Inspect only enough project material to formulate a bounded question. Call `dsh_status` if availability is unknown.
2. Prefer `start_dsh` for consultations. Generate one `request_id` before submitting, supply a precise `prompt` and bounded `context`, and retain the returned `taskId`. Omit `timeout_seconds` for the 900-second total budget, or specify 10–1800 seconds; queue time counts.
3. If submission times out or its response is lost, repeat with the **same request_id and exactly the same arguments**. This recovers the existing task without calling the model again. Never switch to `consult_dsh` or generate a new ID merely because the submission response was lost.
4. Query `get_dsh_job` with `task_id=taskId` at intervals of 10–30 seconds. Do independent local work between queries where possible. A worker heartbeat is not proof of model progress. Read the final answer only when status is `completed`; `queued` and `running` are pending, and `failed`, `timed_out`, `cancelled` or `interrupted` are final failures, not review verdicts.
5. Use `cancel_dsh_job` if the user cancels or the result is no longer needed; query until terminal. Disconnecting from MCP does not cancel a background task. Never automatically restart a failed or interrupted consultation.
6. Treat the answer as advice; verify material claims against code and tests. Summarize agreements, disagreements and the decision. A single follow-up may pass the returned `sessionId` as `session_id`, with a new request ID because it is a new question.

If background tools are absent, use synchronous `consult_dsh` with an adequate timeout and explain that a bridge update/restart enables background retrieval. Do not use the fallback to repeat an already submitted background job.

## Safety

- DSH has no file, shell, Web or other tools. Provide project context explicitly; `project_path` only labels history.
- Never supply secrets, credentials, personal data or unrelated files. Stored history is redacted; the model still receives the supplied input.
- Default to one consultation and at most one follow-up. No automatic retry loop or duplicate model call after a lost response.
- Two clients using the same underlying model do not provide model diversity.
- Codex remains responsible for all mutations and verification.
