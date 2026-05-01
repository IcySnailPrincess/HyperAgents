"""SDK-native tool-use adapter for Anthropic models.

Mirrors agent.llm_withtools.chat_with_agent's contract but uses
anthropic.Anthropic().messages.create(tools=[...]) directly so the
model gets schema-validated tool calls, parallel tool_use blocks,
structured tool_result content, and the rest of the SDK-native
handshake instead of the regex-over-prose protocol.

Drop-in: returns new_msg_history as [{role, text}, ...] with the final
assistant message wrapped as <json>{"response": "<text>"}</json> so
existing extract_jsons consumers (e.g. task_agent.py:37) still work.
"""
import json

import anthropic

from agent.tools import load_tools

MAX_TOKENS = 16384


def chat_with_agent_native(
    msg,
    model,
    msg_history=None,
    logging=print,
    tools_available=[],
    max_tool_calls=40,
):
    if msg_history is None:
        msg_history = []

    # Strip the LiteLLM provider prefix; Anthropic SDK takes the raw model id.
    model_id = model.split("/", 1)[1] if "/" in model else model

    # Load HA's tools (bash, editor, ...) — same path as the prose loop.
    ha_tools = load_tools(logging=logging, names=tools_available)
    tools_dict = {t["info"]["name"]: t for t in ha_tools}

    # Translate to Anthropic tools= shape. HA's input_schema is already JSON Schema.
    anthropic_tools = [
        {
            "name": t["info"]["name"],
            "description": t["info"]["description"],
            "input_schema": t["info"]["input_schema"],
        }
        for t in ha_tools
    ]

    # Build the running messages list in Anthropic's format.
    messages = []
    for m in msg_history:
        text = m.get("text") if "text" in m else m.get("content", "")
        messages.append({"role": m["role"], "content": text})
    messages.append({"role": "user", "content": msg})

    logging(f"Input: {repr(msg)}")
    client = anthropic.Anthropic()
    num_tool_calls = 0
    final_text = ""

    try:
        while True:
            kwargs = {
                "model": model_id,
                "messages": messages,
                "max_tokens": MAX_TOKENS,
            }
            if anthropic_tools:
                kwargs["tools"] = anthropic_tools
            response = client.messages.create(**kwargs)
            logging(f"Output: {repr(response.content)}")

            # Append assistant blocks (as plain dicts) so they can be re-sent next turn.
            assistant_blocks = []
            for b in response.content:
                if b.type == "text":
                    assistant_blocks.append({"type": "text", "text": b.text})
                elif b.type == "tool_use":
                    assistant_blocks.append({
                        "type": "tool_use",
                        "id": b.id,
                        "name": b.name,
                        "input": b.input,
                    })
            messages.append({"role": "assistant", "content": assistant_blocks})

            tool_use_blocks = [b for b in response.content if b.type == "tool_use"]
            if response.stop_reason != "tool_use" or not tool_use_blocks:
                final_text = "\n".join(
                    b.text for b in response.content if b.type == "text"
                )
                break

            if max_tool_calls > 0 and num_tool_calls >= max_tool_calls:
                logging("Error: Maximum number of tool calls reached.")
                final_text = "\n".join(
                    b.text for b in response.content if b.type == "text"
                )
                break

            # Execute each tool_use and append a tool_result content block per call.
            tool_result_blocks = []
            for tu in tool_use_blocks:
                tool_name = tu.name
                tool_input = tu.input or {}
                if tool_name in tools_dict:
                    try:
                        out = tools_dict[tool_name]["function"](**tool_input)
                        is_error = isinstance(out, str) and out.startswith("Error")
                    except Exception as e:
                        out = f"Error executing tool '{tool_name}': {e}"
                        is_error = True
                else:
                    out = f"Error: Tool '{tool_name}' not found"
                    is_error = True
                if not isinstance(out, str):
                    out = str(out)
                logging(f"Tool output: {repr(out)}")
                tool_result_blocks.append({
                    "type": "tool_result",
                    "tool_use_id": tu.id,
                    "content": out,
                    "is_error": is_error,
                })
                num_tool_calls += 1

            messages.append({"role": "user", "content": tool_result_blocks})
    except Exception as e:
        logging(f"Error: {str(e)}")
        raise

    # Convert Anthropic-shape messages back to HA's [{role, text}] for the caller.
    new_msg_history = []
    for m in messages:
        content = m["content"]
        if isinstance(content, str):
            text = content
        else:
            parts = []
            for b in content:
                btype = b.get("type")
                if btype == "text":
                    parts.append(b.get("text", ""))
                elif btype == "tool_use":
                    parts.append(
                        f'<tool_use name="{b.get("name")}">'
                        f'{json.dumps(b.get("input", {}))}'
                        f'</tool_use>'
                    )
                elif btype == "tool_result":
                    err_marker = " is_error" if b.get("is_error") else ""
                    parts.append(
                        f'<tool_result{err_marker}>{b.get("content", "")}</tool_result>'
                    )
            text = "\n".join(parts)
        new_msg_history.append({"role": m["role"], "text": text})

    # Synthetic terminal entry with <json>{"response": "<final_text>"}</json>
    # so extract_jsons (utils/common.py) finds the expected shape unchanged.
    wrapped = f'<json>\n{json.dumps({"response": final_text})}\n</json>'
    new_msg_history.append({"role": "assistant", "text": wrapped})
    return new_msg_history
