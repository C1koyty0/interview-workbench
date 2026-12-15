# Standalone Planner material selection

`backend.interview.planner_agent.select_materials(config, resume, knowledge, profile)` selects from caller-provided frozen inputs. It has no database, history, production plan, environment-switch or Interviewer integration. Callers must supply published knowledge and current valid profile summaries; this module does not establish publication eligibility.

Knowledge is copied through an explicit whitelist: `id`, `name`, `domain`, `summary`, `content`. Profile details retain only name, summary, ended_at and summary strings from evidence/resolved_points/pending_points/strengths/weaknesses. History and source-message identifiers are excluded. Knowledge and profile use separate temporary k/p references. Stable knowledge IDs are returned to the caller but hidden from model details.

| Tool | Contract |
| --- | --- |
| list_materials | Keyword match on name/domain/summary; 12 summary rows per page |
| read_materials | 1–6 unique known references; validate and serialize entire batch before recording reads |
| submit_selection | At most 6 unique already-read knowledge references; profile references rejected |

Tools reuse ToolRegistry for declarations, strict argument binding and execution. All reference/read/call-ID state belongs to one invocation. A rejected single call still consumes its ID. Exactly one tool call is accepted per response, preventing unbounded tool batches. Invalid operations return feedback and cannot return a partial selection.

Empty inputs make zero model calls. Otherwise at most eight responses are requested; the final request advertises and executes only submission. Tool detail output is capped at 32,000 characters and request context at 180,000 characters. Exhaustion, truncation, refusal or context overflow raises an error. Input text is untrusted data, as stated in the system prompt.

Metrics count actual responses, elapsed milliseconds and reported token usage. Missing or invalid usage remains unknown (`None`) even if later responses report it. No external model evaluation has been performed; tests use synthetic inputs and simulated responses.
