import json
import os
from dotenv import load_dotenv
from openai import OpenAI
from tools import TOOL_SCHEMAS, WorkspaceTransaction

load_dotenv()

BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")

SYSTEM_PROMPT = """You are a fast, expert web developer assistant.
You have tools to create directories, list files, read files, and write files inside a workspace.
When asked to build a website:
1. Create the project directory and write clean, concise, modern HTML, CSS, and JS files.
2. Call multiple write_file tools in the same turn whenever possible to save time.
3. When asked to edit an existing website, call list_files or read_file first so you don't break existing code.
4. Tell the user the exact entry file path (e.g., 'cafe/index.html') when finished.
"""


def run_agent_stream(
    messages: list[dict],
    session_id: str,
    user_api_key: str | None = None,
    max_steps: int = 10,
):
    """Streams live tool logs, preview triggers, and final text tokens."""
    api_key = (user_api_key or "").strip() or os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise ValueError("No API key configured. Please enter your own Gemini API key.")

    client = OpenAI(api_key=api_key, base_url=BASE_URL)
    full_messages = [{"role": "system", "content": SYSTEM_PROMPT}] + messages

    source_tag = "[Used: Your API Key]" if user_api_key else "[Used: Server Free Tier]"
    yield {"type": "log", "text": source_tag}

    pending_previews: list[str] = []

    with WorkspaceTransaction(session_id) as tx:
        for step in range(max_steps):
            print(f"--- [{session_id[:8]}] Step {step + 1}: Calling LLM (streaming)... ---")
            stream = client.chat.completions.create(
                model=MODEL,
                messages=full_messages,
                tools=TOOL_SCHEMAS,
                tool_choice="auto",
                stream=True,
            )

            assistant_text = ""
            tool_calls_map: dict[int, dict] = {}

            for chunk in stream:
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta

                # Stream text tokens immediately to the browser
                if delta.content:
                    assistant_text += delta.content
                    yield {"type": "token", "text": delta.content}

                # Reassemble streamed tool call chunks (preserving Gemini thought_signature / extra_content)
                if delta.tool_calls:
                    for tc in delta.tool_calls:
                        idx = tc.index if tc.index is not None else 0
                        if idx not in tool_calls_map:
                            tool_calls_map[idx] = {
                                "id": tc.id or f"call_{step}_{idx}",
                                "type": "function",
                                "function": {"name": "", "arguments": ""},
                            }
                        if tc.id:
                            tool_calls_map[idx]["id"] = tc.id
                        if tc.function and tc.function.name:
                            tool_calls_map[idx]["function"]["name"] += tc.function.name
                        if tc.function and tc.function.arguments:
                            tool_calls_map[idx]["function"]["arguments"] += tc.function.arguments

                        # Preserve provider-specific metadata (e.g. extra_content.google.thought_signature)
                        extra_content = getattr(tc, "extra_content", None)
                        if extra_content is None and getattr(tc, "model_extra", None):
                            extra_content = tc.model_extra.get("extra_content")
                        if extra_content is not None:
                            if hasattr(extra_content, "model_dump"):
                                extra_content = extra_content.model_dump(exclude_none=True)
                            tool_calls_map[idx]["extra_content"] = extra_content

                        if getattr(tc, "model_extra", None):
                            for k, v in tc.model_extra.items():
                                if k == "extra_content" or v is None:
                                    continue
                                if hasattr(v, "model_dump"):
                                    v = v.model_dump(exclude_none=True)
                                tool_calls_map[idx][k] = v

            # If no tools were called, the model finished cleanly — commit staged files atomically
            if not tool_calls_map:
                if tx.commit():
                    yield {
                        "type": "log",
                        "text": f"[Committed {tx.change_count} change(s) atomically]",
                    }
                    if pending_previews:
                        # Prefer an entry index.html if multiple HTML files were written
                        entry = next(
                            (p for p in pending_previews if p.lower().endswith("index.html")),
                            pending_previews[-1],
                        )
                        yield {"type": "preview", "path": entry}
                print(f"--- [{session_id[:8]}] Done! ---")
                yield {"type": "done"}
                return

            # Save the assistant's tool-call turn to history
            tool_calls_list = [tool_calls_map[i] for i in sorted(tool_calls_map.keys())]
            full_messages.append({
                "role": "assistant",
                "content": assistant_text or None,
                "tool_calls": tool_calls_list,
            })

            # Execute each tool strictly inside the staging workspace
            for tc in tool_calls_list:
                fn_name = tc["function"]["name"]
                raw_args = tc["function"]["arguments"] or "{}"
                fn_args = json.loads(raw_args) if raw_args.strip() else {}
                path_arg = fn_args.get("path", "")

                print(f"Running tool (staged): {fn_name}({path_arg})")

                result, mutated = tx.execute_tool(fn_name, fn_args)
                yield {"type": "log", "text": f"{fn_name}({path_arg}) -> {result}"}

                # Queue preview trigger — only emitted after atomic commit succeeds
                if mutated and fn_name == "write_file" and path_arg.lower().endswith(".html"):
                    pending_previews.append(path_arg)

                full_messages.append({
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "content": result,
                })

        # Max steps reached without clean completion — roll back staged changes
        tx.rollback()
        yield {
            "type": "log",
            "text": "[Rolled back uncommitted changes — reached maximum steps]",
        }
        yield {
            "type": "token",
            "text": "\nReached maximum steps before finishing. Rolled back uncommitted changes so your previous workspace stays consistent.",
        }
        yield {"type": "done"}