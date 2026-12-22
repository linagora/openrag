---
title: Chat Architecture
description: How a chat request finds its sources and gets its answer, and the classic and agentic workflow graphs
---

A chat request (`POST /v1/chat/completions`) goes through three parts:

- a **workflow**, which finds the sources and writes the prompt;
- the **answering step**, which calls the model;
- the **chat service**, which picks the workflow and hands what it prepared to the answering step.

```mermaid
flowchart LR
    client([Client]) -->|chat request| router[Chat router]
    router -->|partitions, options, room in the model's window| service[ChatService]
    service -->|request| workflow[Workflow<br/>classic or agentic graph]
    workflow -->|prompt + sources| service
    service --> answer[AnswerService]
    answer -->|prompt| llm[(Answering LLM)]
    llm -->|answer| answer
    answer -->|answer + extra| router
```

- **Chat router.** Resolves the model name to the partitions the user can access, has `ChatService` resolve the request, and checks that the request fits in the context window of the model that will answer it. It does not search anything.
- **ChatService.** Resolves a request once, when it arrives: the answering LLM (the partition's `chat_llm`, else the default) and a copy of the partition settings. Everything after that reads this copy: the history depth, the prompts, the number of sources and retrieval. A preset changed while the request runs applies to the next request. It then picks a workflow. Every chat request runs a workflow, a request with nothing to search included.
- **Workflow.** Gets the request and returns a *prepared answer*: the messages to send to the model, the sources shown to it and the trace. `classic` runs by default and never produces the answer itself. `agentic` runs a request to a partition that sets `metadata.rag_mode: agentic`: it has already answered when it returns, and the prepared answer carries that reply.
- **AnswerService.** The same for streamed and non-streamed answers, and for both workflows. It calls the model (or takes the agent's reply), strips the `[Sources: N]` tag, keeps the cited sources, retries an empty answer and builds `extra`.

## The classic workflow

The classic workflow is a [LangGraph](https://langchain-ai.github.io/langgraph/) graph. It is compiled once, when the container first builds the chat service, and runs for every chat request.

```mermaid
flowchart TD
    start((Start)) -->|no partition, no web search| direct
    start -->|otherwise| scope
    direct --> stop((End))
    scope --> route
    route -->|plain small talk| trace_config
    route -->|otherwise| contextualize
    contextualize --> trace_config
    trace_config -->|small talk| small_talk
    trace_config -->|otherwise| retrieve
    small_talk --> stop
    retrieve -->|web only, nothing found| stop
    retrieve -->|otherwise| budget
    budget -->|map-reduce requested| summarize
    budget -->|otherwise| prompt
    summarize --> prompt
    prompt --> stop
```

| Step | What it does | Stops the request |
|---|---|---|
| `direct` | Nothing to search: the model gets the messages as the client sent them | — |
| `scope` | Keeps the last `chat_history_depth` messages and the client's system prompt. Narrows the partitions to the requested workspace or attachments | 422 when no non-system message is left, 404 for an unknown workspace |
| `route` | Decides whether the last message is small talk (a greeting, thanks, a question about the assistant), and whether the request forces a search (`require_retrieval`, `websearch`, `use_map_reduce`, attachments) | — |
| `contextualize` | Rewrites the conversation into standalone search queries, with their date filters and date order. With `bypass_query_contextualization`, the last message is the query as it is | — |
| `trace_config` | Records the retrieval plan and the configuration fingerprint, when the request asks for the retrieval trace | — |
| `small_talk` | Writes a short casual-answer prompt, with no search | 413 when the conversation does not fit in the window |
| `retrieve` | Searches the documents, the web, or both at the same time | — |
| `budget` | Picks the answer template and works out how much room the window leaves for sources | 413 when the conversation alone does not fit |
| `summarize` | Map-reduce: keeps the relevant documents and replaces each with its summary. Runs only when the request asks for it | — |
| `prompt` | Fits as many sources as the room takes, numbered documents first, then web results. Orders the documents by date when the question asks for "the last" or "the first", then writes the prompt | — |

Typical paths:

| Request | Steps |
|---|---|
| The model itself, no web search | `direct` |
| "Thanks" to a partition | `scope` → `route` → `trace_config` → `small_talk` |
| A question to a partition | `scope` → `route` → `contextualize` → `trace_config` → `retrieve` → `budget` → `prompt` |
| The same, with `use_map_reduce` | … → `budget` → `summarize` → `prompt` |
| Web search only, no result | … → `retrieve`, then the model answers without sources |

A greeting stops being small talk when the request forces a search: it then takes the question's path.

## The agentic workflow

The agentic workflow is a second LangGraph graph, compiled with the classic one. It starts as `classic`'s `scope` step does (the history window, the client's system prompt, the workspace and attachments), then loops: the model is offered the agent profile's tools, and either calls some or answers.

```mermaid
flowchart TD
    start((Start)) -->|rounds and room left| agent
    start -->|otherwise| finalize
    agent -->|tool calls| tools
    agent -->|answer| stop((End))
    tools -->|rounds and room left| agent
    tools -->|otherwise| finalize
    finalize --> stop
```

| Step | What it does |
|---|---|
| `agent` | One reply of the model, offered the tools: tool calls, or the answer. The turn's first reply must search: one that answers without a tool call, and without `[Sources: none]` (a greeting, thanks), is dropped and asked again with a tool call required |
| `tools` | Runs the reply's calls at the same time and adds their results to the conversation. A call already made in the turn is not run again, except once after a timeout or an unexpected failure, and a round runs at most 5 calls. When the conversation no longer fits the window, the results of the earlier rounds are cut down so that the agent can go on: their passages become excerpts, then, if needed, a note of the sources they showed. The last round's searches are only shortened, and only when that isn't enough; a passage it read in full with `read_passage` is never cut |
| `finalize` | The answer without tools, once the profile's rounds run out or the conversation doesn't fit the window even so. The oldest tool results are cut down the same way until it fits |

- **The tools** are read-only and stay within the request's scope: `search_knowledge` searches through the same retriever as `classic`, with each partition's retrieval preset, and `read_passage` reads a passage a search showed, with the passages around it. Each passage gets one `[Source N]` number for the whole turn, so the model's citations map back to the sources in `extra`. A tool's failure is a result the model reads, never an error for the client.
- **Every exit ends in an answer.** LangGraph's recursion limit is set a few steps past the profile's rounds; reaching it still ends in `finalize`'s answer.
- **The agent profile** (`agentic.profiles` in the configuration) is data: the prompt (type `agent`), the tools, the temperature, the rounds and how many of a search's best passages are shown in full.

## Layers

```mermaid
flowchart TD
    wiring[Graph wiring<br/>which step runs next] --> steps[Steps<br/>one per node]
    steps --> capabilities[Capabilities<br/>contextualize · scope · retrieve · web search · summarize]
    steps --> rules[Core rules, no I/O<br/>small talk · history window · route · source fitting]
    capabilities --> ports[Ports<br/>retrieval · prompt library · workspaces · web search · LLM]
    ports --> backends[(Retrieval · web search provider · LLM · prompt library)]
```

- **Graph wiring.** The edges between the steps, and nothing else. It is the only code that imports LangGraph (one module per graph), and the layer import check fails the build if anything else does. It runs the graph with LangSmith tracing off: LangChain would otherwise send each request's messages, sources and prompt to LangSmith whenever `LANGSMITH_TRACING` or `LANGCHAIN_TRACING_V2` is `true` in the environment.
- **Steps.** Plain functions that read the request's state and return what they change. They have no LangGraph code, so they can be tested without a graph.
- **Capabilities.** Each one does a single job and knows nothing about the graph. The completions endpoint uses some of them too, and the agent's tools call the retriever.
- **Core rules.** Decisions made without I/O, such as whether a message is small talk, how much history to keep, or which sources fit.
- **Ports.** The steps and the capabilities reach the backends through small interfaces in `core/`, which say only what the chat calls. The services implement them, and a test can pass fakes instead. The layer import check fails the build if a step or a capability imports one of those services directly.
- Everything is built and wired in one place (`di/`), and the graph is compiled there, when the container first builds the chat service.

## Outside the graph

- **`POST /v1/completions`** follows one fixed path. The contextualizer rewrites the prompt into queries, then the documents are searched, the sources fitted and the prompt written. It has no history, no small talk and no web search. The search is skipped when the contextualizer finds that the prompt needs none. It shares the contextualizer, the retriever and the source fitting with the chat workflow.
- **`/search`** is a raw search the caller controls. It does not run a workflow.

## Observing a run

With `LOG_LEVEL=DEBUG`, each step logs one `Chat step` line, such as `graph=classic | step=retrieve | queries=2` or `graph=agentic | step=tools | round=1 | calls=2`. The request's `request_id` is attached, so a request's path can be read from the logs. With `metadata.include_retrieval_trace`, the response's `extra.retrieval_trace` reports what the search did: the queries, the stages and the configuration fingerprint.
