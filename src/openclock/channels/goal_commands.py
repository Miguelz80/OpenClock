"""Goals set from the chat, without AI: "meta 15 km por semana", "goal 3 runs per week".

Each pilot user's goals are saved in ``goals.toml`` inside their own data folder, so they
survive restarts and are used by /metas, the weekly report and the assistant alike.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

from openclock.goals import Goal, GoalMetric

_NUMBER = r"(\d+(?:[.,]\d+)?)"
_SPORTS = [  # word stems, so plurals ("caminhadas", "rides") match too
    (r"\b(caminhad|caminhar|walk)", "walking"),
    (r"\b(bike|pedal|ciclismo|cycling|bicicleta|ride)", "cycling"),
    (r"\b(natac|nadar|nado|swim)", "swimming"),
]
_MONTH = r"\b(por mes|ao mes|no mes|mensal|per month|a month|monthly|/mes|/month)\b"


def _plain(text: str) -> str:
    """Lower-case without accents: "Longão por mês" -> "longao por mes"."""
    decomposed = unicodedata.normalize("NFKD", text.lower())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def _number(text: str) -> float:
    return float(text.replace(",", "."))


def parse_goal_text(text: str) -> dict[str, Any] | None:
    """Turn the words after "meta"/"goal" into a goal mapping for ``goals.parse_goal``.

    Returns ``None`` when the text does not describe a supported goal.
    """
    s = _plain(text)
    per = "month" if re.search(_MONTH, s) else "week"
    sport = next((name for pattern, name in _SPORTS if re.search(pattern, s)), "running")

    if m := re.search(r"\b(ritmo|pace)\D*?(\d{1,2}:[0-5]\d)", s):
        metric, target = "avg_pace", m.group(2)
    elif m := re.search(
        r"\b(longao|longa|long run|longest|corrida longa)\D*?" + _NUMBER + r"\s*km", s
    ):
        metric, target = "longest_km", _number(m.group(2))
    elif m := re.search(_NUMBER + r"\s*km\b", s):
        metric, target = "distance_km", _number(m.group(1))
    elif m := re.search(_NUMBER + r"\s*(h|hr|hrs|hora|horas|hour|hours)\b", s):
        metric, target = "duration_min", round(_number(m.group(1)) * 60, 1)
    elif m := re.search(_NUMBER + r"\s*(min|mins|minuto|minutos|minute|minutes)\b", s):
        metric, target = "duration_min", _number(m.group(1))
    elif m := re.search(
        r"(\d+)\s*(x\b|vez|vezes|corridas?|treinos?|caminhadas?|pedais|pedaladas?|"
        r"runs?|workouts?|times?|rides?|walks?|swims?)",
        s,
    ):
        metric, target = "workout_count", int(m.group(1))
    else:
        return None
    goal_id = f"{metric}-{per}" + ("" if sport == "running" else f"-{sport}")
    return {"id": goal_id, "metric": metric, "target": target, "per": per, "sport": sport}


_SPORT_NAMES = {
    "pt": {"walking": "caminhada", "cycling": "ciclismo", "swimming": "natação", "other": "outros"},
    "en": {"walking": "walking", "cycling": "cycling", "swimming": "swimming", "other": "other"},
}


def describe_goal(goal: Goal, lang: str) -> str:
    """A short label in the user's language, e.g. "15 km por semana"."""
    pt = lang == "pt"
    per = ("por semana" if goal.per == "week" else "por mês") if pt else f"per {goal.per}"

    def num(value: float) -> str:
        text = f"{value:g}"
        return text.replace(".", ",") if pt else text

    match goal.metric:
        case GoalMetric.DISTANCE_KM:
            label = f"{num(goal.target)} km {per}"
        case GoalMetric.DURATION_MIN:
            label = f"{num(goal.target)} min {per}"
        case GoalMetric.WORKOUT_COUNT:
            unit = "treino(s)" if pt else "workout(s)"
            label = f"{num(goal.target)} {unit} {per}"
        case GoalMetric.AVG_PACE:
            minutes, seconds = divmod(round(goal.target), 60)
            pace = f"{minutes}:{seconds:02d}/km"
            label = f"ritmo de {pace} ou melhor {per}" if pt else f"pace {pace} or faster {per}"
        case GoalMetric.LONGEST_KM:
            target = num(goal.target)
            label = f"uma corrida de {target} km {per}" if pt else f"one {target} km workout {per}"
    if goal.sport and goal.sport.value != "running":
        label += f" ({_SPORT_NAMES[lang].get(goal.sport.value, goal.sport.value)})"
    return label
