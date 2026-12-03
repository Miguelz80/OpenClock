"""Channel-independent chat logic shared by the Telegram and WhatsApp adapters.

A channel adapter only moves text in and out. Everything else lives here: who is allowed,
commands, reports without AI, free-form questions through ``openclock.assistant``,
conversation history, and the token-usage log.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from openclock import service
from openclock.channels.goal_commands import describe_goal, parse_goal_text
from openclock.channels.messages import LANGUAGES, t, week_report
from openclock.goals import Goal, load_goals_file, parse_goal, save_goals_file
from openclock.library import Library
from openclock.periods import resolve_timezone

log = logging.getLogger("openclock.chat")

MAX_TURNS = 20  # questions per conversation before it restarts (keeps history append-only)
MAX_GOALS = 10  # goals per user, set from the chat

GOAL_WORDS = {"meta", "goal", "objetivo"}
DELETE_WORDS = {"apagar", "remover", "excluir", "delete", "remove"}
ALL_WORDS = {"todas", "tudo", "all"}

COMMANDS = {
    "start": "help",
    "help": "help",
    "ajuda": "help",
    "semana": "week",
    "week": "week",
    "resumo": "week",
    "summary": "week",
    "relatorio": "week",
    "relatório": "week",
    "report": "week",
    "comparar": "compare",
    "compare": "compare",
    "metas": "goals",
    "goals": "goals",
    "novo": "new",
    "new": "new",
    "privacidade": "privacy",
    "privacy": "privacy",
    "meta": "goal_help",
    "goal": "goal_help",
}


@dataclass(frozen=True, slots=True)
class PilotUser:
    #: Telegram chat id, or WhatsApp ``wa_id`` (the phone number in international format).
    chat_id: int | str
    data_dir: Path
    timezone: str
    language: str = "pt"
    weekly_report: bool = True
    name: str | None = None


def parse_users(
    items: Iterable[Mapping[str, Any]],
    source_name: str,
    base_dir: Path,
    id_key: str = "chat_id",
    id_type: type = int,
) -> list[PilotUser]:
    """Validate ``[[user]]`` tables. Relative data folders resolve against ``base_dir``."""
    users: list[PilotUser] = []
    for i, raw in enumerate(items, start=1):
        where = f"{source_name}: user {raw.get('name') or i}"
        if any(k in raw for k in ("token", "api_key", "secret", "access_token")):
            raise ValueError(f"{where}: secrets belong in environment variables, not here")
        try:
            chat_id = id_type(raw[id_key])
            data_dir = Path(raw["data_dir"])
            timezone = str(raw["timezone"])
        except KeyError as exc:
            raise ValueError(f"{where}: '{exc.args[0]}' is required") from exc
        resolve_timezone(timezone)
        language = raw.get("language", "pt")
        if language not in LANGUAGES:
            raise ValueError(f"{where}: language must be one of {', '.join(LANGUAGES)}")
        if not data_dir.is_absolute():
            data_dir = (base_dir / data_dir).resolve()
        users.append(
            PilotUser(
                chat_id=chat_id,
                data_dir=data_dir,
                timezone=timezone,
                language=language,
                weekly_report=bool(raw.get("weekly_report", True)),
                name=raw.get("name"),
            )
        )
    ids = [u.chat_id for u in users]
    if len(ids) != len(set(ids)):
        raise ValueError(f"{source_name}: each {id_key} may appear only once")
    return users


def split_message(text: str, limit: int) -> list[str]:
    """Split on line breaks so each chunk fits in one chat message."""
    chunks, current = [], ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        if len(current) + len(line) > limit:
            chunks.append(current)
            current = ""
        current += line
    if current or not chunks:
        chunks.append(current)
    return [c.rstrip("\n") or " " for c in chunks]


def chat_label(chat_id: int | str) -> str:
    """A short, stable pseudonym for logs."""
    return hashlib.sha256(str(chat_id).encode()).hexdigest()[:12]


AssistantFactory = Callable[[PilotUser], Any]
Send = Callable[[Any, str], Awaitable[None]]


def default_assistant(user: PilotUser) -> Any:
    from openclock.assistant import Assistant

    return Assistant(user.data_dir, user.timezone)


@dataclass(slots=True)
class Conversation:
    messages: list[dict[str, Any]] = field(default_factory=list)
    turns: int = 0


class ChatCore:
    """Handles text from pilot users. Subclasses provide ``send`` (and optionally ``typing``)."""

    #: Prefix shown before command names in help text ("/" on Telegram, "" on WhatsApp).
    command_prefix = "/"
    #: Accept a single word such as "semana" as a command, not only "/semana".
    bare_commands = False
    #: Errors raised by the transport; they propagate instead of becoming an apology.
    transport_errors: tuple[type[BaseException], ...] = ()

    def __init__(
        self,
        users: Iterable[PilotUser],
        assistant_factory: AssistantFactory = default_assistant,
        usage_log: str | Path | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        max_turns: int = MAX_TURNS,
    ) -> None:
        self.users = {u.chat_id: u for u in users}
        self.assistant_factory = assistant_factory
        self.usage_log = Path(usage_log) if usage_log else None
        self.now = now
        self.max_turns = max_turns
        self._assistants: dict[Any, Any] = {}
        self._libraries: dict[Any, Library] = {}
        self._conversations: dict[Any, Conversation] = {}

    # transport hooks --------------------------------------------------------------------------

    async def send(self, chat_id: Any, text: str) -> None:  # pragma: no cover - abstract
        raise NotImplementedError

    async def typing(self, chat_id: Any) -> None:
        """Show a 'typing…' indicator where the channel supports it."""

    # reports ----------------------------------------------------------------------------------

    def _library(self, user: PilotUser) -> Library:
        if user.chat_id not in self._libraries:
            self._libraries[user.chat_id] = Library(user.data_dir)
        return self._libraries[user.chat_id]

    def report_data(self, user: PilotUser, previous_week: bool = False) -> dict[str, Any]:
        """Summary, comparison and goals for the user's current (or previous) week."""
        library = self._library(user)
        local_now = self.now().astimezone(resolve_timezone(user.timezone))
        day = local_now.date() - timedelta(days=7 if previous_week else 0)
        common = {"timezone": user.timezone, "reference_date": day.isoformat()}
        return {
            "summary": service.summarize_period(library, **common),
            "comparison": service.compare_periods(library, **common),
            "goals": service.goal_progress(
                library, as_of=local_now.isoformat(timespec="minutes"), history=0, **common
            ),
        }

    def report(self, user: PilotUser, kind: str = "week", previous_week: bool = False) -> str:
        """The text for the week / compare / goals commands (or the weekly push)."""
        data = self.report_data(user, previous_week)
        if kind == "compare":
            return week_report(user.language, data["summary"], data["comparison"])
        if kind == "goals":
            return week_report(user.language, data["summary"], None, data["goals"])
        return week_report(user.language, data["summary"], data["comparison"], data["goals"])

    # messages ---------------------------------------------------------------------------------

    def command_for(self, text: str) -> str | None:
        words = text.split()
        if not words:
            return None
        if text.startswith("/"):
            return COMMANDS.get(words[0][1:].split("@")[0].lower(), "unknown")
        if self.bare_commands and len(words) == 1:
            return COMMANDS.get(words[0].lower().strip("!?.,"))
        return None

    @staticmethod
    def goal_command(text: str) -> tuple[str, str, bool] | None:
        """``("add" | "delete", arguments, explicit)`` for "meta …" / "apagar meta 2".

        ``explicit`` is true when the user typed a slash, so a sentence that merely starts
        with "meta" can still go to the assistant when it isn't a goal.
        """
        explicit = text.startswith("/")
        words = text.lstrip("/").split()
        if not words:
            return None
        first = words[0].split("@")[0].lower()
        if first in GOAL_WORDS and len(words) > 1:
            return "add", " ".join(words[1:]), explicit
        if first in DELETE_WORDS:
            rest = [w for w in words[1:] if w.lower() not in GOAL_WORDS | {"metas", "goals"}]
            return "delete", " ".join(rest), explicit
        return None

    async def handle_text(self, user: PilotUser, text: str) -> None:
        lang = user.language
        goal_command = self.goal_command(text)
        if goal_command is not None:
            action, arguments, explicit = goal_command
            handled = await (
                self._add_goal(user, arguments, explicit)
                if action == "add"
                else self._delete_goal(user, arguments, explicit)
            )
            if handled:
                return
        command = self.command_for(text)
        if command is None:
            await self._answer(user, text)
        elif command == "privacy":
            await self.send(user.chat_id, t(lang, "privacy"))
        elif command == "new":
            self._conversations.pop(user.chat_id, None)
            await self.send(user.chat_id, t(lang, "new_conversation"))
        elif command == "goal_help":
            await self.send(user.chat_id, t(lang, "goal_help", p=self.command_prefix))
        elif command in ("week", "compare", "goals"):
            try:
                reply = self.report(user, command)
                if command == "goals":
                    reply += "\n\n" + t(lang, "goal_hint", p=self.command_prefix)
            except (ValueError, FileNotFoundError) as exc:
                log.error("report for %s failed: %s", chat_label(user.chat_id), exc)
                reply = t(lang, "error")
            await self.send(user.chat_id, reply)
        else:  # help, or an unknown /command
            await self.send(user.chat_id, t(lang, "help", p=self.command_prefix))

    # goals set from the chat ------------------------------------------------------------------

    def goals_path(self, user: PilotUser) -> Path:
        return service.goals_path(self._library(user))

    def user_goals(self, user: PilotUser) -> list[Goal]:
        path = self.goals_path(user)
        return load_goals_file(path) if path.is_file() else []

    def _goal_list(self, user: PilotUser, goals: list[Goal]) -> str:
        if not goals:
            return t(user.language, "no_goals")
        return "\n".join(
            f"{i}. {g.description or describe_goal(g, user.language)}"
            for i, g in enumerate(goals, start=1)
        )

    async def _add_goal(self, user: PilotUser, text: str, explicit: bool) -> bool:
        lang, p = user.language, self.command_prefix
        data = parse_goal_text(text)
        if data is None:
            if explicit:
                await self.send(user.chat_id, t(lang, "goal_help", p=p))
            return explicit
        try:
            goal = parse_goal(data)
            goals = self.user_goals(user)
        except ValueError as exc:
            await self.send(user.chat_id, t(lang, "goal_invalid", reason=str(exc), p=p))
            return True
        goal = Goal(
            goal.id,
            goal.metric,
            goal.target,
            goal.per,
            goal.sport,
            goal.source,
            describe_goal(goal, lang),
        )
        replaced = any(g.id == goal.id for g in goals)
        if not replaced and len(goals) >= MAX_GOALS:
            await self.send(user.chat_id, t(lang, "too_many_goals", n=MAX_GOALS, p=p))
            return True
        goals = [goal if g.id == goal.id else g for g in goals] if replaced else goals + [goal]
        save_goals_file(self.goals_path(user), goals)
        key = "goal_replaced" if replaced else "goal_saved"
        await self.send(
            user.chat_id,
            t(lang, key, goal=goal.description)
            + "\n\n"
            + t(lang, "your_goals")
            + "\n"
            + self._goal_list(user, goals)
            + "\n\n"
            + t(lang, "goal_progress_hint", p=p),
        )
        return True

    async def _delete_goal(self, user: PilotUser, arguments: str, explicit: bool) -> bool:
        lang, p = user.language, self.command_prefix
        argument = arguments.strip().lower()
        if not argument.isdigit() and argument not in ALL_WORDS:
            if explicit or not argument:
                await self.send(user.chat_id, t(lang, "goal_help", p=p))
                return True
            return False
        try:
            goals = self.user_goals(user)
        except ValueError as exc:
            await self.send(user.chat_id, t(lang, "goal_invalid", reason=str(exc), p=p))
            return True
        if argument in ALL_WORDS:
            save_goals_file(self.goals_path(user), [])
            await self.send(user.chat_id, t(lang, "goals_cleared"))
            return True
        index = int(argument)
        if not 1 <= index <= len(goals):
            await self.send(user.chat_id, t(lang, "goal_not_found", n=index, p=p))
            return True
        removed = goals.pop(index - 1)
        save_goals_file(self.goals_path(user), goals)
        await self.send(
            user.chat_id,
            t(lang, "goal_deleted", goal=removed.description or describe_goal(removed, lang))
            + "\n\n"
            + t(lang, "your_goals")
            + "\n"
            + self._goal_list(user, goals),
        )
        return True

    async def _answer(self, user: PilotUser, text: str) -> None:
        conversation = self._conversations.setdefault(user.chat_id, Conversation())
        prefix = ""
        if conversation.turns >= self.max_turns:
            conversation = self._conversations[user.chat_id] = Conversation()
            prefix = t(user.language, "conversation_reset") + "\n"
        if user.chat_id not in self._assistants:
            self._assistants[user.chat_id] = self.assistant_factory(user)
        try:
            await self.typing(user.chat_id)
            reply = await self._assistants[user.chat_id].ask(text, conversation.messages)
        except self.transport_errors:
            raise
        except Exception as exc:  # the AI call or a tool failed; never leave the user hanging
            log.error("assistant failed for %s: %s", chat_label(user.chat_id), type(exc).__name__)
            await self.send(user.chat_id, t(user.language, "error"))
            return
        conversation.messages = reply.messages
        conversation.turns += 1
        self._log_usage(user, reply)
        await self.send(user.chat_id, prefix + reply.text)

    def _log_usage(self, user: PilotUser, reply: Any) -> None:
        """Append token counts (never message text) for cost tracking."""
        if self.usage_log is None:
            return
        usage = reply.usage
        entry = {
            "ts": self.now().astimezone(UTC).isoformat(timespec="seconds"),
            "chat": chat_label(user.chat_id),
            "model": getattr(self._assistants.get(user.chat_id), "model", None),
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "cache_read_input_tokens": usage.cache_read_input_tokens,
            "cache_creation_input_tokens": usage.cache_creation_input_tokens,
            "model_calls": usage.model_calls,
            "tools": reply.tools_used,
            "stop_reason": reply.stop_reason,
        }
        self.usage_log.parent.mkdir(parents=True, exist_ok=True)
        with self.usage_log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")


def add_usage_arguments(parser: argparse.ArgumentParser) -> None:
    """The `usage` subcommand's options, shared by the Telegram and WhatsApp CLIs."""
    parser.add_argument("--usage-log", default="openclock-usage.jsonl")
    parser.add_argument("--price-input", type=float, help="USD per million input tokens")
    parser.add_argument("--price-output", type=float, help="USD per million output tokens")
    parser.add_argument(
        "--price-cache-read",
        type=float,
        help="USD per million cache-read tokens (default: 0.1x the input price)",
    )
    parser.add_argument(
        "--price-cache-write",
        type=float,
        help="USD per million cache-write tokens (default: 1.25x the input price)",
    )


def summarize_usage_from_args(args: argparse.Namespace) -> dict[str, Any]:
    return summarize_usage(
        args.usage_log,
        args.price_input,
        args.price_output,
        price_cache_read=args.price_cache_read,
        price_cache_write=args.price_cache_write,
    )


def summarize_usage(
    path: str | Path,
    price_input: float | None = None,
    price_output: float | None = None,
    *,
    price_cache_read: float | None = None,
    price_cache_write: float | None = None,
) -> dict[str, Any]:
    """Totals from a usage log. Prices are USD per million tokens, given by the operator
    (check the current price list). Cache reads and writes default to 0.1x / 1.25x the
    input price; pass their own prices when the model's price list differs."""
    totals = {
        "replies": 0,
        "model_calls": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
    }
    chats: set[str] = set()
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        entry = json.loads(line)
        totals["replies"] += 1
        chats.add(entry["chat"])
        for key in totals:
            if key != "replies":
                totals[key] += entry.get(key, 0)
    result: dict[str, Any] = {**totals, "chats": len(chats)}
    if price_input is not None and price_output is not None:
        prices = {
            "input": price_input,
            "output": price_output,
            "cache_read": price_input * 0.1 if price_cache_read is None else price_cache_read,
            "cache_write": price_input * 1.25 if price_cache_write is None else price_cache_write,
        }
        cost = (
            totals["input_tokens"] * prices["input"]
            + totals["cache_read_input_tokens"] * prices["cache_read"]
            + totals["cache_creation_input_tokens"] * prices["cache_write"]
            + totals["output_tokens"] * prices["output"]
        ) / 1_000_000
        result["prices_usd_per_million_tokens"] = {k: round(v, 6) for k, v in prices.items()}
        result["estimated_cost_usd"] = round(cost, 4)
        result["estimated_cost_per_reply_usd"] = (
            round(cost / totals["replies"], 5) if totals["replies"] else None
        )
    return result
