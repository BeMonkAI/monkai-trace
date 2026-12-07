# Changelog

All notable changes to monkai-trace-python will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed
- **OpenAI Agents: async flush no longer blocks the event loop or drops records**: `MonkAIRunHooks` uploads in a worker thread, keeps records appended during the upload, and puts chunks that failed with a transient error back in the buffer for the next flush (capped at 1000 records). Chunks rejected with a 4xx are still dropped and logged as lost. `__del__` no longer schedules an upload: it warns to call `await hooks.flush()`. (#72)

## [0.13.1] - 2026-10-28

### Fixed
- **OpenAI Agents: no spurious `No user message captured` WARNING after a handoff**: the agent that receives a handoff no longer warns when the first agent of the turn already captured the user message. A turn with no user input at all still logs the WARNING. (#69)

## [0.13.0] - 2026-10-28

### Added
- **OpenAI Agents: function tool arguments in the trace**: the "Calling tool: <name>" message now carries `tool_calls=[{"name", "type": "function_call", "id", "arguments"}]`, with the arguments the agent sent (parsed JSON, or the raw string if not JSON). Arguments go through the same anonymization as message content before upload. Opt out with `MonkAIRunHooks(..., capture_tool_arguments=False)`. SDK versions that do not pass a `ToolContext` keep the name-only message. (#67)

### Fixed
- **OpenAI Agents: failed batch upload is no longer logged as `INFO Uploaded 0 records`**: each failed chunk is logged as a WARNING with the error and namespace, plus how many records were lost. An unregistered namespace gets an actionable hint (register it in the Hub panel or via `POST /namespace/register`). (#66)

## [0.12.0] - 2026-10-27

### Added
- **`MonkAIClient.upload_topology(namespace, topology)`** (and on `AsyncMonkAIClient`): sends the declared agent topology of a namespace (e.g. AtendentePro's `export_network_topology()`, `schema_version` 1) to `POST /v1/topology/upload`, so the Hub can compare it with the topology observed in traces. Re-uploading an unchanged topology is a no-op (`changed: false`). (#60)

## [0.11.2] - 2026-10-27

### Added
- **OpenAI Agents: `MonkAIRunHooks.metadata`**: read-only property returning a copy of the metadata set by `set_metadata()`, or `None`, so consumers no longer read the private `_metadata`. (#63)

## [0.11.1] - 2026-10-22

### Fixed
- **No pydantic deprecation warning on import**: `Transfer` used a class-based `Config`, which emitted `PydanticDeprecatedSince20` on every import of the package and breaks on pydantic v3. It now uses `model_config = ConfigDict(...)` with the same options. (#61)

## [0.11.0] - 2026-10-05

### Added
- **OpenAI Agents: `MonkAIRunHooks.set_metadata()`**: sends `metadata` on every record of the turn (handoff records included), e.g. an experiment label (`{"label": ..., "variant": ...}`). `set_metadata(None)` clears it. (#58)

## [0.10.2] - 2026-10-04

### Fixed
- **OpenAI Agents: `model` is the model id, not a repr**: when `Agent.model` was a Model object (`LitellmModel`, or `OpenAIChatCompletionsModel` / `OpenAIResponsesModel` with a custom client), the record got `str(obj)` (`<agents...LitellmModel object at 0x...>`), so the Hub could not group or price it. The id now comes from the object's `.model`; `LitellmModel` drops the provider prefix (`anthropic/claude-sonnet-4-5` → `claude-sonnet-4-5`); unknown objects send `null`. String models pass through unchanged.
- **OpenAI Agents: handoff turns attribute tokens per agent**: a Triage → Specialist turn emitted one record tagged with the specialist, carrying the run's cumulative usage, so the triage agent's tokens were billed to the specialist's model. Usage is now collected per agent from `on_llm_end`; each agent that handed off gets its own record (its name, model and tokens, same `session_id`, a single `assistant` handoff message so the Hub does not count it as a human turn) before the final agent's record, which keeps the full conversation and transfers with only its own tokens. Turns without handoff, and SDKs that never call `on_llm_end`, produce the same record as before.

## [0.10.1] - 2026-10-01

### Fixed
- **Codex/Grok hooks upload the turn that just ended on `Stop`**: Grok runs its `Stop` hook before it logs `turn_completed` (and Codex may not have flushed `task_complete` yet), so 0.10.0 held the turn back until the next prompt or `SessionEnd`; a one-prompt session uploaded nothing. Codex and Grok hooks now flush the trailing turn on every event; offsets keep a later `SessionEnd` from duplicating it. Claude Code is unchanged. (Issues #52, #53)

## [0.10.0] - 2026-10-01

### Added
- **Codex CLI auto-trace**: `monkai-trace install-hook --assistant codex` registers `Stop` + `SessionEnd` in `~/.codex/hooks.json`; `monkai-trace codex-hook` uploads each finished turn of the rollout (`source="codex"`) with model, tool calls, repo/branch metadata and exact tokens (uncached input, cached input as `memory_tokens`, output). Injected context (AGENTS.md, environment context, developer messages) is not sent. New `CodexTracer` / `run_codex_hook`. (Issue #52)
- **Grok CLI auto-trace**: `monkai-trace install-hook --assistant grok` writes `~/.grok/hooks/monkai-trace.json`; `monkai-trace grok-hook` uploads each finished user turn (`source="grok"`) from the append-only `updates.jsonl`. Grok logs no input/output split, so tokens are estimated from the growth of the context size and flagged with `metadata.tokens_estimated`. New `GrokTracer` / `run_grok_hook`. (Issue #53)
- `uninstall-hook` takes the same `--assistant`; Claude Code stays the default.

## [0.9.3] - 2026-09-29

### Added
- **`ConversationRecord.metadata`**: optional free-form dict sent as `metadata` on `POST /records/upload`, for integration-specific context. (Issue #49)
- **Claude Code hook sends where each turn ran**: `metadata` carries `repo` (`org/name` from the git remote), `project` (repository folder; worktrees under `.claude/worktrees/` resolve to the parent repo), `branch`, `entrypoint` (`cli` = interactive, `sdk-cli` = automation) and `client_version`. Repo and branch are resolved per turn, since sessions often start in `$HOME` and move into repos mid-way. The absolute working directory and any credentials in the remote URL are never sent; git runs with a 2s timeout and a failure only drops those fields. (Issue #49)

## [0.9.2] - 2026-09-29

### Fixed
- **OpenAI Agents: anonymous users no longer share a session**: without `set_user_id()` (or `context.user_id`), every run used the `anonymous` key, so different people talking within the inactivity window got the same `session_id` and showed up as one conversation in the Hub. Each anonymous run now gets its own `{namespace}-anonymous-<uuid>` session (handoffs inside the run keep it) and a one-time warning recommends `set_user_id()`. Runs with a user id are unchanged. (Issue #47)
- **LangChain: sessions rotate on inactivity**: `MonkAICallbackHandler` kept one uuid until `reset_session()`, turning the whole process into a single endless session. It now uses `SessionManager` like the other integrations; new optional `inactivity_timeout` (default 120s) and `session_manager` params. Session ids follow the `{namespace}-{key}-{timestamp}` format. (Issue #46)
- **`[openai-agents]` extra installs**: it pointed to `openai-agents-python`, which does not exist on PyPI; now `openai-agents`.

### CI
- The OpenAI Agents and LangChain integration suites run in CI again (they were ignored for missing deps); fixed `test_token_segmentation`, which read `stdout` instead of the log.

## [0.9.1] - 2026-09-28

### Fixed
- **Claude Code hook sends the real turn time**: each record now carries `inserted_at` from the transcript timestamp; the server used to stamp upload time, misdating any backfill. (Issue #44)
- **Offsets no longer wiped by parallel sessions**: `offsets.json` is written under an exclusive lock and replaced atomically. A torn read used to make the hook "start fresh" and overwrite every other session's offset, re-uploading whole sessions as duplicates. (Issue #44)
- **Failed uploads are retried instead of lost**: the offset only advances up to the first failed chunk, so the next `Stop`/`SessionEnd` resends it. (Issue #44)

### Docs
- `POST /records/upload`: documents `inserted_at`, `model` and how the Hub groups sessions by `session_id` (companion of monkai-agent-hub#106).

## [0.5.0] - 2026-04-28

### Added
- **Per-tenant custom anonymization rules (Phase 2 SDK)**: New `RulesClient` (under `monkai_trace.anonymizer`) fetches `{toggles, custom: [{name, pattern, replacement}], version}` from the Hub at `GET /v1/anonymization-rules` and caches the document in process memory with a configurable TTL (default 300s). Both `MonkAIClient` and `AsyncMonkAIClient` accept opt-in `rules_url=` (or a pre-built `rules_client=`) — when set, the upload pipeline runs the baseline first, then applies tenant-defined custom regex on top, and stamps `anonymization_version=N` on the outbound payload so the edge function can detect drift and re-apply server-side. (Issue #8)
- **Baseline class toggles**: When the rules document carries `toggles: {<class>: false}` (e.g. `{"email": false}`), the SDK skips that baseline class on outbound content. Lets a B2B tenant preserve emails (or other classes) without forking the SDK.
- **`MonkAIAnonymizerNotReady` exception**: Raised when `RulesClient.get()` has never succeeded — the upload pipeline blocks instead of transmitting raw content. After the first success, transient fetch failures fall back to the cached document and emit a warning log.

### Compatibility
- Default behaviour unchanged from 0.4.0: clients constructed without `rules_url=` (or `rules_client=`) skip the fetch entirely, run baseline-only redaction, and do not stamp `anonymization_version` on payloads.

## [0.4.0] - 2026-04-28

### Added
- **Baseline PII anonymization**: New `BaselineAnonymizer` (under `monkai_trace.anonymizer`) automatically redacts CPF, CNPJ, email, Brazilian phone, credit card (Luhn-validated), IPv4/IPv6, and RG from string `content` fields before transmission. Wired into both `MonkAIClient` and `AsyncMonkAIClient` via a new `_serialize_record` site that all upload paths converge through. (Phase 1 SDK)
- **Server dedup observability**: New `strict_dedup` constructor flag on both clients (default `False`) plus a helper that inspects every upload response. Drops emit a `WARNING` log; in strict mode they raise the new `MonkAIRecordDiscardedError` (extends `MonkAIAPIError`) carrying `dropped_count`, `inserted_count`, `total_received`. The batch path (`upload_records_batch`) now propagates the strict-mode exception instead of swallowing it into a `failures` dict. (Fix 2 of dedup incident — `BeMonkAI/monkai-agent-hub#2`)
- **Bot Framework integration helper**: New `monkai_trace.integrations.bot_framework.infer_channel(payload)` translates a Microsoft Bot Framework activity's `channelId` (`msteams`, `directline`, `webchat`, `emulator`) into the channel string MonkAI's dashboard expects. Unknown values pass through lower-cased; missing returns `"unknown"`. (Fix 3 of dedup incident)

### Changed
- `aiohttp>=3.9` is now declared as a runtime dependency (was previously imported by `AsyncMonkAIClient` but not listed — fresh installs would `ImportError`).

### Limitations / known gaps
- `BaselineAnonymizer` only redacts when `msg["content"]` is a `str`. Tool-use messages (Anthropic/OpenAI structured `content` blocks) currently bypass redaction. Tracked at `BeMonkAI/monkai-trace#3` for Phase 1.5.

## [0.2.16] - 2026-02-12

### Changed
- CI: Publish workflow updated (setup-python@v5, checkout@v4).
- Version bump for PyPI release.

## [0.2.13] - 2026-02-12

### Added
- **Programmatic Data Export**: New methods for querying and exporting conversation records and logs
  - `query_records()` - Query records with filters (namespace, agent, date range, pagination)
  - `query_logs()` - Query logs with filters (namespace, level, date range, pagination)
  - `export_records()` - Export records to JSON or CSV files with automatic server-side pagination
  - `export_logs()` - Export logs to JSON or CSV files with automatic server-side pagination
- New REST API endpoints: `/records/export` and `/logs/export` for bulk data extraction
- New example: `examples/export_data.py` demonstrating query and export workflows
- New documentation: `docs/data_export.md` with complete export guide

## [0.2.10] - 2025-12-14 ✅ STABLE RELEASE

### Fixed
- **Critical fix for internal tools with batch_size=1**: The `on_agent_end` hook was calling `_flush_batch()` immediately when `batch_size=1`, BEFORE `_capture_internal_tools_from_result()` could add internal tools to the record. This caused internal tools (web_search, file_search, etc.) to never be included in uploaded records.
- **JSON serialization fix for sources**: `ActionSearchSource` and other Pydantic objects from OpenAI SDK were not JSON serializable, causing upload failures with error "Object of type ActionSearchSource is not JSON serializable".

### Added
- **`_skip_auto_flush` flag**: New internal flag to prevent `on_agent_end` from auto-flushing when using `run_with_tracking()`. This ensures internal tools are captured before flush.
- **`_serialize_to_dict()` method**: New helper method to recursively serialize Pydantic objects, dataclasses, and other complex types to JSON-serializable dictionaries. Handles `model_dump()` for Pydantic models with fallbacks for other types.

### Changed
- `run_with_tracking()` now sets `_skip_auto_flush=True` before running and resets it in the `finally` block.
- `on_agent_end` now checks `_skip_auto_flush` flag before auto-flushing, ensuring `run_with_tracking()` controls the flush timing.
- `_parse_internal_tool_details()` now uses `_serialize_to_dict()` for sources and results to ensure JSON serialization.

### Technical Details
The fix addresses the following execution order issue:
```
# BEFORE (v0.2.9 - broken with batch_size=1):
1. Runner.run() calls on_agent_end internally
2. on_agent_end adds record to buffer AND flushes (buffer now empty)
3. _capture_internal_tools_from_result() called - buffer is empty, tools lost!

# AFTER (v0.2.10 - fixed):
1. run_with_tracking() sets _skip_auto_flush=True
2. Runner.run() calls on_agent_end
3. on_agent_end adds record to buffer (no flush due to flag)
4. _capture_internal_tools_from_result() adds internal tools to record
5. finally block flushes with complete record including internal tools
```

### Notes
- v0.2.5-v0.2.9 had various issues with internal tool capture timing and serialization
- Users should upgrade to v0.2.10 for reliable internal tool capture with sources
- `batch_size=1` is now fully supported and recommended for real-time monitoring

## [0.2.9] - 2025-12-14

### Fixed
- **Critical fix for internal tools capture**: Moved `_capture_internal_tools_from_result()` to execute BEFORE `_flush_batch()`. Previously, internal tools were captured AFTER flush, meaning the buffer was already cleared and internal tool messages were never saved.
- This ensures `web_search`, `file_search`, `code_interpreter`, and `computer_use` tool calls are correctly included in uploaded records.

### Changed
- Internal tool capture now happens in both main try block and ImportError fallback, ensuring coverage for all SDK versions.
- Flush now correctly happens AFTER internal tools are added to the buffer.

### Notes
- v0.2.5-v0.2.8 had various issues with internal tool capture timing
- Users should upgrade to v0.2.9 for reliable internal tool capture
- **⚠️ Bug**: Still had issues with `batch_size=1` - fixed in v0.2.10

## [0.2.8] - 2025-12-13

### Fixed
- **Critical fix for record upload**: Records now guaranteed to upload via `finally` block in `run_with_tracking()`. Fixes "0 records uploaded" issue in v0.2.7.
- **Fixed ModelSettings import**: Changed from `from agents.model_settings import ModelSettings` to `from agents import RunConfig, ModelSettings` for SDK compatibility.
- **Removed debug logs**: Cleaned up excessive `[MonkAI DEBUG]` print statements from `_capture_internal_tools()`.

### Added
- **`flush()` method**: Public async method to force upload of buffered records immediately. Useful for users calling `Runner.run()` directly instead of `run_with_tracking()`.

### Changed
- Exception handling in `run_with_tracking()` now catches broader `Exception` types and re-raises after ensuring flush.
- Internal tool capture moved to after successful result, before return.

### Notes
- v0.2.5, v0.2.6, v0.2.7 had issues with sources capture and/or record upload
- Users should upgrade directly to v0.2.8 for reliable operation

## [0.2.7] - 2025-12-13

### Fixed
- **Critical fix for sources capture**: The `include` parameter was being passed as a direct kwarg to `Runner.run()`, which ignores unknown kwargs. Now correctly passed via `RunConfig.model_settings.response_include`.
- Sources are now properly requested from OpenAI API and captured in web_search_call records.

### Changed
- `run_with_tracking()` now creates/merges `RunConfig` with `ModelSettings(response_include=[...])`.
- Added fallback for older agents SDK versions.

## [0.2.6] - 2025-12-13

### Fixed
- Sources extraction path corrected to `action.sources` (note: was ineffective due to Runner.run ignoring kwargs - fixed in v0.2.7).

## [0.2.5] - 2025-12-13 [YANKED]

### Note
This version had incorrect sources extraction logic and has been superseded by v0.2.6

## [0.2.4] - 2024-12-13

### Fixed
- **Critical Fix for Internal Tools Capture**: Internal tools (web_search, file_search, code_interpreter, computer_use) are now correctly captured from the complete `RunResult`
  - `on_agent_end` only receives `final_output` (string), not the full result with `new_items`
  - Moved internal tool capture to `run_with_tracking()` which has access to complete `RunResult`
  - New method `_capture_internal_tools_from_result()` processes `result.new_items` and `result.raw_responses`
  - New helper method `_process_items_for_internal_tools()` handles both direct and wrapped tool items
  - Internal tools are now correctly added to the buffered conversation record before upload

### Changed
- **[BREAKING]** `run_with_tracking()` is now `async` and must be awaited: `result = await MonkAIRunHooks.run_with_tracking(agent, input, hooks)`

## [0.2.3] - 2024-12-12

### Added
- **Debug Logging for Internal Tools**: Comprehensive debug output in `_capture_internal_tools()` to investigate `Runner.run()` output structure
  - Logs output type, class name, and all public attributes
  - Logs specific attribute values: `raw_items`, `new_items`, `items`, `output`, `final_output`, `messages`, `raw_response`, `data`
  - Logs first 5 items of list attributes with their class and type
  - Logs nested `raw_item` structures within `tool_call_item` wrappers
  - Logs context attributes and `context.response.raw_items` when available
  - Identifies source of captured raw_items for debugging

### Fixed
- Extended internal tool capture to check additional locations:
  - `output.new_items` (RunResult structure)
  - `output.items`
  - `output.output.raw_items` (nested streaming results)
  - `output.output.new_items`
  - `output.data.raw_items`
- Added fallback nested attribute check for `raw_item`, `item`, `data`, `content`

## [0.2.2] - 2024-12-12

### Fixed
- **Web Search Capture Fix**: Fixed capture of `web_search_call` and other internal tools that are wrapped in `tool_call_item`
  - Now correctly extracts internal tools from `item.raw_item.type` when `item.type == 'tool_call_item'`
  - Added fallback check for `output.web_searches` array
  - Refactored `_parse_internal_tool_details()` to support both object attributes and dictionary access
- Added helper methods `_get_attr()` and `_add_internal_tool_message()` for cleaner code organization

## [0.2.1] - 2024-12-11

### Added
- **Internal OpenAI Tools Capture**: Automatic capture of OpenAI's built-in tools that don't trigger regular hooks
  - `web_search_call` - Web search queries, sources, and results
  - `file_search_call` - File search queries and matched results
  - `code_interpreter_call` - Code execution with language and output
  - `computer_call` - Computer use actions and outputs
- New `Message` fields: `is_internal_tool` and `internal_tool_type` for identifying internal tools
- New `_capture_internal_tools()` method in `MonkAIRunHooks` to extract tools from `response.raw_items`
- New `_parse_internal_tool_details()` method for type-specific argument/result extraction
- Documentation section on internal tools in `docs/openai_agents_integration.md`

### Changed
- `_format_messages()` now includes `is_internal_tool` and `internal_tool_type` fields in API output
- Internal tools appear alongside custom tools in MonkAI Conversations panel

## [0.2.0] - 2024-12-09

### Added
- **Handoffs as Tool Messages**: Agent handoffs (`on_handoff`) now automatically create a `tool` type message in addition to the `Transfer` record
  - New tool message with `tool_name="transfer_to_agent"` for frontend visualization
  - Includes `from_agent`, `to_agent`, and `reason` (when available) in `tool_calls` arguments
  - Enables frontend to display handoffs as tool calls without synthetic message generation
- Full LangChain integration with `MonkAICallbackHandler`
- Graceful import handling for optional dependencies (LangChain, OpenAI Agents)
- Batch upload support for improved performance

### Changed
- **[BREAKING]** Logging integration now uses `custom_object` instead of `metadata` in `LogEntry` model
- **[BREAKING]** Logging handler now uses `upload_logs_batch()` instead of `upload_logs()` for consistency
- Updated OpenAI Agents integration to use `agents.run_context` (compatible with latest openai-agents-python)
- Improved error handling in client with detailed error messages
- Message formatting now uses whitelist approach for API compatibility
- Token fields (`input_tokens`, `output_tokens`, `process_tokens`, `memory_tokens`) now always present in API requests (defaults to 0)

### Fixed
- LangChain integration can now be imported without LangChain installed (raises error only on instantiation)
- Consistent token field presence prevents analytics inconsistencies
- Import path compatibility with updated openai-agents-python package

## [0.1.0] - 2024-01-XX

### Added
- Initial release
- OpenAI Agents integration via `MonkAIRunHooks`
- Python logging integration via `MonkAILogHandler`
- Core client for conversation and log uploads
- Batch upload support
- Token usage tracking with segmentation
- Multi-agent transfer tracking
- JSON file upload utilities

## [0.1.0] - 2024-01-XX

### Added
- Initial release
- OpenAI Agents integration via `MonkAIRunHooks`
- Python logging integration via `MonkAILogHandler`
- Core client for conversation and log uploads
- Batch upload support
- Token usage tracking with segmentation
- Multi-agent transfer tracking
- JSON file upload utilities
