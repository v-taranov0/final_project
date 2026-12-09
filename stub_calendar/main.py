"""
Заглушка производственного календаря.

Повторяет контракт isdayoff.ru: GET /{YYYYMMDD} возвращает "0" (рабочий день),
"1" (выходной) или "100" (некорректная дата). Рабочими считаются понедельник —
пятница, так что поведение предсказуемо и тесты не зависят от календаря на год.

Дополнительно у заглушки есть управляющий эндпоинт, которым приёмочные тесты
переключают её в режим отказа и медленного ответа. Ваш сервис про этот
эндпоинт знать не должен: для него заглушка — обычный внешний API.

Запуск:
    uvicorn stub_calendar.main:app --port 9000
"""

from __future__ import annotations

import asyncio
from datetime import datetime

from fastapi import FastAPI, Response
from pydantic import BaseModel, Field

app = FastAPI(title="Stub Production Calendar")

SLOW_DELAY_SECONDS = 30.0

state = {"mode": "ok"}


class ModeRequest(BaseModel):
    mode: str = Field(pattern="^(ok|fail|slow)$")


@app.post("/control/mode")
async def set_mode(request: ModeRequest) -> dict[str, str]:
    """Управление поведением заглушки. Используется только тестами."""
    state["mode"] = request.mode
    return {"mode": state["mode"]}


@app.get("/control/mode")
async def get_mode() -> dict[str, str]:
    return {"mode": state["mode"]}


@app.get("/{day:path}")
async def is_day_off(day: str) -> Response:
    if state["mode"] == "fail":
        return Response(content="upstream is down", status_code=500)

    if state["mode"] == "slow":
        await asyncio.sleep(SLOW_DELAY_SECONDS)

    try:
        parsed = datetime.strptime(day, "%Y%m%d").date()
    except ValueError:
        return Response(content="100", media_type="text/plain")

    is_weekend = parsed.weekday() >= 5
    return Response(content="1" if is_weekend else "0", media_type="text/plain")
