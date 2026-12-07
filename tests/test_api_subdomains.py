"""Un local por subdominio: datos públicos por `slug` y acceso restringido a su local."""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from resthub.core.access_history import AccessHistoryRow, AccessOutcome
from resthub.modules.platform.adapters.persistence.sqlalchemy_admin_repository import (
    SqlAlchemyPlatformAdminRepository,
)
from resthub.modules.platform.domain.entities import PlatformAdmin
from resthub.modules.restaurants.adapters.persistence.models import RestaurantRow
from tests.conftest import (
    TEST_HASHER,
    VALID_PASSWORD,
    StaffedRestaurant,
    staffed_restaurant,
    url,
)

LOGIN_URL = url("auth/login")
ADMIN_EMAIL = "equipo@resthub.dev"


def _public(slug: str) -> str:
    return url(f"public/restaurants/{slug}")


async def _set(session: AsyncSession, restaurant: StaffedRestaurant, **values: object) -> None:
    await session.execute(
        update(RestaurantRow).where(RestaurantRow.id == restaurant.id).values(**values)
    )
    await session.commit()


async def _failed_attempts(session: AsyncSession) -> int:
    return int(
        await session.scalar(
            select(func.count())
            .select_from(AccessHistoryRow)
            .where(AccessHistoryRow.outcome == AccessOutcome.FAILED.value)
        )
        or 0
    )


# --- GET /public/restaurants/{slug} ------------------------------------------


async def test_public_restaurant_returns_name_and_slug_without_authentication(
    client: AsyncClient, restaurant_a: StaffedRestaurant
) -> None:
    response = await client.get(_public("local-a"))

    assert response.status_code == 200
    assert response.json() == {"name": "Restaurante local-a", "slug": "local-a"}


async def test_public_restaurant_compares_the_slug_in_lowercase(
    client: AsyncClient, restaurant_a: StaffedRestaurant
) -> None:
    response = await client.get(_public("LOCAL-A"))

    assert response.status_code == 200
    assert response.json()["slug"] == "local-a"


async def test_public_restaurant_unknown_slug_responds_404_with_the_api_error(
    client: AsyncClient,
) -> None:
    response = await client.get(_public("no-existe"))

    assert response.status_code == 404
    assert response.json()["code"] == "restaurant_slug_not_found"


async def test_public_restaurant_inactive_responds_404(
    client: AsyncClient, session: AsyncSession, restaurant_a: StaffedRestaurant
) -> None:
    await _set(session, restaurant_a, is_active=False)

    response = await client.get(_public("local-a"))

    assert (response.status_code, response.json()["code"]) == (404, "restaurant_slug_not_found")


async def test_public_restaurant_sandbox_responds_404(
    client: AsyncClient, session: AsyncSession, restaurant_a: StaffedRestaurant
) -> None:
    await _set(session, restaurant_a, is_sandbox=True)

    response = await client.get(_public("local-a"))

    assert (response.status_code, response.json()["code"]) == (404, "restaurant_slug_not_found")


@pytest.mark.parametrize(
    "slug",
    ["-local", "local-", "local_a", "lo.cal", "a" * 61, "local%20a", "k\u212a"],
)
async def test_public_restaurant_malformed_slug_responds_404_without_querying(
    client: AsyncClient, session: AsyncSession, slug: str
) -> None:
    """Un `slug` de forma inválida no llega a la base: se prueba con un local que sí existe."""
    await staffed_restaurant(session, "k")

    response = await client.get(_public(slug))

    assert (response.status_code, response.json()["code"]) == (404, "restaurant_slug_not_found")


# --- POST /auth/login con restaurant_slug ------------------------------------


@pytest.fixture
async def platform_admin(session: AsyncSession) -> PlatformAdmin:
    admin = await SqlAlchemyPlatformAdminRepository(session).add(
        PlatformAdmin(
            email=ADMIN_EMAIL,
            full_name="Equipo RestHub",
            password_hash=TEST_HASHER.hash(VALID_PASSWORD),
        )
    )
    await session.commit()
    return admin


async def test_login_with_the_restaurants_own_slug_succeeds(
    client: AsyncClient, restaurant_a: StaffedRestaurant
) -> None:
    response = await client.post(
        LOGIN_URL,
        json={
            "email": "mesero@local-a.pe",
            "password": VALID_PASSWORD,
            "restaurant_slug": "Local-A",
        },
    )

    assert response.status_code == 200
    assert response.json()["restaurant"]["slug"] == "local-a"


async def test_login_with_another_restaurants_slug_is_an_invalid_credential(
    client: AsyncClient,
    session: AsyncSession,
    restaurant_a: StaffedRestaurant,
    restaurant_b: StaffedRestaurant,
) -> None:
    wrong_password = await client.post(
        LOGIN_URL, json={"email": "mesero@local-a.pe", "password": "mala-mala"}
    )
    before = await _failed_attempts(session)

    foreign = await client.post(
        LOGIN_URL,
        json={
            "email": "mesero@local-a.pe",
            "password": VALID_PASSWORD,
            "restaurant_slug": "local-b",
        },
    )

    assert foreign.status_code == 401
    assert (foreign.json(), foreign.headers["www-authenticate"]) == (
        wrong_password.json(),
        wrong_password.headers["www-authenticate"],
    )
    assert await _failed_attempts(session) == before + 1


async def test_login_with_a_foreign_slug_counts_toward_the_throttle(
    client: AsyncClient, restaurant_a: StaffedRestaurant, restaurant_b: StaffedRestaurant
) -> None:
    body = {"email": "mesero@local-a.pe", "password": VALID_PASSWORD, "restaurant_slug": "local-b"}
    for _ in range(5):
        assert (await client.post(LOGIN_URL, json=body)).status_code == 401

    blocked = await client.post(
        LOGIN_URL, json={"email": "mesero@local-a.pe", "password": VALID_PASSWORD}
    )

    assert (blocked.status_code, blocked.json()["code"]) == (429, "login_throttled")


async def test_login_with_a_foreign_slug_is_rejected_before_the_second_factor(
    client: AsyncClient, restaurant_a: StaffedRestaurant, restaurant_b: StaffedRestaurant
) -> None:
    """Sin el código de verificación el 401 sigue siendo el genérico, no `two_factor_required`."""
    response = await client.post(
        LOGIN_URL,
        json={
            "email": "mesero@local-a.pe",
            "password": VALID_PASSWORD,
            "restaurant_slug": "local-b",
        },
    )

    assert response.status_code == 401
    assert response.json()["code"] != "two_factor_required"


async def test_platform_account_with_a_slug_is_an_invalid_credential(
    client: AsyncClient,
    session: AsyncSession,
    platform_admin: PlatformAdmin,
    restaurant_a: StaffedRestaurant,
) -> None:
    without_slug = await client.post(
        LOGIN_URL, json={"email": ADMIN_EMAIL, "password": VALID_PASSWORD}
    )
    assert (without_slug.status_code, without_slug.json()["kind"]) == (200, "platform")
    before = await _failed_attempts(session)

    with_slug = await client.post(
        LOGIN_URL,
        json={"email": ADMIN_EMAIL, "password": VALID_PASSWORD, "restaurant_slug": "local-a"},
    )

    assert with_slug.status_code == 401
    assert "access_token" not in with_slug.json()
    assert await _failed_attempts(session) == before + 1


async def test_login_without_a_slug_behaves_as_before(
    client: AsyncClient, restaurant_a: StaffedRestaurant
) -> None:
    response = await client.post(
        LOGIN_URL, json={"email": "mesero@local-a.pe", "password": VALID_PASSWORD}
    )

    assert response.status_code == 200
    assert response.json()["restaurant"]["slug"] == "local-a"


async def test_login_rejects_a_slug_longer_than_60_characters(client: AsyncClient) -> None:
    response = await client.post(
        LOGIN_URL,
        json={"email": "a@b.pe", "password": "x", "restaurant_slug": "a" * 61},
    )

    assert response.status_code == 422
