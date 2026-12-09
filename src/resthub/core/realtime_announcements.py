"""Avisar al local de los cambios de un router, sin tocar cada caso de uso.

Para lo que cualquier cambio interesa al local por igual (las mesas, las
reservas, los clientes, los comprobantes, los ajustes del restaurante) el
aviso se declara al montar el router: toda operación que cambia algo publica
su tema, y una nueva queda cubierta sin acordarse de avisar. Los módulos que
avisan con más detalle (a quién, sobre qué pedido) lo siguen haciendo en sus
casos de uso.

El aviso se encola antes de correr la operación y sale recién si la
transacción se confirma: una operación rechazada no avisa nada.
"""

from __future__ import annotations

from collections.abc import Callable

from fastapi import Request

from resthub.core.auth import PrincipalDep
from resthub.core.realtime import RealtimeEvent
from resthub.core.realtime_broker import EventPublisherDep

# Una lectura no cambia nada: no hay de qué avisar.
_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def announces(topic: str) -> Callable[[Request, PrincipalDep, EventPublisherDep], None]:
    """Dependencia que avisa `topic` a todo el local con cada operación que cambia algo.

    A todo el local y sin datos: cada pantalla vuelve a pedir lo suyo y la API
    le responde según sus permisos.
    """

    def announce(request: Request, principal: PrincipalDep, events: EventPublisherDep) -> None:
        if request.method not in _READ_METHODS:
            events.publish(
                RealtimeEvent(restaurant_id=principal.restaurant_id, topic=topic, everyone=True)
            )

    return announce
