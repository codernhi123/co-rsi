# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Guard the pinned Jiuwen OpenAI receiver against a clean but incomplete EOF."""

import ast
import logging
from pathlib import Path

MARKER = "# CO-RSI: require an explicit OpenAI stream terminal choice"
DELIVERY_MARKER = "# CO-RSI: publish model text only after a complete response"
RETRY_MARKER = "# CO-RSI: reset transient retries after a successful model call"


def guard_retry_source(source):
    """A recovered request must not consume the next request's retry allowance."""
    if RETRY_MARKER in source:
        return source
    tree = ast.parse(source)
    classes = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "ModelAnomalyDetectionRail"]
    if len(classes) != 1:
        raise ValueError("Unsupported Jiuwen transient retry layout")
    methods = {n.name: n for n in classes[0].body if isinstance(n, ast.AsyncFunctionDef)}
    if "after_model_call" in methods or "inspect_stream_chunk" not in methods:
        raise ValueError("Unsupported Jiuwen transient retry hooks")
    # This explicit source patch is for the pinned single-session CLI backend.
    # Leave consecutive-failure exhaustion and provider error classification intact.
    if source.count("self.transient_retry_count = 0") != 3:
        raise ValueError("Unsupported Jiuwen transient retry counters")
    lines = source.splitlines(keepends=True)
    index = methods["inspect_stream_chunk"].lineno - 1
    insertion = (
        "    " + RETRY_MARKER + "\n"
        "    async def after_model_call(self, ctx: AgentCallbackContext) -> None:\n"
        "        self.transient_retry_count = 0\n\n"
    )
    result = "".join(lines[:index]) + insertion + "".join(lines[index:])
    compile(result, "guarded_model_anomaly_detection_rail.py", "exec")
    return result


def guard_agent_source(source):
    """Keep per-call text private until stream validation, allowing native retries.

    Chunks still reach the native accumulator, timeout and anomaly inspectors.
    Tools remain behind the existing successful-model-call boundary. Only the
    two public text writes are delayed; failed-call text is discarded.
    """
    if DELIVERY_MARKER in source:
        return source
    tree = ast.parse(source)
    methods = [n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "_railed_model_call"]
    if len(methods) != 1:
        raise ValueError("Unsupported Jiuwen model delivery layout")
    method = methods[0]
    lines = source.splitlines(keepends=True)
    first_line, last_line = method.lineno - 1, method.end_lineno
    block = "".join(lines[first_line:last_line])
    anchor = "        ctx.extra[MODEL_VISIBLE_OUTPUT_EMITTED_KEY] = False\n"
    if block.count(anchor) != 1:
        raise ValueError("Unsupported Jiuwen visible-output layout")
    block = block.replace(anchor, anchor + "        " + DELIVERY_MARKER + "\n        pending_model_output = []\n", 1)
    start = block.index("                if chunk.reasoning_content:")
    end = block.index("        except Exception as exc:", start)
    writes = block[start:end]
    flag = "                    ctx.extra[MODEL_VISIBLE_OUTPUT_EMITTED_KEY] = True\n"
    writer = "                    await session.write_stream(\n"
    if writes.count(flag) != 2 or writes.count(writer) != 2:
        raise ValueError("Unsupported Jiuwen model text writes")
    writes = writes.replace(flag, "").replace(writer, "                    pending_model_output.append(\n")
    block = block[:start] + writes + block[end:]
    anchor = "        self._raise_for_model_response_error(ai_message)\n        if ai_message.usage_metadata:"
    if block.count(anchor) != 1:
        raise ValueError("Unsupported Jiuwen response validation boundary")
    block = block.replace(
        anchor,
        "        self._raise_for_model_response_error(ai_message)\n"
        "        for pending_output in pending_model_output:\n"
        "            ctx.extra[MODEL_VISIBLE_OUTPUT_EMITTED_KEY] = True\n"
        "            await session.write_stream(pending_output)\n"
        "        if ai_message.usage_metadata:",
        1,
    )
    result = "".join(lines[:first_line]) + block + "".join(lines[last_line:])
    compile(result, "guarded_react_agent.py", "exec")
    return result


def guard_stream_source(source):
    if MARKER in source:
        return source
    tree = ast.parse(source)
    classes = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "OpenAIModelClient"]
    members = (node for cls in classes for node in cls.body)
    methods = [n for n in members if isinstance(n, ast.AsyncFunctionDef) and n.name == "stream"]
    if len(methods) != 1:
        raise ValueError("Unsupported Jiuwen OpenAI stream layout")
    method = methods[0]
    lines = source.splitlines(keepends=True)
    first_line, last_line = method.lineno - 1, method.end_lineno
    block = "".join(lines[first_line:last_line])
    anchor = "            final_message = None\n"
    if block.count(anchor) != 1:
        raise ValueError("Unsupported Jiuwen OpenAI accumulator layout")
    block = block.replace(anchor, "            " + MARKER + "\n            terminal_seen = False\n" + anchor, 1)
    changed = []
    yields = 0
    for line in block.splitlines(keepends=True):
        stripped = line.strip()
        if stripped in ("yield parsed_chunk", "yield parsed_result"):
            value = stripped.split()[1]
            indent = line[: len(line) - len(line.lstrip())]
            changed.extend(
                [
                    indent + f'if getattr({value}, "finish_reason", None) not in (None, "", "null"):\n',
                    indent + "    terminal_seen = True\n",
                ]
            )
            yields += 1
        changed.append(line)
    if yields != 3:
        raise ValueError("Unsupported Jiuwen OpenAI stream branches")
    block = "".join(changed)
    start = block.index("            final_message = None")
    boundary = block.index("            if tracer_record_data:", start)
    block = (
        block[:boundary] + "            if not terminal_seen:\n"
        "                raise httpx.RemoteProtocolError(\n"
        '                    "Incomplete OpenAI stream: EOF before terminal finish_reason")\n\n' + block[boundary:]
    )
    result = "".join(lines[:first_line]) + block + "".join(lines[last_line:])
    compile(result, "guarded_openai_model_client.py", "exec")
    return result


def main():
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("--agent-source", type=Path)
    parser.add_argument("--retry-source", type=Path)
    args = parser.parse_args()
    original = args.source.read_text(encoding="utf-8")
    guarded = guard_stream_source(original)
    # Validate both pinned layouts before modifying either file.
    agent_original = args.agent_source.read_text(encoding="utf-8") if args.agent_source else None
    agent_guarded = guard_agent_source(agent_original) if agent_original is not None else None
    retry_original = args.retry_source.read_text(encoding="utf-8") if args.retry_source else None
    retry_guarded = guard_retry_source(retry_original) if retry_original is not None else None
    if guarded != original:
        args.source.write_text(guarded, encoding="utf-8")
    if agent_guarded is not None and agent_guarded != agent_original:
        args.agent_source.write_text(agent_guarded, encoding="utf-8")
    if retry_guarded is not None and retry_guarded != retry_original:
        args.retry_source.write_text(retry_guarded, encoding="utf-8")
    logging.getLogger(__name__).info("Jiuwen OpenAI stream terminal guard installed")


if __name__ == "__main__":
    main()
