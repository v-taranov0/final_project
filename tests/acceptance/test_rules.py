"""
Бизнес-правила домена.

Каждый тест соответствует одному правилу из бизнес-требований. Коды ошибок
(`error.code`) зафиксированы контрактом и менять их нельзя.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

import pytest

from .conftest import MSK, assert_error_shape, idem, next_working_day, slot

pytestmark = pytest.mark.asyncio


# --------------------------------------------------------------------------
# Время и длительность
# --------------------------------------------------------------------------


async def test_booking_in_the_past_is_rejected(alice, resource):
    past = date.today() - timedelta(days=1)
    starts = datetime.combine(past, time(10, 0), tzinfo=MSK)
    payload = {
        "resource_id": resource["id"],
        "starts_at": starts.isoformat(),
        "ends_at": (starts + timedelta(hours=1)).isoformat(),
    }

    response = await alice.post("/bookings", json=payload, headers=idem())
    assert response.status_code == 422
    assert_error_shape(response.json())


async def test_booking_shorter_than_minimum_is_rejected(alice, resource):
    response = await alice.post(
        "/bookings", json=slot(resource["id"], minutes=10), headers=idem()
    )
    assert response.status_code == 422
    assert_error_shape(response.json())


async def test_booking_longer_than_maximum_is_rejected(alice, resource):
    response = await alice.post(
        "/bookings", json=slot(resource["id"], hour=9, minutes=9 * 60), headers=idem()
    )
    assert response.status_code == 422
    assert_error_shape(response.json())


async def test_start_not_aligned_to_quarter_hour_is_rejected(alice, resource):
    day = next_working_day()
    starts = datetime.combine(day, time(10, 7), tzinfo=MSK)
    payload = {
        "resource_id": resource["id"],
        "starts_at": starts.isoformat(),
        "ends_at": (starts + timedelta(hours=1)).isoformat(),
    }

    response = await alice.post("/bookings", json=payload, headers=idem())
    assert response.status_code == 422
    assert_error_shape(response.json())


async def test_end_before_start_is_rejected(alice, resource):
    payload = slot(resource["id"])
    payload["starts_at"], payload["ends_at"] = payload["ends_at"], payload["starts_at"]

    response = await alice.post("/bookings", json=payload, headers=idem())
    assert response.status_code == 422


# --------------------------------------------------------------------------
# Календарь
# --------------------------------------------------------------------------


async def test_booking_on_non_working_day_is_rejected(alice, resource):
    """Ближайшая суббота — нерабочий день по заглушке календаря."""
    day = date.today() + timedelta(days=1)
    while day.weekday() != 5:
        day += timedelta(days=1)

    response = await alice.post(
        "/bookings", json=slot(resource["id"], day=day), headers=idem()
    )
    assert response.status_code == 422
    assert_error_shape(response.json(), "NON_WORKING_DAY")


# --------------------------------------------------------------------------
# Состояние ресурса и лимиты
# --------------------------------------------------------------------------


async def test_booking_inactive_resource_is_conflict(alice, inactive_resource):
    response = await alice.post(
        "/bookings", json=slot(inactive_resource["id"]), headers=idem()
    )
    assert response.status_code == 409
    assert_error_shape(response.json(), "RESOURCE_INACTIVE")


async def test_active_bookings_limit(alice, resource):
    for hour in (9, 10, 11, 12, 13):
        response = await alice.post(
            "/bookings", json=slot(resource["id"], hour=hour), headers=idem()
        )
        assert response.status_code == 201, response.text

    sixth = await alice.post(
        "/bookings", json=slot(resource["id"], hour=14), headers=idem()
    )
    assert sixth.status_code == 409
    assert_error_shape(sixth.json(), "BOOKING_LIMIT_REACHED")


# --------------------------------------------------------------------------
# Пересечения
# --------------------------------------------------------------------------


async def test_overlapping_booking_is_conflict(alice, resource):
    first = await alice.post(
        "/bookings", json=slot(resource["id"], hour=10, minutes=120), headers=idem()
    )
    assert first.status_code == 201

    second = await alice.post(
        "/bookings", json=slot(resource["id"], hour=11, minutes=60), headers=idem()
    )
    assert second.status_code == 409
    assert_error_shape(second.json(), "SLOT_TAKEN")


async def test_adjacent_bookings_do_not_conflict(alice, resource):
    """
    Интервал полуоткрытый: [10:00, 11:00) и [11:00, 12:00) не пересекаются.
    Тест ловит ошибку в условии пересечения (>= вместо >).
    """
    first = await alice.post(
        "/bookings", json=slot(resource["id"], hour=10, minutes=60), headers=idem()
    )
    assert first.status_code == 201

    second = await alice.post(
        "/bookings", json=slot(resource["id"], hour=11, minutes=60), headers=idem()
    )
    assert second.status_code == 201, (
        "Смежные брони не пересекаются: конец одной совпадает с началом другой"
    )


async def test_same_time_different_resources_allowed(admin, alice, resource):
    created = await admin.post("/resources", json={"name": "Second", "capacity": 3})
    assert created.status_code == 201
    second_id = created.json()["id"]

    first = await alice.post("/bookings", json=slot(resource["id"]), headers=idem())
    assert first.status_code == 201

    second = await alice.post("/bookings", json=slot(second_id), headers=idem())
    assert second.status_code == 201, (
        "Ограничение непересечения действует в пределах одной переговорки"
    )


# --------------------------------------------------------------------------
# Переходы статусов и доступ
# --------------------------------------------------------------------------


async def test_confirm_moves_to_confirmed(alice, booking_payload):
    created = await alice.post("/bookings", json=booking_payload, headers=idem())
    booking_id = created.json()["id"]

    response = await alice.post(f"/bookings/{booking_id}/confirm")
    assert response.status_code == 200
    assert response.json()["status"] == "confirmed"


async def test_cancel_moves_to_cancelled(alice, booking_payload):
    created = await alice.post("/bookings", json=booking_payload, headers=idem())
    booking_id = created.json()["id"]

    response = await alice.post(f"/bookings/{booking_id}/cancel")
    assert response.status_code == 200
    assert response.json()["status"] == "cancelled"


async def test_double_cancel_is_conflict(alice, booking_payload):
    created = await alice.post("/bookings", json=booking_payload, headers=idem())
    booking_id = created.json()["id"]

    await alice.post(f"/bookings/{booking_id}/cancel")
    second = await alice.post(f"/bookings/{booking_id}/cancel")

    assert second.status_code == 409, (
        "Повторная отмена — конфликт состояния, а не успех и не 422"
    )
    assert_error_shape(second.json())


async def test_confirm_after_cancel_is_conflict(alice, booking_payload):
    created = await alice.post("/bookings", json=booking_payload, headers=idem())
    booking_id = created.json()["id"]

    await alice.post(f"/bookings/{booking_id}/cancel")
    response = await alice.post(f"/bookings/{booking_id}/confirm")

    assert response.status_code == 409
    assert_error_shape(response.json())


async def test_cannot_cancel_someone_elses_booking(alice, bob, booking_payload):
    created = await alice.post("/bookings", json=booking_payload, headers=idem())
    booking_id = created.json()["id"]

    response = await bob.post(f"/bookings/{booking_id}/cancel")
    assert response.status_code == 403, (
        "Отменить бронь может только её владелец. "
        "Это Broken Access Control — самая частая уязвимость из списка OWASP."
    )
    assert_error_shape(response.json(), "FORBIDDEN")


# --------------------------------------------------------------------------
# Доступность
# --------------------------------------------------------------------------


async def test_availability_excludes_booked_interval(alice, resource):
    day = next_working_day()
    created = await alice.post(
        "/bookings",
        json=slot(resource["id"], hour=10, minutes=60, day=day),
        headers=idem(),
    )
    assert created.status_code == 201
    booked_start = created.json()["starts_at"]

    response = await alice.get(
        f"/resources/{resource['id']}/availability", params={"date": day.isoformat()}
    )
    assert response.status_code == 200

    starts = {s["starts_at"] for s in response.json()["slots"]}
    assert booked_start not in starts, "Занятый интервал не должен попадать в свободные"


async def test_availability_requires_date(alice, resource):
    response = await alice.get(f"/resources/{resource['id']}/availability")
    assert response.status_code == 422
