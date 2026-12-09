"""
Тяжёлые тесты.

Здесь проходит граница между сервисом, который «работает», и сервисом,
который выдерживает конкуренцию и чужие сбои. Эти шесть тестов невозможно
пройти случайно: каждый требует конкретного инженерного решения.

Если тесты из этого файла красные, а остальные зелёные — сервис не готов.
"""

from __future__ import annotations

import asyncio
import time
from uuid import uuid4

import pytest

from .conftest import assert_error_shape, idem, slot

pytestmark = pytest.mark.asyncio


# --------------------------------------------------------------------------
# 1. Конкуренция
# --------------------------------------------------------------------------


async def test_concurrent_identical_bookings_only_one_wins(alice, booking_payload):
    """
    Пять одновременных запросов на один и тот же слот.

    Проверка «занято ли время» в коде сервиса этот тест не проходит: между
    SELECT и INSERT успевает вклиниться конкурент. Ровно один 201 получится
    только если непересечение гарантировано ограничением уровня базы данных.
    """
    responses = await asyncio.gather(
        *[
            alice.post("/bookings", json=booking_payload, headers=idem())
            for _ in range(5)
        ]
    )
    codes = [r.status_code for r in responses]

    assert codes.count(201) == 1, (
        f"Ожидался ровно один успех, получено {codes.count(201)}. Коды: {codes}. "
        "Проверка пересечения только в коде сервиса не защищает от гонки — "
        "нужно ограничение в схеме БД."
    )
    assert codes.count(409) == 4, f"Остальные четыре должны быть 409. Коды: {codes}"

    for response in responses:
        if response.status_code == 409:
            assert_error_shape(response.json(), "SLOT_TAKEN")


async def test_cancelled_booking_frees_the_slot(alice, booking_payload):
    """
    Отменённая бронь перестаёт занимать время.

    Тест ловит ограничение, наложенное на все брони без учёта статуса:
    такое ограничение корректно блокирует гонку, но навсегда блокирует и слот.
    """
    first = await alice.post("/bookings", json=booking_payload, headers=idem())
    assert first.status_code == 201
    booking_id = first.json()["id"]

    cancelled = await alice.post(f"/bookings/{booking_id}/cancel")
    assert cancelled.status_code == 200

    second = await alice.post("/bookings", json=booking_payload, headers=idem())
    assert second.status_code == 201, (
        "После отмены слот должен освободиться. Ограничение в БД обязано "
        "учитывать статус брони, а не только интервал и переговорку."
    )


# --------------------------------------------------------------------------
# 2. Идемпотентность
# --------------------------------------------------------------------------


async def test_repeat_with_same_key_returns_original_result(alice, booking_payload):
    """
    Клиент отправил запрос, ответ потерялся в сети, клиент повторил.

    Второй вызов обязан вернуть тот же результат, а не создать вторую бронь
    и не сообщить о конфликте с самим собой.
    """
    key = {"Idempotency-Key": str(uuid4())}

    first = await alice.post("/bookings", json=booking_payload, headers=key)
    assert first.status_code == 201, first.text

    second = await alice.post("/bookings", json=booking_payload, headers=key)

    assert second.status_code == first.status_code, (
        f"Повтор вернул {second.status_code} вместо {first.status_code}"
    )
    assert second.json()["id"] == first.json()["id"], (
        "Повтор с тем же ключом должен вернуть ту же бронь, а не создать новую"
    )

    listing = await alice.get(
        "/bookings", params={"resource_id": booking_payload["resource_id"]}
    )
    assert listing.json()["pagination"]["total"] == 1, (
        "После повтора в системе должна быть одна бронь"
    )


async def test_same_key_different_body_is_conflict(alice, resource):
    """
    Тот же ключ, другое тело — клиент противоречит собственной предыдущей
    операции. Проходит только если вместе с ключом сохранён отпечаток тела.
    """
    key = {"Idempotency-Key": str(uuid4())}

    first = await alice.post("/bookings", json=slot(resource["id"], hour=10), headers=key)
    assert first.status_code == 201

    second = await alice.post("/bookings", json=slot(resource["id"], hour=15), headers=key)

    assert second.status_code == 409, (
        f"Ожидался 409, получен {second.status_code}. Хранить один только ключ "
        "недостаточно: рядом с ним нужен хэш тела запроса."
    )
    assert_error_shape(second.json(), "IDEMPOTENCY_MISMATCH")


# --------------------------------------------------------------------------
# 3. Деградация внешнего сервиса
# --------------------------------------------------------------------------


async def test_service_survives_calendar_outage(alice, fresh_calendar_payload, calendar):
    """
    Производственный календарь недоступен.

    Сервис обязан продолжить работу: чужой сбой не превращается в наш 500.
    Признак приблизительных данных передаётся клиенту честно.
    """
    await calendar("fail")

    response = await alice.post("/bookings", json=fresh_calendar_payload, headers=idem())

    assert response.status_code == 201, (
        f"Календарь лёг, сервис ответил {response.status_code}. Недоступность "
        "внешнего API не должна ронять наш сервис — нужен запасной вариант."
    )
    assert response.json()["calendar_data_stale"] is True, (
        "Если день определялся без календаря, клиент должен об этом узнать: "
        "calendar_data_stale = true"
    )


async def test_slow_calendar_does_not_hang_the_request(alice, fresh_calendar_payload, calendar):
    """
    Календарь отвечает через 30 секунд.

    Запрос обязан завершиться за разумное время: таймаут — это решение
    клиента, а не свойство чужого сервера.
    """
    await calendar("slow")

    started = time.monotonic()
    response = await alice.post("/bookings", json=fresh_calendar_payload, headers=idem())
    elapsed = time.monotonic() - started

    assert elapsed < 15, (
        f"Запрос выполнялся {elapsed:.1f} с. Похоже, у вызова календаря нет "
        "таймаута: один зависший внешний вызов держит запрос пользователя."
    )
    assert response.status_code == 201, (
        f"После таймаута календаря ожидался 201 с запасным вариантом, "
        f"получен {response.status_code}"
    )
    assert response.json()["calendar_data_stale"] is True
