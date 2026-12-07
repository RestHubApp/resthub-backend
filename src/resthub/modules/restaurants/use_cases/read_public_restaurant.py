from __future__ import annotations

from resthub.modules.restaurants.domain.entities import Restaurant, is_public_slug
from resthub.modules.restaurants.domain.exceptions import RestaurantSlugNotFoundError
from resthub.modules.restaurants.ports.restaurant_repository import RestaurantRepository


class ReadPublicRestaurant:
    """El local que se abre por su subdominio, antes de iniciar sesión.

    Solo responde por los locales reales y activos. Un identificador con forma
    inválida se descarta sin consultar la base.
    """

    def __init__(self, restaurants: RestaurantRepository) -> None:
        self._restaurants = restaurants

    async def __call__(self, raw_slug: str) -> Restaurant:
        # `lower()` vuelve ASCII a unos pocos caracteres (el signo Kelvin): se descartan antes.
        slug = raw_slug.lower() if raw_slug.isascii() else ""
        if not is_public_slug(slug):
            raise RestaurantSlugNotFoundError
        restaurant = await self._restaurants.get_by_slug(slug)
        if restaurant is None or not restaurant.is_active or restaurant.is_sandbox:
            raise RestaurantSlugNotFoundError
        return restaurant
