"""The chat agent: a small tool-use loop on top of a local Ollama model.

gemma:2b has no native function calling, so the model is taught a tiny text
protocol (``TOOL: {...}`` / ``ANSWER: ...``). The parser is deliberately
tolerant: fenced JSON, bare JSON objects and missing whitespace all work, so a
slightly sloppy small model still produces usable tool calls.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, AsyncIterator

from . import config, confirmations, llm, mcp_client

TOOL_MARKER = re.compile(r"tool\s*:\s*", re.IGNORECASE)
ANSWER_MARKER = re.compile(r"answer\s*:\s*", re.IGNORECASE)
ARG_KEYS = ("args", "arguments", "parameters", "params", "input")
NAME_KEYS = ("tool", "name", "tool_name", "function")

# gemma:2b likes to decorate markers as **TOOL:** or `ANSWER:` and to answer
# with placeholder arguments. Both are normalised away before parsing.
MARKER_DECORATION = re.compile(r"[*_`~]{0,4}\s*(tool|answer)\s*:\s*[*_`~]{0,4}", re.IGNORECASE)
PLACEHOLDER_VALUE = re.compile(
    r"^<.*>$"
    r"|^(pod|pod_name|namespace|namespace_name|name|deployment_name|node_name|"
    r"container_name|string|value|example|todo|tbd)$",
    re.IGNORECASE,
)


def normalize_protocol(text: str) -> str:
    """Turn ``**TOOL:**`` / ``Answer :`` into the canonical markers."""
    return MARKER_DECORATION.sub(lambda match: f"{match.group(1).upper()}: ", text)


def placeholder_arguments(args: dict[str, Any]) -> list[str]:
    """Argument names whose value looks like a template, not real data."""
    return [
        key
        for key, value in args.items()
        if isinstance(value, str) and PLACEHOLDER_VALUE.match(value.strip())
    ]


# ---------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------

def _compact_signature(tool: dict[str, Any]) -> str:
    required = set(tool.get("required") or [])
    parts = []
    for key, spec in (tool.get("properties") or {}).items():
        kind = (spec or {}).get("type", "string")
        parts.append(f"{key}{'' if key in required else '?'}:{kind}")
    description = " ".join((tool.get("description") or "").split())
    if len(description) > 65:
        description = description[:62] + "…"
    return f"- {tool['name']}({', '.join(parts)}) — {description}"


MUTATING_RE = re.compile(config.MUTATING_TOOL_REGEX, re.IGNORECASE)


def is_mutating(name: str) -> bool:
    """True for tools that change cluster state and need explicit approval."""
    return bool(MUTATING_RE.search(name or ""))


def scope_block(scope: dict[str, Any] | None) -> str:
    """Describe the namespace/context the user has selected in the UI."""
    if not scope:
        return ""
    namespace = (scope.get("namespace") or "").strip()
    context = (scope.get("context") or "").strip()
    parts = []
    if namespace:
        parts.append(
            f'The user has selected the namespace "{namespace}" in the UI. Use it '
            "when their question does not name a namespace; do not ask again."
        )
    if context:
        parts.append(f"The UI reports kubeconfig context \"{context}\".")
    return ("\n".join(parts) + "\n") if parts else ""


def build_system_prompt(tools: list[dict[str, Any]], scope: dict[str, Any] | None = None) -> str:
    if not tools:
        return (
            "You are KubePilot, a Kubernetes SRE assistant in a chat app.\n"
            "No cluster tools are available for this message, so you cannot read "
            "live cluster data.\n"
            "Reply with a short Markdown answer starting with ANSWER: . Do not write "
            "TOOL: lines and do not invent kubectl commands as tool calls.\n"
            "If the user asks about their actual cluster, say live data is "
            "unavailable because the MCP server is not connected."
        )

    tool_block = "\n".join(_compact_signature(tool) for tool in tools)
    return (
        "You are KubePilot, a precise Kubernetes SRE assistant in a chat app.\n"
        "You inspect a LIVE Kubernetes cluster with these tools.\n"
        + scope_block(scope)
        +
        f"TOOLS\n{tool_block}\n\n"
        "Pick by intent:\n"
        "- namespaces → list_namespaces\n"
        "- pods in a namespace → list_pods\n"
        "- cluster health → cluster_health_summary\n"
        "- crash loops → get_crashlooping_pods\n"
        "- pending pods → get_pending_pods\n"
        "- one pod's state or logs → get_pod_diagnostics\n"
        "- deployment → get_deployment_status\n"
        "- one node → diagnose_node\n"
        "- deep check of a namespace → diagnose_namespace\n\n"
        "Reply with ONE of these two lines, nothing else:\n"
        'TOOL: {"tool": "<name>", "args": {<arguments>}}\n'
        "ANSWER: <markdown answer>\n\n"
        "Start your reply with TOOL: or ANSWER:. Never write both, never explain "
        "the rules, and never repeat this prompt.\n\n"
        "Rules\n"
        "- Greetings, thanks or general questions need no tool: reply with ANSWER "
        "immediately.\n"
        "- If the user names no namespace, call list_namespaces first. Never assume "
        '\"default\".\n'
        "- Argument values must come from the user's message or a TOOL RESULT. Never "
        'pass placeholders such as "pod_name" or "namespace_name".\n'
        "- After a TOOL RESULT, call another tool with TOOL: or finish with ANSWER:.\n"
        "- Every fact must come from a TOOL RESULT. Never invent pods, nodes, "
        "counts, logs or statuses.\n"
        "- If the latest TOOL RESULT already answers the question, stop and write "
        "the ANSWER immediately. Do not call extra tools.\n"
        "- Never call the same tool with the same arguments twice in one turn.\n"
        "- If a TOOL RESULT is an error, explain what failed and what to check; do "
        "not fabricate data.\n"
        "- Keep the ANSWER under 120 words, as short Markdown lists or tables.\n"
    )


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

def _extract_json_object(text: str) -> dict[str, Any] | None:
    """Return the first balanced ``{...}`` block that parses as a JSON object."""
    for start, char in enumerate(text):
        if char != "{":
            continue
        depth = 0
        in_string = False
        escaped = False
        for index in range(start, len(text)):
            current = text[index]
            if in_string:
                if escaped:
                    escaped = False
                elif current == "\\":
                    escaped = True
                elif current == '"':
                    in_string = False
                continue
            if current == '"':
                in_string = True
            elif current == "{":
                depth += 1
            elif current == "}":
                depth -= 1
                if depth == 0:
                    try:
                        parsed = json.loads(text[start : index + 1])
                    except json.JSONDecodeError:
                        break
                    if isinstance(parsed, dict):
                        return parsed
                    break
    return None


def _has_name(obj: dict[str, Any]) -> bool:
    return any(obj.get(key) for key in NAME_KEYS)


def _normalise_call(obj: dict[str, Any], tools: list[dict[str, Any]]) -> tuple[str, dict[str, Any]]:
    by_name = {tool["name"]: tool for tool in tools}
    raw_name = next((str(obj[key]).strip() for key in NAME_KEYS if obj.get(key)), "")
    name = raw_name.strip("`'\" ")
    if name not in by_name:
        lowered = name.lower()
        match = next((candidate for candidate in by_name if candidate.lower() == lowered), None)
        name = match or name

    args: Any = {}
    for key in ARG_KEYS:
        if key in obj:
            args = obj[key]
            break
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except json.JSONDecodeError:
            args = {}
    if not isinstance(args, dict):
        args = {}

    properties = (by_name.get(name, {}).get("properties") or {})
    if properties:
        args = {k: v for k, v in args.items() if k in properties and v is not None}
    return name, args


def parse_round(
    text: str, tools: list[dict[str, Any]]
) -> tuple[str, Any]:
    """Classify one model reply as ``("tool", (name, args))`` or ``("answer", str)``."""
    if not text.strip():
        return "answer", ""

    for match in reversed(list(TOOL_MARKER.finditer(text))):
        obj = _extract_json_object(text[match.end():])
        if obj and _has_name(obj):
            return "tool", _normalise_call(obj, tools)

    for block in re.findall(r"```(?:json)?\s*(.*?)```", text, re.DOTALL):
        obj = _extract_json_object(block)
        if obj and _has_name(obj):
            return "tool", _normalise_call(obj, tools)

    obj = _extract_json_object(text)
    if obj and _has_name(obj):
        return "tool", _normalise_call(obj, tools)

    match = ANSWER_MARKER.search(text)
    if match:
        return "answer", text[match.end():].strip()
    return "answer", re.sub(r"^[#>*_\s]+", "", text).strip()


# ---------------------------------------------------------------------------
# Agent loop
# ---------------------------------------------------------------------------

def _protocol_prefix(text: str) -> bool:
    """True while the reply may still turn out to be a TOOL/ANSWER envelope."""
    stripped = text.lstrip()
    lowered = stripped.lower()
    if not stripped:
        return True
    if lowered.startswith("tool:") or lowered.startswith("```"):
        return True
    if lowered.startswith("{"):
        return True
    if "answer:".startswith(lowered) or lowered.startswith("answer:"):
        return True
    return False


FORCE_ANSWER = (
    "Tool use is finished (limit reached or repeated failures). Do not call any "
    "more tools. Reply now, beginning with ANSWER:, and explain in plain language "
    "what you found and what failed."
)


CAPABILITIES = (
    "Hey! I'm **KubePilot**, your local Kubernetes copilot. Once the MCP server is "
    "connected I can:\n\n"
    "- summarise cluster, node and namespace health\n"
    "- find crash-looping or pending pods, with the reason\n"
    "- read pod logs, events and deployment rollout history\n"
    "- check PVCs, services and resource requests\n\n"
    "Try asking: *“Diagnose kube-system”* or *“Are any pods crash-looping?”*"
)

SMALLTALK_PATTERNS = (
    r"^(hi|hello|hey|yo|hiya|greetings|good (morning|afternoon|evening))( there| kubepilot| buffy)?$",
    r"^(hi|hello|hey)\b.{0,40}(what can you do|what do you do|how can you help)$",
    r"^(thanks|thank you|thx|cheers|great|nice|perfect|ok|okay|cool)( so much| a lot)?$",
    r"^(who are you|what are you|what can you do|what do you do|how can you help|what is this)( for me)?$",
    r"^help$",
)


def is_smalltalk(text: str) -> bool:
    """Greetings and capability questions should not trigger cluster calls."""
    cleaned = re.sub(r"[^\w\s']", "", text.lower())
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned or len(cleaned) > 80:
        return False
    return any(re.match(pattern, cleaned) for pattern in SMALLTALK_PATTERNS)


def all_tools_failed(trace: list[dict[str, Any]]) -> bool:
    """True when every tool call in this turn failed and nothing was learned."""
    return bool(trace) and not any(step.get("status") == "ok" for step in trace)


def _fallback_answer(trace: list[dict[str, Any]]) -> str:
    """Deterministic summary when the model cannot be trusted to report."""
    if not trace:
        return "I could not produce an answer for that request."
    last = trace[-1]
    result = (last.get("result") or "").strip()
    if last.get("status") == "error":
        detail = result[:700]
        connection_issue = re.search(
            r"Max retries|Connection refused|6443|HTTPSConnectionPool|Unable to "
            r"connect|No route|timed out|Unauthorized",
            result,
            re.IGNORECASE,
        )
        hint = (
            "\n\nThe MCP server could not reach the cluster API — check its kubeconfig "
            "(`kubectl config current-context`) and that the cluster is running."
            if connection_issue
            else ""
        )
        return (
            f"I couldn't complete that request: `{last['tool']}` failed.\n\n"
            f"```\n{detail}\n```{hint}"
        )
    return (
        f"Here is what `{last['tool']}` returned:\n\n"
        f"```json\n{result[:1500]}\n```"
    )


async def _run_agent_ollama(
    session: Any | None,
    tools: list[dict[str, Any]],
    history: list[dict[str, str]],
    user_message: str,
    model: str | None = None,
    scope: dict[str, Any] | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Yield UI events for one chat turn: status, token, reset, step, final."""
    # Chit-chat is answered directly; otherwise a 2B model will happily run
    # three failing cluster calls to say hello.
    if is_smalltalk(user_message):
        yield {"type": "status", "text": "Greeting…"}
        yield {"type": "token", "text": CAPABILITIES}
        yield {"type": "final", "content": CAPABILITIES, "steps": []}
        return

    messages: list[dict[str, str]] = [
        {"role": "system", "content": build_system_prompt(tools, scope)},
        *history,
        {"role": "user", "content": user_message},
    ]
    tool_names = ", ".join(tool["name"] for tool in tools) or "none"
    display_model = model or config.OLLAMA_MODEL
    trace: list[dict[str, Any]] = []
    step_id = 0
    final_text = ""
    tools_used = 0
    error_streak = 0
    forced_answer = False
    attempts = 0
    unknown_tools = 0

    while attempts < config.MAX_TOOL_ROUNDS + 3:
        attempts += 1
        # Stop tool use after the budget is spent or after repeated failures,
        # otherwise a small model loops through tools forever.
        answer_only = tools_used >= config.MAX_TOOL_ROUNDS or error_streak >= 2
        if answer_only and not forced_answer:
            forced_answer = True
            messages.append({"role": "user", "content": FORCE_ANSWER})
            yield {"type": "status", "text": "Summarizing what the tools returned…"}
        elif attempts == 1:
            yield {"type": "status", "text": f"Thinking with {display_model}…"}
        else:
            yield {"type": "status", "text": "Reviewing tool output…"}

        buffer = ""
        emitted = False
        # The first reply is where a weak model most often emits protocol
        # noise, so buffer it and reveal only once it is classified.
        stream_round = attempts > 1
        silent = False
        decided = False

        async for delta in llm.chat_stream(messages, model=model):
            buffer += delta
            if not stream_round or silent:
                continue
            if decided:
                yield {"type": "token", "text": delta}
                continue

            normalized = normalize_protocol(buffer)
            stripped = normalized.lstrip()
            if not stripped:
                continue

            answer_match = re.match(r"answer\s*:\s*", stripped, re.IGNORECASE)
            if answer_match:
                rest = stripped[answer_match.end():]
                if rest:
                    decided = True
                    yield {"type": "token", "text": rest}
                continue

            if re.match(r"(tool\s*:|```|\{)", stripped, re.IGNORECASE):
                silent = True
                continue

            if "answer:".startswith(stripped.lower()[:7]):
                continue

            first_line = stripped.split("\n", 1)[0]
            looks_like_plan = bool(re.match(
                r"\s*(#{1,6}\s|\d+[).]\s|here('s| is)|sure|let me|i will|i'll|okay|ok,)",
                first_line, re.IGNORECASE))
            if looks_like_plan:
                continue
            if "\n" not in stripped and len(stripped) < 60:
                continue

            decided = True
            yield {"type": "token", "text": stripped}

        messages.append({"role": "assistant", "content": buffer})
        kind, payload = parse_round(normalize_protocol(buffer), tools)

        if kind == "tool" and answer_only:
            final_text = _fallback_answer(trace)
            break

        if kind == "tool":
            name, args = payload
            bogus = placeholder_arguments(args)
            if bogus and session is not None:
                yield {
                    "type": "status",
                    "text": f"Discarding placeholder arguments: {', '.join(bogus)}",
                }
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"TOOL RESULT: not executed. The arguments {bogus} are "
                            "placeholders. Use real values taken from the user's "
                            "message or call a tool that needs no arguments "
                            f"(available: {tool_names}). Reply with TOOL: or ANSWER:."
                        ),
                    }
                )
                continue

            if session is None or name not in {tool["name"] for tool in tools}:
                unknown_tools += 1
                if session is None or unknown_tools > 1:
                    # The model is inventing tools (often bare kubectl commands).
                    # Stop the loop and answer with whatever prose it produced.
                    cleaned = ANSWER_MARKER.split(normalize_protocol(buffer))[-1]
                    cleaned = re.sub(r"TOOL\s*:\s*.*", "", cleaned, flags=re.IGNORECASE).strip()
                    final_text = cleaned or (
                        "I can't run that as an MCP tool. Available tools: "
                        f"{tool_names}."
                    )
                    break
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"TOOL RESULT: tool '{name}' does not exist. "
                            f"Available tools: {tool_names}. "
                            "Reply with ANSWER: explaining this to the user."
                        ),
                    }
                )
                yield {
                    "type": "status",
                    "text": f"Unknown tool '{name}', asking the model to correct itself…",
                }
                continue

            step_id += 1
            if emitted:
                # Drop the cosmetic preamble so the bubble only holds the answer.
                yield {"type": "reset"}
            step: dict[str, Any] = {
                "id": step_id,
                "tool": name,
                "args": args,
                "status": "running",
                "result": "",
                "duration_ms": 0,
            }
            trace.append(step)
            yield {"type": "step", "step": dict(step)}

            if is_mutating(name):
                token = confirmations.GATE.new()
                yield {"type": "confirm", "token": token, "step": dict(step)}
                approved = await confirmations.GATE.wait(
                    token, config.TOOL_APPROVAL_TIMEOUT
                )
                if not approved:
                    step["status"] = "denied"
                    step["ok"] = False
                    step["result"] = (
                        "Blocked: the user denied this mutating tool call."
                    )
                    yield {"type": "step", "step": dict(step)}
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                f"TOOL RESULT ({name}): not executed. The user "
                                "denied it. Do not retry. Tell them the action was "
                                "blocked. Reply with ANSWER:."
                            ),
                        }
                    )
                    continue

            started = time.time()
            outcome = await mcp_client.call_tool(session, name, args)
            tools_used += 1
            error_streak = 0 if outcome["ok"] else error_streak + 1
            step["duration_ms"] = int((time.time() - started) * 1000)
            step["status"] = "ok" if outcome["ok"] else "error"
            step["ok"] = outcome["ok"]
            step["result"] = mcp_client.truncate(outcome["text"])
            yield {"type": "step", "step": dict(step)}

            messages.append(
                {
                    "role": "user",
                    "content": (
                        f"USER QUESTION: {user_message}\n"
                        f"TOOL RESULT ({name}):\n"
                        f"{mcp_client.compact_for_model(outcome['text'])}\n"
                        "If this answers the question, reply with ANSWER: now. "
                        "Otherwise call one more tool with TOOL: ..."
                    ),
                }
            )
            continue

        final_text = payload if isinstance(payload, str) else buffer
        break

    if trace and all_tools_failed(trace):
        # Every tool failed, so nothing the model says can be grounded: replace
        # the (usually hallucinated) answer with the real error.
        yield {"type": "status", "text": "Tool calls failed — reporting the real error"}
        final_text = _fallback_answer(trace)
        emitted = False

    if not final_text.strip():
        final_text = _fallback_answer(trace) if trace else (
            "I could not produce an answer for that request. Try rephrasing it."
        )

    if not emitted:
        yield {"type": "token", "text": final_text}

    yield {"type": "final", "content": final_text.strip(), "steps": trace}


# ---------------------------------------------------------------------------
# Native tool calling (OpenRouter and other OpenAI-compatible providers)
# ---------------------------------------------------------------------------

NATIVE_SYSTEM_PROMPT = (
    "You are KubePilot, a Kubernetes SRE assistant inside a chat app.\n"
    "You can inspect a LIVE Kubernetes cluster through the provided tools.\n"
    "Rules\n"
    "- Use tools whenever the answer depends on cluster state. Never invent pods, "
    "nodes, counts, statuses or logs.\n"
    "- If the question needs no cluster data (greetings, general Kubernetes "
    "questions), answer directly without tools.\n"
    "- If the user names no namespace, look up the real namespaces instead of "
    'assuming "default".\n'
    "- Call several tools in one turn only when the question really needs it.\n"
    "- After the tools return, answer the user's original question.\n"
    "- Summarise results in readable Markdown (short lists or a small table). "
    "Never dump raw JSON blobs.\n"
    "- Keep answers under ~150 words unless the user asks for detail.\n"
    "- If a tool fails, say which one and what to check. Do not fabricate data.\n"
)


def openai_tool_specs(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    specs = []
    for tool in tools:
        schema = tool.get("inputSchema") or {"type": "object", "properties": {}}
        if not isinstance(schema, dict):
            schema = {"type": "object", "properties": {}}
        schema = {k: v for k, v in schema.items() if k not in ("$schema", "additionalProperties")}
        schema.setdefault("type", "object")
        description = " ".join((tool.get("description") or "").split())[:400]
        specs.append(
            {
                "type": "function",
                "function": {
                    "name": tool["name"],
                    "description": description,
                    "parameters": schema,
                },
            }
        )
    return specs


def _parse_arguments(raw: str) -> tuple[dict[str, Any], str | None]:
    if not (raw or "").strip():
        return {}, None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}, "the arguments were not valid JSON"
    if not isinstance(parsed, dict):
        return {}, "the arguments must be a JSON object"
    return parsed, None


async def _run_agent_native(
    session: Any | None,
    tools: list[dict[str, Any]],
    history: list[dict[str, str]],
    user_message: str,
    model: str | None = None,
    scope: dict[str, Any] | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Tool loop for providers with native function calling (OpenRouter)."""
    if is_smalltalk(user_message):
        yield {"type": "status", "text": "Greeting…"}
        yield {"type": "token", "text": CAPABILITIES}
        yield {"type": "final", "content": CAPABILITIES, "steps": []}
        return

    specs = openai_tool_specs(tools)
    by_name = {tool["name"]: tool for tool in tools}
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": NATIVE_SYSTEM_PROMPT + scope_block(scope)},
        *history,
        {"role": "user", "content": user_message},
    ]
    display_model = model or llm.active_model()
    trace: list[dict[str, Any]] = []
    step_id = 0
    tools_used = 0
    emitted = False
    final_text = ""

    for round_no in range(config.MAX_TOOL_ROUNDS + 1):
        allow_tools = session is not None and specs and tools_used < config.MAX_TOOL_ROUNDS
        if round_no == 0:
            yield {"type": "status", "text": f"Thinking with {display_model}…"}
        elif allow_tools:
            yield {"type": "status", "text": "Reviewing tool output…"}
        else:
            yield {"type": "status", "text": "Writing the answer…"}

        text_parts: list[str] = []
        calls: list[dict[str, str]] = []
        async for event in llm.openrouter_stream(
            messages, specs if allow_tools else None, model=model
        ):
            if event["type"] == "token":
                text_parts.append(event["text"])
                emitted = True
                yield {"type": "token", "text": event["text"]}
            elif event["type"] == "done":
                calls = event.get("tool_calls") or []

        text = "".join(text_parts).strip()
        if not calls:
            final_text = text
            break

        if emitted:
            # Discard a spoken preamble; the answer comes after the tools.
            yield {"type": "reset"}
            emitted = False

        assistant: dict[str, Any] = {"role": "assistant", "content": text}
        assistant["tool_calls"] = [
            {
                "id": call.get("id") or f"call_{round_no}_{index}",
                "type": "function",
                "function": {
                    "name": call["name"],
                    "arguments": call.get("arguments") or "{}",
                },
            }
            for index, call in enumerate(calls)
        ]
        messages.append(assistant)

        for call in assistant["tool_calls"]:
            name = call["function"]["name"]
            args, problem = _parse_arguments(call["function"]["arguments"])

            if name not in by_name:
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call["id"],
                        "content": (
                            f"Tool '{name}' does not exist. Available tools: "
                            f"{', '.join(by_name)}. Answer the user without it."
                        ),
                    }
                )
                yield {"type": "status", "text": f"Unknown tool '{name}' — ignored"}
                continue

            properties = by_name[name].get("inputSchema", {}).get("properties") or {}
            if properties:
                args = {key: value for key, value in args.items() if key in properties}

            step_id += 1
            step: dict[str, Any] = {
                "id": step_id,
                "tool": name,
                "args": args,
                "status": "running",
                "result": "",
                "duration_ms": 0,
            }
            trace.append(step)
            yield {"type": "step", "step": dict(step)}

            if is_mutating(name):
                token = confirmations.GATE.new()
                yield {"type": "confirm", "token": token, "step": dict(step)}
                approved = await confirmations.GATE.wait(
                    token, config.TOOL_APPROVAL_TIMEOUT
                )
                if not approved:
                    step["status"] = "denied"
                    step["ok"] = False
                    step["result"] = (
                        "Blocked: the user denied this mutating tool call."
                    )
                    yield {"type": "step", "step": dict(step)}
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call["id"],
                            "content": (
                                "The user denied this action. It was not "
                                "executed. Do not retry it. Tell the user it was "
                                "blocked."
                            ),
                        }
                    )
                    continue

            if problem:
                step["status"] = "error"
                step["ok"] = False
                step["result"] = f"Invalid arguments: {problem}"
                yield {"type": "step", "step": dict(step)}
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call["id"],
                        "content": f"Invalid arguments: {problem}. Call it again with valid JSON.",
                    }
                )
                continue

            started = time.time()
            outcome = await mcp_client.call_tool(session, name, args)
            tools_used += 1
            step["duration_ms"] = int((time.time() - started) * 1000)
            step["status"] = "ok" if outcome["ok"] else "error"
            step["ok"] = outcome["ok"]
            step["result"] = mcp_client.truncate(outcome["text"])
            yield {"type": "step", "step": dict(step)}
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": step["result"] or "(empty result)",
                }
            )

    if trace and all_tools_failed(trace):
        yield {"type": "status", "text": "Tool calls failed — reporting the real error"}
        final_text = _fallback_answer(trace)
        emitted = False

    if not final_text.strip():
        final_text = _fallback_answer(trace) if trace else (
            "I could not produce an answer for that request. Try rephrasing it."
        )

    if not emitted:
        yield {"type": "token", "text": final_text}

    yield {"type": "final", "content": final_text.strip(), "steps": trace}


async def run_agent(
    session: Any | None,
    tools: list[dict[str, Any]],
    history: list[dict[str, str]],
    user_message: str,
    model: str | None = None,
    scope: dict[str, Any] | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Dispatch to the provider-specific tool loop."""
    runner = _run_agent_native if config.LLM_PROVIDER == "openrouter" else _run_agent_ollama
    async for event in runner(session, tools, history, user_message, model=model, scope=scope):
        yield event
