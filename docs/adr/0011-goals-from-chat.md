# 0011. Goals set from the chat, stored per user

- **Status:** Accepted (extends 0008)
- **Date:** 2026-12-02

## Context

ADR 0008 made goals read-only: the operator edited `goals.toml`, and the assistant used goals stated in a conversation without saving them. In the pilot, the people testing OpenClock are not the operator. Asking the operator for every goal change doesn't scale, and a goal stated in conversation disappears when the conversation restarts.

## Decision

- Pilot users manage their own goals with commands that **need no AI**:
  - `meta <goal>` / `goal <goal>` saves a goal, e.g. `meta 15 km por semana`, `meta 3 treinos por semana`, `meta 3 horas por semana`, `meta ritmo 7:30`, `meta longão 10 km por mês`, `meta 2 caminhadas por semana`.
  - `apagar meta N` / `delete goal N` deletes a goal; `apagar metas todas` deletes all.
  
  On Telegram the commands also work with a slash; on WhatsApp they are plain words.
- A small rule-based parser (`channels/goal_commands.py`) recognizes the five supported metrics, week or month, and the sport. Anything it doesn't understand gets examples back. A sentence that merely starts with "meta", without a slash, goes to the assistant instead.
- Goals are saved in `goals.toml` in **that user's data folder**, written atomically, so `/metas`, the weekly report, the MCP tools and the assistant all see the same goals. A new goal of the same kind (metric, period, sport) replaces the old one. A user can have at most 10 goals.
- `/metas` numbers the goals, and `apagar meta N` uses those numbers.
- The assistant, when a user states a goal, uses it and tells them how to save it.

## Consequences

- Each person controls their own goals without the operator and without AI cost.
- Saving from the chat rewrites `goals.toml`, so comments added by hand are lost (documented).
- Goals with a target date ("10 km in March"), heart-rate and elevation goals are still not supported.
