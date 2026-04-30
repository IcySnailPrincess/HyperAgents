"""SDK-native tool-use adapter for OpenAI Responses API models.

Mirrors agent.llm_withtools.chat_with_agent's contract but uses
openai.OpenAI().responses.create(tools=[...]) so the model gets
schema-validated tool calls and structured function_call /
function_call_output items instead of the regex-over-prose protocol.

Drop-in: returns new_msg_history as [{role, text}, ...] with the final
assistant message wrapped as <json>{"response": "<text>"}</json> so
existing extract_jsons consumers (e.g. task_agent.py:37) still work.
"""
import json

import openai

from agent.tools import load_tools

MAX_TOKENS = 16384
REASONING_EFFORT = "medium"


def chat_with_agent_native_openai(
    msg,
    model,
    msg_history=None,
    logging=print,
    tools_available=[],
    max_tool_calls=40,
):
    if msg_history is None:
        msg_history = []

    # Strip the LiteLLM provider prefix; OpenAI SDK takes the raw model id.
    model_id = model.split("/", 1)[1] if "/" in model else model

    # Load HA's tools (bash, editor, ...) — same path as the prose loop.
    ha_tools = load_tools(logging=logging, names=tools_available)
    tools_dict = {t["info"]["name"]: t for t in ha_tools}

    # Translate to Responses-API tools= shape. HA's input_schema is JSON Schema.
    openai_tools = [
        {
            "type": "function",
            "name": t["info"]["name"],
            "description": t["info"]["description"],
            "parameters": t["info"]["input_schema"],
        }
        for t in ha_tools
    ]

    # Build the running input list. For the first turn, msg_history is plain
    # role/text dicts (HA's format); we re-format each into a {role, content}
    # message item that responses.create accepts.
    input_items = []
    for m in msg_history:
        text = m.get("text") if "text" in m else m.get("content", "")
        input_items.append({"role": m["role"], "content": text})
    input_items.append({"role": "user", "content": msg})

    logging(f"Input: {repr(msg)}")
    client = openai.OpenAI()
    num_tool_calls = 0
    final_text = ""

    try:
        while True:
            kwargs = {
                "model": model_id,
                "input": input_items,
                "max_output_tokens": MAX_TOKENS,
                "parallel_tool_calls": False,
            }
            if openai_tools:
                kwargs["tools"] = openai_tools
            # Reasoning effort is only honored by reasoning-capable models;
            # passing it to chat models is a no-op the SDK silently drops.
            kwargs["reasoning"] = {"effort": REASONING_EFFORT}
            response = client.responses.create(**kwargs)
            logging(f"Output: {repr(response.output)}")

            # Append every output item back into the running input list so the
            # next call sees the full conversation. function_call items must
            # be re-sent verbatim alongside their function_call_output replies.
            assistant_items = []
            text_chunks = []
            tool_calls = []
            for item in response.output:
                itype = getattr(item, "type", None)
                if itype == "function_call":
                    assistant_items.append({
                        "type": "function_call",
                        "call_id": item.call_id,
                        "name": item.name,
                        "arguments": item.arguments,
                    })
                    tool_calls.append(item)
                elif itype == "message":
                    parts = []
                    for c in item.content:
                        ctype = getattr(c, "type", None)
                        if ctype == "output_text":
                            parts.append(c.text)
                            text_chunks.append(c.text)
                        elif ctype == "refusal":
                            text_chunks.append(c.refusal)
                    assistant_items.append({
                        "role": "assistant",
                        "content": "\n".join(parts),
                    })
                elif itype == "reasoning":
                    # Don't echo reasoning summaries back into the input —
                    # the API tracks reasoning state server-side via
                    # previous_response_id; for stateless turn-by-turn use,
                    # dropping these is fine.
                    pass
            input_items.extend(assistant_items)

            if not tool_calls:
                final_text = "\n".join(text_chunks)
                break

            if max_tool_calls > 0 and num_tool_calls >= max_tool_calls:
                logging("Error: Maximum number of tool calls reached.")
                final_text = "\n".join(text_chunks)
                break

            for tc in tool_calls:
                tool_name = tc.name
                try:
                    tool_input = json.loads(tc.arguments) if tc.arguments else {}
                except json.JSONDecodeError:
                    tool_input = {}
                if tool_name in tools_dict:
                    try:
                        out = tools_dict[tool_name]["function"](**tool_input)
                    except Exception as e:
                        out = f"Error executing tool '{tool_name}': {e}"
                else:
                    out = f"Error: Tool '{tool_name}' not found"
                if not isinstance(out, str):
                    out = str(out)
                logging(f"Tool output: {repr(out)}")
                input_items.append({
                    "type": "function_call_output",
                    "call_id": tc.call_id,
                    "output": out,
                })
                num_tool_calls += 1
    except Exception as e:
        logging(f"Error: {str(e)}")
        raise

    # Convert input_items back to HA's [{role, text}] for the caller.
    new_msg_history = []
    for it in input_items:
        if "role" in it and isinstance(it.get("content"), str):
            new_msg_history.append({"role": it["role"], "text": it["content"]})
        elif it.get("type") == "function_call":
            new_msg_history.append({
                "role": "assistant",
                "text": (
                    f'<tool_use name="{it.get("name")}" '
                    f'call_id="{it.get("call_id")}">'
                    f'{it.get("arguments", "")}'
                    f'</tool_use>'
                ),
            })
        elif it.get("type") == "function_call_output":
            new_msg_history.append({
                "role": "user",
                "text": f'<tool_result call_id="{it.get("call_id")}">{it.get("output", "")}</tool_result>',
            })

    # Synthetic terminal entry with <json>{"response": "<final_text>"}</json>
    # so extract_jsons (utils/common.py) finds the expected shape unchanged.
    wrapped = f'<json>\n{json.dumps({"response": final_text})}\n</json>'
    new_msg_history.append({"role": "assistant", "text": wrapped})
    return new_msg_history
