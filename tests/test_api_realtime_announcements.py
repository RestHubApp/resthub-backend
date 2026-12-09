"""Avisos en vivo declarados por router, y el stock al servir o cambiar una receta.

Mesas, reservas, clientes, comprobantes y ajustes del local avisan su tema con
cada operación que cambia algo (`core/realtime_announcements`).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from resthub.core.clock import SystemClock
from resthub.core.realtime import (
    BILLING_TOPIC,
    CUSTOMERS_TOPIC,
    RESERVATIONS_TOPIC,
    RESTAURANT_TOPIC,
    STOCK_TOPIC,
    TABLES_TOPIC,
    RealtimeEvent,
)
from resthub.core.realtime_broker import LocalBroker
from tests.builders import SeededMenu, seed_menu
from tests.conftest import StaffedRestaurant, authorization_for, url

TABLES_URL = url("tables")
ORDERS_URL = url("orders")
INVENTORY_URL = url("inventory")

Change = Callable[[], Awaitable[Response]]


@pytest.fixture
async def menu_a(session: AsyncSession, restaurant_a: StaffedRestaurant) -> SeededMenu:
    return await seed_menu(session, restaurant_a.id)


async def _notices_of(broker: LocalBroker, change: Change) -> tuple[Response, list[RealtimeEvent]]:
    """Lo que respondió la operación y los avisos que salieron mientras corría."""
    async with broker.subscribe() as queue:
        response = await change()
        await asyncio.sleep(0)
        return response, [queue.get_nowait() for _ in range(queue.qsize())]


def _tomorrow_evening() -> str:
    day = (SystemClock().now() - timedelta(hours=5) + timedelta(days=1)).date()
    return f"{day.isoformat()}T20:00:00-05:00"


async def _ingredient(client: AsyncClient, local: StaffedRestaurant, name: str) -> dict[str, Any]:
    response = await client.post(
        f"{INVENTORY_URL}/ingredients",
        json={"name": name, "unit": "g", "min_stock": "0", "unit_cost": "0"},
        headers=authorization_for(local.admin),
    )
    assert response.status_code == 201, response.text
    return response.json()


async def test_changing_tables_notifies_whole_restaurant(
    client: AsyncClient, restaurant_a: StaffedRestaurant, broker: LocalBroker
) -> None:
    admin = authorization_for(restaurant_a.admin)

    response, notices = await _notices_of(
        broker, lambda: client.post(TABLES_URL, json={"label": "Terraza"}, headers=admin)
    )

    assert response.status_code == 201, response.text
    assert notices == [
        RealtimeEvent(restaurant_id=restaurant_a.id, topic=TABLES_TOPIC, everyone=True)
    ]


async def test_reading_tables_notifies_nobody(
    client: AsyncClient, restaurant_a: StaffedRestaurant, broker: LocalBroker
) -> None:
    response, notices = await _notices_of(
        broker, lambda: client.get(TABLES_URL, headers=authorization_for(restaurant_a.waiter))
    )

    assert response.status_code == 200
    assert notices == []


async def test_rejected_change_notifies_nobody(
    client: AsyncClient, restaurant_a: StaffedRestaurant, broker: LocalBroker
) -> None:
    admin = authorization_for(restaurant_a.admin)
    waiter = authorization_for(restaurant_a.waiter)
    await client.post(TABLES_URL, json={"label": "Barra"}, headers=admin)

    duplicate, after_duplicate = await _notices_of(
        broker, lambda: client.post(TABLES_URL, json={"label": "barra"}, headers=admin)
    )
    forbidden, after_forbidden = await _notices_of(
        broker, lambda: client.post(TABLES_URL, json={"label": "Salón"}, headers=waiter)
    )

    # El aviso se encola antes de correr la operación y se descarta con su transacción.
    assert (duplicate.status_code, forbidden.status_code) == (409, 403)
    assert after_duplicate == []
    assert after_forbidden == []


async def test_editing_restaurant_notifies_whole_restaurant(
    client: AsyncClient, restaurant_a: StaffedRestaurant, broker: LocalBroker
) -> None:
    response, notices = await _notices_of(
        broker,
        lambda: client.patch(
            url("restaurant"),
            json={"name": "Doña Rosa"},
            headers=authorization_for(restaurant_a.admin),
        ),
    )

    assert response.status_code == 200, response.text
    assert [(notice.topic, notice.everyone) for notice in notices] == [(RESTAURANT_TOPIC, True)]


async def test_saving_customer_notifies_whole_restaurant(
    client: AsyncClient, restaurant_a: StaffedRestaurant, broker: LocalBroker
) -> None:
    response, notices = await _notices_of(
        broker,
        lambda: client.post(
            url("customers"),
            json={"name": "Ana Torres", "consent": True},
            headers=authorization_for(restaurant_a.admin),
        ),
    )

    assert response.status_code == 201, response.text
    assert CUSTOMERS_TOPIC in {notice.topic for notice in notices}
    assert {notice.restaurant_id for notice in notices} == {restaurant_a.id}


async def test_reserving_notifies_whole_restaurant(
    client: AsyncClient, restaurant_a: StaffedRestaurant, menu_a: SeededMenu, broker: LocalBroker
) -> None:
    body = {
        "customer_name": "Familia Ríos",
        "party_size": 6,
        "phone": "988777666",
        "reserved_for": _tomorrow_evening(),
        "table_id": menu_a.table_1,
    }

    response, notices = await _notices_of(
        broker,
        lambda: client.post(
            url("reservations"), json=body, headers=authorization_for(restaurant_a.waiter)
        ),
    )

    assert response.status_code == 201, response.text
    assert RESERVATIONS_TOPIC in {notice.topic for notice in notices}


async def test_saving_billing_settings_notifies_whole_restaurant(
    client: AsyncClient, restaurant_a: StaffedRestaurant, broker: LocalBroker
) -> None:
    body = {
        "ruc": "20123456789",
        "legal_name": "Cevichería Doña Rosa S.A.C.",
        "address": "Av. Larco 123, Trujillo",
        "igv_rate": "18.00",
        "boleta_series": "B001",
        "factura_series": "F001",
    }

    response, notices = await _notices_of(
        broker,
        lambda: client.put(
            url("billing/settings"), json=body, headers=authorization_for(restaurant_a.admin)
        ),
    )

    assert response.status_code == 200, response.text
    assert [notice.topic for notice in notices] == [BILLING_TOPIC]


async def test_replacing_recipe_notifies_stock(
    client: AsyncClient, restaurant_a: StaffedRestaurant, menu_a: SeededMenu, broker: LocalBroker
) -> None:
    beef = await _ingredient(client, restaurant_a, "Lomo de res")

    response, notices = await _notices_of(
        broker,
        lambda: client.put(
            f"{INVENTORY_URL}/recipes/{menu_a.lomo}",
            json={"lines": [{"ingredient_id": beef["id"], "quantity": "180"}]},
            headers=authorization_for(restaurant_a.admin),
        ),
    )

    # No se movió stock, pero el plato puede pasar a estar «Sin insumos».
    assert response.status_code == 200, response.text
    assert [notice.topic for notice in notices] == [STOCK_TOPIC]


async def test_serving_dish_with_recipe_notifies_stock(
    client: AsyncClient, restaurant_a: StaffedRestaurant, menu_a: SeededMenu, broker: LocalBroker
) -> None:
    admin = authorization_for(restaurant_a.admin)
    waiter = authorization_for(restaurant_a.waiter)
    beef = await _ingredient(client, restaurant_a, "Lomo de res")
    await client.post(
        f"{INVENTORY_URL}/purchases",
        json={"ingredient_id": beef["id"], "quantity": "5000", "unit_cost": "0.045"},
        headers=admin,
    )
    await client.put(
        f"{INVENTORY_URL}/recipes/{menu_a.lomo}",
        json={"lines": [{"ingredient_id": beef["id"], "quantity": "180"}]},
        headers=admin,
    )
    order = await client.post(
        ORDERS_URL,
        json={"type": "takeaway", "items": [{"menu_item_id": menu_a.lomo, "quantity": 1}]},
        headers=waiter,
    )
    order_id = order.json()["id"]
    await client.post(f"{ORDERS_URL}/{order_id}/send", headers=waiter)
    await client.post(f"{ORDERS_URL}/{order_id}/ready", headers=admin)

    served, notices = await _notices_of(
        broker, lambda: client.post(f"{ORDERS_URL}/{order_id}/served", headers=waiter)
    )

    # El pedido cambió y, además, se descontaron insumos: la carta y el
    # inventario de los demás tienen que volver a pedirse.
    assert served.status_code == 200, served.text
    assert {notice.topic for notice in notices} == {"orders", STOCK_TOPIC}
    stock = next(notice for notice in notices if notice.topic == STOCK_TOPIC)
    assert (stock.restaurant_id, stock.everyone) == (restaurant_a.id, True)


async def test_serving_dish_without_recipe_notifies_orders_only(
    client: AsyncClient, restaurant_a: StaffedRestaurant, menu_a: SeededMenu, broker: LocalBroker
) -> None:
    admin = authorization_for(restaurant_a.admin)
    waiter = authorization_for(restaurant_a.waiter)
    order = await client.post(
        ORDERS_URL,
        json={"type": "takeaway", "items": [{"menu_item_id": menu_a.chicha, "quantity": 1}]},
        headers=waiter,
    )
    order_id = order.json()["id"]
    await client.post(f"{ORDERS_URL}/{order_id}/send", headers=waiter)
    await client.post(f"{ORDERS_URL}/{order_id}/ready", headers=admin)

    served, notices = await _notices_of(
        broker, lambda: client.post(f"{ORDERS_URL}/{order_id}/served", headers=waiter)
    )

    assert served.status_code == 200, served.text
    assert {notice.topic for notice in notices} == {"orders"}
