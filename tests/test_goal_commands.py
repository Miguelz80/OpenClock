"""Goals set from the chat: parsing, saving, and the commands in Telegram and WhatsApp."""

import asyncio
import shutil
from pathlib import Path

import pytest
from test_telegram import CHAT, FakeTelegram, make_bot, update

from openclock.channels.core import MAX_GOALS, PilotUser
from openclock.channels.goal_commands import describe_goal, parse_goal_text
from openclock.goals import load_goals_file, parse_goal, save_goals_file

SAMPLES = Path(__file__).parent.parent / "samples"


@pytest.mark.parametrize(
    ("text", "metric", "target", "per", "sport"),
    [
        ("15 km por semana", "distance_km", 15.0, "week", "running"),
        ("40 km por mês", "distance_km", 40.0, "month", "running"),
        ("12,5 km por semana", "distance_km", 12.5, "week", "running"),
        ("3 corridas por semana", "workout_count", 3, "week", "running"),
        ("3x por semana", "workout_count", 3, "week", "running"),
        ("3 horas por semana", "duration_min", 180.0, "week", "running"),
        ("90 min por semana", "duration_min", 90.0, "week", "running"),
        ("ritmo 7:30", "avg_pace", "7:30", "week", "running"),
        ("longão de 10 km por mês", "longest_km", 10.0, "month", "running"),
        ("2 caminhadas por semana", "workout_count", 2, "week", "walking"),
        ("30 km de bike por semana", "distance_km", 30.0, "week", "cycling"),
        ("20 km per week", "distance_km", 20.0, "week", "running"),
        ("3 runs per week", "workout_count", 3, "week", "running"),
        ("pace 6:45 per month", "avg_pace", "6:45", "month", "running"),
        ("long run 21 km per month", "longest_km", 21.0, "month", "running"),
    ],
)
def test_parse_goal_text(text, metric, target, per, sport):
    data = parse_goal_text(text)
    assert (data["metric"], data["target"], data["per"], data["sport"]) == (
        metric,
        target,
        per,
        sport,
    )
    parse_goal(data)  # every parsed goal is valid


@pytest.mark.parametrize("text", ["quero emagrecer", "correr mais", ""])
def test_unparseable_goal_text(text):
    assert parse_goal_text(text) is None


def test_describe_goal():
    assert describe_goal(parse_goal(parse_goal_text("12,5 km por semana")), "pt") == (
        "12,5 km por semana"
    )
    assert describe_goal(parse_goal(parse_goal_text("ritmo 7:30")), "pt") == (
        "ritmo de 7:30/km ou melhor por semana"
    )
    assert describe_goal(parse_goal(parse_goal_text("2 walks per week")), "en") == (
        "2 workout(s) per week (walking)"
    )


def test_save_and_load_round_trip(tmp_path):
    goals = [
        parse_goal(parse_goal_text("15 km por semana") | {"description": 'meu "alvo"'}),
        parse_goal(parse_goal_text("ritmo 7:30")),
        parse_goal(parse_goal_text("2 caminhadas por semana")),
    ]
    path = tmp_path / "goals.toml"
    save_goals_file(path, goals)
    assert load_goals_file(path) == goals
    save_goals_file(path, [])
    assert load_goals_file(path) == []


# --- chat commands ---------------------------------------------------------------------------


@pytest.fixture
def data_dir(tmp_path):
    for name in ("garmin_run_2026-11-17.fit", "garmin_run_2026-11-10.fit"):
        shutil.copy(SAMPLES / name, tmp_path / name)
    shutil.copy(SAMPLES / "apple_health_export_sample.xml", tmp_path)
    return tmp_path


def telegram(data_dir, language="pt"):
    fake = FakeTelegram()
    bot = make_bot(fake, users=[PilotUser(CHAT, data_dir, "America/Sao_Paulo", language)])
    return fake, bot


def send(bot, *texts):
    for i, text in enumerate(texts):
        asyncio.run(bot.handle_update(update(text, update_id=i)))


def test_set_goal_saves_it_in_the_users_folder(data_dir):
    fake, bot = telegram(data_dir)
    send(bot, "/meta 15 km por semana")
    (reply,) = fake.sent()
    assert reply.startswith("Meta salva: 15 km por semana.")
    assert "1. 15 km por semana" in reply
    (goal,) = load_goals_file(data_dir / "goals.toml")
    assert (goal.metric.value, goal.target, goal.per) == ("distance_km", 15.0, "week")


def test_goals_command_shows_numbered_progress(data_dir):
    fake, bot = telegram(data_dir)
    send(bot, "/meta 15 km por semana", "/meta 3 treinos por semana", "/metas")
    progress = fake.sent()[-1]
    assert "1. 15 km por semana: NO RITMO (13,44 km / 15,00 km)" in progress
    assert "2. 3 treino(s) por semana: NO RITMO (2 / 3)" in progress
    assert "/meta 15 km por semana" in progress  # hint for changing goals


def test_same_kind_of_goal_is_replaced(data_dir):
    fake, bot = telegram(data_dir)
    send(bot, "/meta 15 km por semana", "/meta 20 km por semana")
    assert fake.sent()[-1].startswith("Meta atualizada: 20 km por semana.")
    (goal,) = load_goals_file(data_dir / "goals.toml")
    assert goal.target == 20.0


def test_delete_goal_by_number_and_all(data_dir):
    fake, bot = telegram(data_dir)
    send(bot, "/meta 15 km por semana", "/meta ritmo 7:30", "/apagar meta 1")
    assert fake.sent()[-1].startswith("Meta apagada: 15 km por semana.")
    assert [g.metric.value for g in load_goals_file(data_dir / "goals.toml")] == ["avg_pace"]
    send(bot, "/apagar meta 5")
    assert "Não encontrei a meta 5" in fake.sent()[-1]
    send(bot, "/apagar metas todas")
    assert fake.sent()[-1] == "Todas as suas metas foram apagadas."
    assert load_goals_file(data_dir / "goals.toml") == []


def test_goal_help_when_the_goal_is_not_understood(data_dir):
    fake, bot = telegram(data_dir)
    send(bot, "/meta", "/meta ficar mais forte")
    assert all(r.startswith("Para criar uma meta") for r in fake.sent())
    assert not (data_dir / "goals.toml").exists()


def test_sentence_starting_with_meta_goes_to_the_assistant(data_dir):
    fake, bot = telegram(data_dir)
    send(bot, "meta boa é aquela que eu cumpro?")
    assert fake.sent() == ["answer to: meta boa é aquela que eu cumpro?"]


def test_goal_limit(data_dir):
    fake, bot = telegram(data_dir)
    goals = [
        parse_goal(parse_goal_text(f"{n} km por semana") | {"id": f"g{n}"})
        for n in range(1, MAX_GOALS + 1)
    ]
    save_goals_file(data_dir / "goals.toml", goals)
    send(bot, "/meta 3 treinos por semana")
    assert "o máximo" in fake.sent()[-1]


def test_broken_goals_file_is_reported(data_dir):
    (data_dir / "goals.toml").write_text("[[goal]\n")
    fake, bot = telegram(data_dir)
    send(bot, "/meta 15 km por semana")
    assert fake.sent()[-1].startswith("Não consegui salvar a meta")


def test_english_goal_commands(data_dir):
    fake, bot = telegram(data_dir, "en")
    send(bot, "/goal 3 runs per week", "/delete goal 1")
    saved, deleted = fake.sent()
    assert saved.startswith("Goal saved: 3 workout(s) per week.")
    assert deleted.startswith("Goal deleted: 3 workout(s) per week.")


def test_whatsapp_plain_words(data_dir):
    from test_whatsapp import FakeGraph, payload, text
    from test_whatsapp import make_bot as make_whatsapp_bot

    graph = FakeGraph()
    bot = make_whatsapp_bot(
        graph, users=[PilotUser("5511900000001", data_dir, "America/Sao_Paulo")]
    )
    asyncio.run(bot.handle_webhook(payload(text("meta 15 km por semana", message_id="a"))))
    asyncio.run(bot.handle_webhook(payload(text("metas", message_id="b"))))
    saved, progress = graph.texts()
    assert saved.startswith("Meta salva: 15 km por semana.")
    assert "Envie metas para ver o progresso." in saved  # no slash on WhatsApp
    assert "1. 15 km por semana: NO RITMO" in progress
