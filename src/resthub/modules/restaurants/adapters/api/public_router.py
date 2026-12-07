"""Adaptador de entrada HTTP de lo público de un local, sin sesión.

El frontend lo consulta al abrir `<slug>.resthubapp.com` para saber si el local
existe y cómo se llama. No devuelve nada más que nombre e identificador corto.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Path, status

from resthub.core.errors import api_error
from resthub.modules.restaurants.adapters.api.dependencies import RestaurantRepositoryDep
from resthub.modules.restaurants.adapters.api.schemas import PublicRestaurantResponse
from resthub.modules.restaurants.domain.exceptions import RestaurantSlugNotFoundError
from resthub.modules.restaurants.use_cases.read_public_restaurant import ReadPublicRestaurant

router = APIRouter()

# Más largo que un identificador válido a propósito: la forma la juzga el caso de uso y
# responde 404, no 422.
SlugPath = Annotated[str, Path(max_length=120)]


@router.get(
    "/restaurants/{slug}",
    response_model=PublicRestaurantResponse,
    summary="Datos públicos de un local por su identificador",
)
async def read_public_restaurant(
    slug: SlugPath, restaurants: RestaurantRepositoryDep
) -> PublicRestaurantResponse:
    try:
        restaurant = await ReadPublicRestaurant(restaurants)(slug)
    except RestaurantSlugNotFoundError as error:
        raise api_error(status.HTTP_404_NOT_FOUND, error) from error
    return PublicRestaurantResponse(name=restaurant.name, slug=restaurant.slug)
