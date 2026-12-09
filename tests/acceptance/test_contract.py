"""
Контракт: коды ответов, форма тел, пагинация, фильтры, доступ.

Эти тесты не про бизнес-правила. Они проверяют, что сервис разговаривает
ровно так, как описано в openapi.yaml.
"""

from __future__ import annotations

import pytest

from .conftest import assert_error_shape, idem, slot

pytestmark = pytest.mark.asyncio


# --------------------------------------------------------------------------
# Служебное и доступ
# --------------------------------------------------------------------------


async def test_health_is_public(anon):
    response = await anon.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


async def test_bookings_require_auth(anon):
    response = await anon.get("/bookings")
    assert response.status_code == 401
    assert_error_shape(response.json())


async def test_invalid_token_rejected(anon):
    response = await anon.get(
        "/bookings", headers={"Authorization": "Bearer definitely-not-a-token"}
    )
    assert response.status_code == 401


async def test_only_admin_creates_resources(alice):
    response = await alice.post("/resources", json={"name": "Nope", "capacity": 4})
    assert response.status_code == 403
    assert_error_shape(response.json(), "FORBIDDEN")


# --------------------------------------------------------------------------
# Создание
# --------------------------------------------------------------------------


async def test_create_booking_returns_201_and_location(alice, booking_payload):
    response = await alice.post("/bookings", json=booking_payload, headers=idem())

    assert response.status_code == 201, response.text
    assert "Location" in response.headers, "На создание нужен заголовок Location"

    body = response.json()
    assert body["status"] == "pending", "Новая бронь создаётся в статусе pending"
    assert body["resource_id"] == booking_payload["resource_id"]
    assert str(body["id"]) in response.headers["Location"]


async def test_create_booking_requires_idempotency_key(alice, booking_payload):
    response = await alice.post("/bookings", json=booking_payload)
    assert response.status_code in (400, 422), (
        "Idempotency-Key объявлен обязательным в контракте — "
        f"запрос без него не может завершиться кодом {response.status_code}"
    )


async def test_client_supplied_id_is_ignored(alice, booking_payload):
    payload = {**booking_payload, "id": 999999, "user_id": 999999, "status": "confirmed"}
    response = await alice.post("/bookings", json=payload, headers=idem())

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["id"] != 999999, "Идентификатор назначает сервер, не клиент"
    assert body["status"] == "pending", "Статус назначает сервер, не клиент"


async def test_booking_response_has_no_extra_fields(alice, booking_payload):
    response = await alice.post("/bookings", json=booking_payload, headers=idem())
    assert response.status_code == 201

    allowed = {
        "id", "resource_id", "user_id", "starts_at", "ends_at",
        "status", "comment", "created_at", "calendar_data_stale",
    }
    extra = set(response.json()) - allowed
    assert not extra, (
        f"В ответе поля, которых нет в схеме Booking: {extra}. "
        "Вероятно, ORM-объект отдаётся напрямую без response_model."
    )


# --------------------------------------------------------------------------
# Чтение
# --------------------------------------------------------------------------


async def test_get_missing_booking_returns_404(alice):
    response = await alice.get("/bookings/99999999")
    assert response.status_code == 404
    assert_error_shape(response.json(), "NOT_FOUND")


async def test_empty_selection_returns_200_with_empty_data(alice, resource):
    response = await alice.get("/bookings", params={"resource_id": resource["id"]})

    assert response.status_code == 200, "Пустая выборка — это 200, а не 404"
    body = response.json()
    assert body["data"] == []
    assert body["pagination"]["total"] == 0
    assert body["pagination"]["has_more"] is False


async def test_pagination_shape_and_limit_cap(alice, resource):
    for hour in range(9, 14):
        response = await alice.post(
            "/bookings", json=slot(resource["id"], hour=hour), headers=idem()
        )
        assert response.status_code == 201, response.text

    page = await alice.get(
        "/bookings", params={"resource_id": resource["id"], "limit": 2, "offset": 0}
    )
    assert page.status_code == 200
    body = page.json()

    assert len(body["data"]) == 2
    assert body["pagination"]["total"] == 5
    assert body["pagination"]["limit"] == 2
    assert body["pagination"]["offset"] == 0
    assert body["pagination"]["has_more"] is True

    tail = await alice.get(
        "/bookings", params={"resource_id": resource["id"], "limit": 2, "offset": 4}
    )
    assert tail.json()["pagination"]["has_more"] is False


async def test_limit_above_maximum_is_capped_not_rejected(alice, resource):
    response = await alice.get(
        "/bookings", params={"resource_id": resource["id"], "limit": 99999}
    )
    assert response.status_code == 200, (
        "limit больше максимума приводится к максимуму, а не роняет запрос"
    )
    assert response.json()["pagination"]["limit"] <= 100


async def test_negative_offset_is_rejected(alice):
    response = await alice.get("/bookings", params={"offset": -1})
    assert response.status_code in (400, 422)
    assert_error_shape(response.json())


async def test_unknown_sort_field_is_client_error(alice):
    response = await alice.get("/bookings", params={"sort": "definitely_not_a_field"})
    assert response.status_code == 400, (
        "Неизвестное поле сортировки — ошибка запроса (400), не поломка сервера"
    )
    assert_error_shape(response.json())


async def test_status_filter_works(alice, booking_payload):
    created = await alice.post("/bookings", json=booking_payload, headers=idem())
    assert created.status_code == 201
    resource_id = booking_payload["resource_id"]

    pending = await alice.get(
        "/bookings", params={"resource_id": resource_id, "status": "pending"}
    )
    assert pending.json()["pagination"]["total"] == 1

    cancelled = await alice.get(
        "/bookings", params={"resource_id": resource_id, "status": "cancelled"}
    )
    assert cancelled.json()["pagination"]["total"] == 0


# --------------------------------------------------------------------------
# Валидация
# --------------------------------------------------------------------------


async def test_validation_error_has_details(alice, resource):
    payload = slot(resource["id"])
    payload["ends_at"] = payload["starts_at"]  # нулевая длительность

    response = await alice.post("/bookings", json=payload, headers=idem())

    assert response.status_code == 422
    body = response.json()
    assert_error_shape(body)
    assert body["error"]["details"], (
        "Для 422 массив details должен быть заполнен: клиент по нему "
        "подсвечивает конкретное поле формы"
    )
    for item in body["error"]["details"]:
        assert set(item) >= {"field", "issue", "message"}


async def test_missing_required_field_is_422(alice, resource):
    payload = slot(resource["id"])
    del payload["ends_at"]

    response = await alice.post("/bookings", json=payload, headers=idem())
    assert response.status_code == 422
    assert_error_shape(response.json())


async def test_booking_on_missing_resource_is_404(alice):
    response = await alice.post(
        "/bookings", json=slot(99999999), headers=idem()
    )
    assert response.status_code == 404
    assert_error_shape(response.json(), "NOT_FOUND")


async def test_error_body_leaks_nothing(alice):
    """В теле ошибки не должно быть внутренностей сервиса."""
    response = await alice.get("/bookings/99999999")
    text = response.text.lower()

    for leak in ("traceback", "sqlalchemy", "psycopg", "asyncpg", "select ", "file \""):
        assert leak not in text, (
            f"В теле ошибки утечка внутренностей: {leak!r}. "
            "Клиент не должен видеть stack trace, SQL и имена таблиц."
        )
