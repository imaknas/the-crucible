# MCP server

The Crucible can act as a tool for other agents over the [Model Context Protocol](https://modelcontextprotocol.io).

> [!TIP]
> **If you use [brunna](https://github.com/imaknas/brunna), use The Crucible as a brunna service instead of adding it yourself** (see [Use it with brunna](../README.md#use-it-with-brunna)). brunna starts the server for each project that may use it, names that project in every call (so `crucible spend` can tell what each project cost), and its tools appear as `the-crucible__<tool>`. A copy you add to a client yourself as well gives the same agent two sets of the same tools, and its calls carry no project. An installed service (`brunna service add`) keeps its data in its own folder, so it starts with an empty history even if you used The Crucible before (`crucible import-data` copies an old installation's data into a fresh one); a checkout brunna runs in place shares the web UI's database.

Otherwise, add it to your client's MCP settings (for Claude Desktop, `~/Library/Application Support/Claude/claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "the-crucible": {
      "command": "uv",
      "args": ["--directory", "/absolute/path/to/the-crucible/backend", "run", "python", "app/mcp_server.py"],
      "env": {
        "OPENAI_API_KEY": "your-key",
        "ANTHROPIC_API_KEY": "your-key",
        "GOOGLE_API_KEY": "your-key",
        "CRUCIBLE_CALLER": "my-project"
      }
    }
  }
}
```

`CRUCIBLE_CALLER` names the project this client works on: every model call the server makes records it, and `crucible spend` sums cost by it. It is read from the server's settings, never from a tool's arguments; without it (and without brunna's) calls are recorded as unknown. Set `CRUCIBLE_REQUIRE_CALLER=1` (in `env` or `backend/.env`) to have the server refuse model calls whose project nobody named.

The server reads `backend/.env` as well, so keys already there need no `env` entry (a key given in `env` wins). It shares the web UI's database, so threads an agent starts show up in the sidebar; to keep them apart, set `DATABASE_PATH`, `UPLOAD_DIR` and `CHROMA_DIR` in `env` to a folder of their own. Every call returns when its work is done, and a debate of several rounds can take minutes. Call the long tools directly all the same: a client that supports background tasks (the MCP tasks extension, below), or a platform in front of the server such as brunna, runs a long call in the background and hands its result back when it is done. The job tools (below) are for a client that can do neither, when you need to do something else while a call runs. A debate whose call is cancelled is left `interrupted`, and `continue_debate` runs the rounds it has left.

Everything the web UI does to a conversation is a tool, except writing API keys (a key passed to a tool would go through the calling model's context; use `crucible keys` or the environment). All tools return structured JSON and raise an MCP error on failure. An answer always has the same shape (`model`, `model_name`, `content`, `checkpoint_id`, `error`, `metrics`, `angle`), and every checkpoint id is a node of the conversation tree, so an id from any tool works with every other. `metrics` is what the reply took: `ttft_ms` and `total_ms` (the model call), `input_tokens`, `output_tokens`, `reasoning_tokens` and `cached_input_tokens` (part of output and input, not added to them) and `cost_usd` (null when the model has no known price, never a guess); the whole object is null for a failed reply or one written before metrics were recorded.

| Tool | Purpose |
|---|---|
| **Turns & synthesis** | |
| `invoke_arena` | Ask one or more models the same message in parallel: a chat turn (one model, `synthesize=false`), an arena turn with a synthesis, or a Deliberation (`deliberation=true`). Continues a thread (`thread_id`), branches from a node (`parent_checkpoint_id`) or from a finished debate (`after_debate_session_id`); takes `attachments` (local files, at most 400,000 characters of text together; more is refused, not cut; `prompt` at most 100,000), `use_rag`, `use_web_search`, `system_prompt` and `summarizer`. With `join_turn` (a turn id or one of its replies' checkpoints) the `models` answer that earlier turn's question as more answers of it, with no prompt. With `angles` (`{model: angle}`) each model answers from its own angle, e.g. a plan's security, its cost, the case against it; every answer carries its `angle`. `reasoning_effort` (`low`, `medium`, `high`, `max` = each model's highest) sets how hard the answering models reason, where a model takes that level (`list_models` `reasoning_efforts`; `null` = not verified yet); every answer carries the `effort` it was sent (`{choice, level}`, `null` at its default). `run_debate`, `continue_debate`, `redirect_debate`, `synthesize_answers` and `synthesize_debate` take it too. When the answers review something a model wrote (a plan, a draft, code), name it as `author`: it is left out of the default models, the default synthesizer (here and in a later `synthesize_answers` of the turn) comes from another provider, and `warnings` names any reviewer or synthesizer from the author's provider. A model still answering when the turn's time runs out is reported as timed out, "still answering": its reply lands in the turn with its metrics when it arrives (`get_thread_messages`), unless it is still answering an hour after the turn started, when it is stopped and writes nothing; when every model of a new thread's first turn is still answering, the call fails but the thread is kept, and the error names it |
| `synthesize_answers` | Combine answers already on a thread (by default every model's answer to the latest question, or exactly the `checkpoint_ids` given, from any branches): `mode` merge (one answer), compare (a table of where they differ), issues (every problem the answers raise, with who raised it: for reviewing a plan or an idea), checklist (one answer from the `keep` parts) or ask (answer your `question` about them). The synthesizer (by default a model from a provider that wrote none of the answers) reads them as "Answer A", "Answer B", …, not by model, except in ask mode; `legend` says who each letter is. `invoke_arena`'s synthesis works the same way, and both return `warnings` (default models left out for want of a key, every answer from one provider, a synthesizer that also answered, an answer that is incomplete). An answer's `incomplete` is null for a whole one, else `{kind, message}`: `cut_off` (it reached its output limit) or `no_answer` (it spent the limit reasoning and wrote nothing) |
| `list_answer_components` | Split answers into the parts to choose from for a checklist synthesis; writes nothing |
| **Jobs: start now, collect later** | Not the usual way to make a long call. A client that supports the MCP tasks extension (`io.modelcontextprotocol/tasks`, protocol 2026-07-28; Claude Code 2.1.304 and later) calls the long tools directly, gets a task back at once and collects the tool's own result with `tasks/get`, waiting in the background; behind brunna, a direct call is put in the background the same way (brunna marks the tools `taskSupport: optional`, and gives a client without tasks a task id of its own after a while). The task id is the job id, so the job tools below see the same work. Use them only when the client runs neither, and you need to do something else while the call runs |
| `start_job` | Start a long tool call (`invoke_arena`, `synthesize_answers`, `review_answers`, `check_issues`, `run_debate`, `continue_debate`, `redirect_debate`, `synthesize_debate`, `replay_case`, …) with its usual `arguments` and return at once with a `job_id`. A job runs in the server process that started it, but its record is kept in the database, so the next session's server, or the one that replaced this one for an update, answers `job_status` and `job_result` for it. A job whose server ended before it finished reads as `lost` (a debate is left interrupted; what it wrote stays) |
| `job_status` | A job's status (`running`, `done`, `failed`, `cancelled`, `lost`), elapsed time, error and the thread or debate it works on, never the result; `wait_seconds` (up to 60) waits for it to finish first |
| `job_result` | A finished job's result: exactly what the tool returns. Raises while it runs, and with the tool's error if it failed |
| `cancel_job` | Stop a running job, also one another server on the same data runs |
| `list_jobs` | Your project's jobs (the last 50), newest first; finished jobs are kept a week |
| `review_answers` | The answers' authors score each other's 1–10 with a reason, anonymously and never their own; stored as evidence, never a verdict |
| `list_answer_reviews` | The peer reviews stored on a thread |
| `check_issues` | Whether each problem of an issue list (`synthesize_answers` with `mode="issues"`) holds: every model that wrote a review (or `models`) checks each problem against the question and its attached documents, without who raised it, and says holds, doesn't hold or can't tell, with the passage. Verdicts side by side, never tallied; `own` marks a verdict on a problem the checker's own model raised |
| `list_issue_checks` | The checks stored on a thread |
| `vote_answers` | Record a person's vote on a turn's answers: the best one (by checkpoint or blind letter), a tie or all bad, with the kind of task and a reason. One per turn; voting again replaces it. A model's judgment belongs in `review_answers` |
| `list_votes`, `vote_stats`, `delete_vote` | The stored votes, the win rates per model they add up to (pairwise; "all bad" counted apart), or remove a turn's vote |
| **Saved cases** | |
| `save_case` | Copy one turn whole (its question, the conversation before it, attached documents, settings, every answer with its metrics and the vote) so it outlives the thread |
| `list_cases`, `get_case`, `delete_case` | Find saved cases, read one with every replay against it, or delete one (the threads its replays ran in stay) |
| `replay_case` | Ask models a case's question again in a new thread seeded with its history, documents and settings, and diff each new answer against the same model's old one, or the one voted best. One model call per model |
| **Debates** | |
| `run_debate` | Multi-round debate between two or more models (anonymous to each other unless `peer_labels="named"`), with optional early stopping (stability or a judge's agreement) and a final argument map. Can start from a node of an existing thread (`parent_checkpoint_id`); takes `attachments`, `use_rag`, `use_web_search`, `system_prompt` and `summarizer` |
| `continue_debate` | More rounds of a stopped debate, optionally injecting messages into the next round |
| `redirect_debate` | Put a new question to a debate; each model keeps what it said |
| `synthesize_debate` | Write (or rewrite) a debate's argument map from every round |
| `list_debates`, `get_debate` | Find debates, and read one aligned by round (`rounds_from` and `max_chars` keep it short) |
| `delete_debate` | Delete a debate and its lanes |
| **Threads & history** | |
| `list_threads`, `rename_thread`, `delete_thread` | Find, rename or delete threads |
| `get_thread_tree` | The conversation tree: every node with its checkpoint id, parent, model, kind and turn |
| `get_thread_messages` | Read one path of a thread; pass a `checkpoint_id` to read one model's branch |
| `search_thread` | Find messages on every branch of a thread |
| `diff_answers` | What differs between two replies (by checkpoint id): sentences, then words inside a changed sentence; code and JSON line by line. Returns the rows in reading order, per-kind counts and a one-line summary |
| `get_thread_context` | How much of the conversation the next turn from a node would send each model, and whether it would answer from a summary (approximate: one tokenizer for every provider) |
| `label_node` | Name a node's branch and/or bookmark it |
| `summarize_subtree` | Summarize a node and everything below it, stored on the node (`get_thread_tree` shows it); nothing is added to the conversation |
| `delete_branch` | Delete a node and everything below it |
| `get_branch_answers` | The latest answer on every branch of a thread |
| `get_thread_status`, `get_thread_summary` | A thread's title, latest model and message count, latest answer and context summary |
| **Documents** | |
| `upload_document` | Upload a local file to a thread for `use_rag` searches |
| **Models** | |
| `list_models` | Model IDs, whether each has an API key, web-search support, context window and today's price, and how each provider ranks its own models (`tier`: top, high, mid or fast, with its words, page and the date checked; `null` where the page says nothing) with one `recommended_reviewer` per provider, for picking reviewers |

The conversation tree's topology (checkpoints and their parent links) is also available over REST: `GET /graph/{thread_id}/topology`.
