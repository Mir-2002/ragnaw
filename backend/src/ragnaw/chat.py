"""The question → tools → answer loop, as a stream of events for the SSE endpoint.

Events, in order: any number of `status` (one per tool call) and `token` (answer text),
then `sources`, then `done`. On failure, a single `error` replaces the rest.
"""

import asyncio
import json
import logging
from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import dataclass
from typing import Any, Protocol

import anyio.to_thread

from ragnaw.llm import ProvidersUnavailable, Token, Turn
from ragnaw.text import normalize
from ragnaw.tools import ToolBox

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """You are RAGNaw. You answer questions about Pokémon using only your tools, which hold PokeAPI data for every Pokémon, form, move and ability as of the latest games.

Getting the facts:
- Call a tool for each part of the question. Named Pokémon: one get_pokemon call with all of their names, even if misspelled. Lists filtered by type, ability, stats or generation: filter_pokemon with every filter the question mentions. Lore and descriptions: search_knowledge.
- If a tool returns an error, fix the call (e.g. use a suggested name) or say what failed.
- You may use general knowledge to decide what to look up (e.g. which Pokémon are the Gen 5 starters), since the data doesn't record that. Every fact you state still comes from tool results.

Writing the answer:
- State only facts found in this conversation's tool results. Leave out anything they don't contain, even if you believe it: no move lists, dates, game mechanics or tips from memory.
- If the results don't answer the question, say so plainly.
- Only answer Pokémon questions; politely decline anything else.
- Be concise: a direct answer, then a short list or small table if it helps. Use Markdown. Don't mention tools or JSON."""

BUSY_MESSAGE = "RAGNaw is getting a lot of questions right now. Try again in a minute."
FAILED_MESSAGE = "Something went wrong while answering. Try again."


class Streamer(Protocol):
    def stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        tool_choice: str = "auto",
        prefer: str | None = None,
    ) -> AsyncGenerator[Token | Turn]: ...


@dataclass(frozen=True)
class Event:
    name: str
    data: Any


def status_label(tool: str, arguments: str) -> str:
    try:
        args = json.loads(arguments or "{}")
    except json.JSONDecodeError:
        args = {}
    args = args if isinstance(args, dict) else {}
    names = args.get("names") if isinstance(args.get("names"), list) else []
    name = args.get("name") or args.get("pokemon") or "/".join(args.get("types") or [])
    labels = {
        "search_knowledge": f"Searching the Pokédex for “{args.get('query', '')}”",
        "get_pokemon": f"Looking up {join(names)}",
        "filter_pokemon": "Filtering Pokémon",
        "get_type_matchups": f"Checking type matchups for {name}",
        "get_evolution_chain": f"Tracing {name}'s evolution line",
        "get_move": f"Looking up the move {name}",
        "get_ability": f"Looking up the ability {name}",
    }
    return labels.get(tool, "Thinking")


def join(items: list) -> str:
    """Snivy, Tepig and Oshawott."""
    items = [str(i) for i in items]
    if len(items) < 2:
        return "".join(items)
    return f"{', '.join(items[:-1])} and {items[-1]}"


def fit(data: dict, max_chars: int) -> str:
    """Serialize a tool result, dropping trailing list items until it fits the budget."""
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    while len(text) > max_chars and isinstance(data.get("results"), list) and data["results"]:
        data = {**data, "results": data["results"][:-1], "truncated": True}
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return text if len(text) <= max_chars else text[:max_chars] + "…(truncated)"


def cited(sources: list[dict], question: str, answer: str) -> list[dict]:
    """The sources the question or answer mentions by name, one per name.

    The question counts too: "What is Gengar weak to?" can be answered without repeating
    "Gengar".

    Search returns neighbours the model didn't use (Medicham for a Mimikyu question), and an
    entity can arrive both as a Pokédex hit and a get_pokemon result; the sprite wins.
    """
    text = f" {normalize(question)} {normalize(answer)} "
    kept: dict[str, dict] = {}
    for source in sources:
        title = normalize(source["title"])
        if not title or f" {title} " not in text:
            continue
        if title not in kept or (source.get("image") and not kept[title].get("image")):
            kept[title] = source
    return list(kept.values())


async def until(
    deadline: float, items: AsyncGenerator[Token | Turn]
) -> AsyncGenerator[Token | Turn]:
    """Pass items through, raising TimeoutError if one isn't ready by the deadline.

    The timeout covers each wait, not the yields, so it never fires in the consumer's code.
    """
    try:
        while True:
            try:
                async with asyncio.timeout_at(deadline):
                    item = await anext(items)
            except StopAsyncIteration:
                return
            yield item
    finally:
        await items.aclose()


class Agent:
    def __init__(
        self,
        router: Streamer,
        tools: ToolBox,
        max_tool_rounds: int,
        max_tool_result_chars: int,
        max_answer_seconds: float = 90,
    ):
        self.router = router
        self.tools = tools
        self.max_tool_rounds = max_tool_rounds
        self.max_tool_result_chars = max_tool_result_chars
        self.max_answer_seconds = max_answer_seconds

    async def answer(self, question: str) -> AsyncIterator[Event]:
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": question},
        ]
        sources: dict[str, dict] = {}  # by URL
        answer: list[str] = []
        provider: str | None = None
        deadline = asyncio.get_running_loop().time() + self.max_answer_seconds

        try:
            for round_ in range(self.max_tool_rounds + 1):
                # The last round sends no tools, so the model has to answer with what it
                # has. (tool_choice="none" isn't enough: Groq fails the whole response when
                # gpt-oss tries a call anyway.)
                last = round_ == self.max_tool_rounds
                turn: Turn | None = None
                stream = self.router.stream(
                    messages,
                    [] if last else self.tools.specs,
                    prefer=provider,
                )
                async for item in until(deadline, stream):
                    if isinstance(item, Token):
                        answer.append(item.text)
                        yield Event("token", {"text": item.text})
                    else:
                        turn = item
                if turn is None:
                    raise RuntimeError("stream ended without a turn")
                provider = turn.provider

                # On the last round, ignore tool calls from a provider that made them anyway.
                if not turn.tool_calls or last:
                    if not turn.content:
                        raise RuntimeError("model returned no answer")
                    yield Event("sources", cited(list(sources.values()), question, "".join(answer)))
                    done = {"provider": provider, "rounds": round_ + 1}
                    yield Event("done", {**done, "truncated": turn.truncated})
                    return

                messages.append(
                    {
                        "role": "assistant",
                        "content": turn.content or None,
                        "tool_calls": [c.as_message_part() for c in turn.tool_calls],
                    }
                )
                for call in turn.tool_calls:
                    yield Event("status", {"text": status_label(call.name, call.arguments)})
                    # Search embeds the query on CPU; keep it off the event loop.
                    result = await anyio.to_thread.run_sync(
                        self.tools.run, call.name, call.arguments
                    )
                    for source in result.sources:
                        sources.setdefault(source["url"], source)
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.id,
                            "content": fit(result.data, self.max_tool_result_chars),
                        }
                    )
        except TimeoutError:
            logger.warning("Answer stopped after %.0fs", self.max_answer_seconds)
            if answer:
                yield Event("sources", cited(list(sources.values()), question, "".join(answer)))
                yield Event(
                    "done", {"provider": provider or "", "rounds": round_ + 1, "truncated": True}
                )
            else:
                yield Event("error", {"message": BUSY_MESSAGE})
        except ProvidersUnavailable:
            yield Event("error", {"message": BUSY_MESSAGE})
        except Exception:  # the stream's last stop: report instead of cutting it off
            logger.exception("chat failed for question %r", question)
            yield Event("error", {"message": FAILED_MESSAGE})
