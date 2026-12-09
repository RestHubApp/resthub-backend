"""Ensamblado de la aplicación.

Este es el único lugar donde los módulos de dominio se conocen entre sí: monta
sus routers y conecta los puertos que un módulo declara con lo que otro ofrece
(ver `resthub.wiring`). Ningún módulo importa a otro.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import Annotated

from fastapi import Depends, FastAPI, Response, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from resthub.core.background import get_background_jobs
from resthub.core.body_limit import BodySizeLimitMiddleware
from resthub.core.clock import SystemClock
from resthub.core.compression import CompressionMiddleware
from resthub.core.config import Settings, get_settings
from resthub.core.database import engine, get_session_factory, warn_if_transport_unprotected
from resthub.core.database_errors import install_database_error_handlers
from resthub.core.errors import install_error_handlers
from resthub.core.events_router import router as events_router
from resthub.core.logs import configure_logging, get_logger
from resthub.core.openapi import document_error_responses
from resthub.core.rate_limit import RateLimitMiddleware
from resthub.core.realtime import (
    BILLING_TOPIC,
    CUSTOMERS_TOPIC,
    RESERVATIONS_TOPIC,
    RESTAURANT_TOPIC,
    TABLES_TOPIC,
)
from resthub.core.realtime_announcements import announces
from resthub.core.realtime_broker import get_broker
from resthub.core.request_deadline import RequestDeadlineMiddleware
from resthub.core.request_logging import REQUEST_ID_HEADER, RequestLoggingMiddleware
from resthub.core.security_headers import SecurityHeadersMiddleware
from resthub.core.session_cookie import CSRF_HEADER
from resthub.core.telemetry import get_telemetry
from resthub.core.tracing import Tracing, install_tracing
from resthub.core.unhandled_errors import UnhandledErrorMiddleware
from resthub.modules.accounts.adapters.api.activity_router import router as activity_router
from resthub.modules.accounts.adapters.api.auth_router import router as auth_router
from resthub.modules.accounts.adapters.api.dependencies import get_platform_sign_in
from resthub.modules.accounts.adapters.api.roles_router import permissions_router
from resthub.modules.accounts.adapters.api.roles_router import router as roles_router
from resthub.modules.accounts.adapters.api.staff_router import router as staff_router
from resthub.modules.billing.adapters.api.dependencies import get_invoice_archive_hook
from resthub.modules.billing.adapters.api.router import router as billing_router
from resthub.modules.customers.adapters.api.dependencies import get_linked_records
from resthub.modules.customers.adapters.api.router import router as customers_router
from resthub.modules.insights.adapters.api.router import router as insights_router
from resthub.modules.inventory.adapters.api.purchasing_router import router as purchasing_router
from resthub.modules.inventory.adapters.api.router import router as inventory_router
from resthub.modules.inventory.adapters.api.stock_control_router import (
    router as stock_control_router,
)
from resthub.modules.lookup.adapters.api.router import router as lookup_router
from resthub.modules.menu.adapters.api.router import router as menu_router
from resthub.modules.orders.adapters.api.cash_router import router as cash_router
from resthub.modules.orders.adapters.api.dependencies import (
    get_invoice_status_reader,
    get_sent_to_kitchen_hook,
    get_served_order_hook,
)
from resthub.modules.orders.adapters.api.orders_router import router as orders_router
from resthub.modules.orders.adapters.api.tables_router import router as tables_router
from resthub.modules.platform.adapters.api.activity_router import (
    router as platform_activity_router,
)
from resthub.modules.platform.adapters.api.auth_router import router as platform_auth_router
from resthub.modules.platform.adapters.api.dependencies import (
    get_restaurant_provisioning,
    get_sandbox_provisioning,
)
from resthub.modules.platform.adapters.api.observability_router import (
    router as platform_observability_router,
)
from resthub.modules.platform.adapters.api.restaurants_router import (
    router as platform_restaurants_router,
)
from resthub.modules.platform.adapters.api.sandbox_router import (
    preview_router as platform_preview_router,
)
from resthub.modules.platform.adapters.api.sandbox_router import (
    router as platform_sandbox_router,
)
from resthub.modules.platform.adapters.persistence.sqlalchemy_telemetry_sink import (
    SqlAlchemyTelemetrySink,
)
from resthub.modules.platform.adapters.security_alert_loop import SecurityAlertLoop
from resthub.modules.reservations.adapters.api.router import router as reservations_router
from resthub.modules.restaurants.adapters.api.public_router import router as public_router
from resthub.modules.restaurants.adapters.api.router import router as restaurant_router
from resthub.wiring.customer_records import get_customer_linked_records
from resthub.wiring.data_retention import DataRetentionLoop
from resthub.wiring.invoice_archive import get_invoice_archive_launcher
from resthub.wiring.kitchen_consumption import get_inventory_consumption
from resthub.wiring.kitchen_notes import get_kitchen_note_classification
from resthub.wiring.order_invoices import get_order_invoice_status
from resthub.wiring.platform_sign_in import get_platform_sign_in as get_module_platform_sign_in
from resthub.wiring.restaurant_provisioning import (
    get_restaurant_provisioning as get_module_restaurant_provisioning,
)
from resthub.wiring.sandbox import get_sandbox_provisioning as get_module_sandbox_provisioning

API_PREFIX = "/api/v1"
# Rutas que no se guardan en la telemetría, ni ellas ni sus eventos: el sondeo
# de vida (cada pocos segundos), la conexión de avisos (abierta por horas) y el
# propio panel (mirarlo no tiene que llenarlo).
# Rutas sin el plazo común: esperan a un tercero a propósito (la IA decidiendo;
# Lycet/SUNAT al emitir, reenviar o anular con nota de crédito, al armar el PDF
# para el correo o la descarga y al registrar el certificado; el frontend les da
# 60 s) o viven abiertas (el canal de avisos).
DEADLINE_EXEMPT_PATHS = (
    rf"{API_PREFIX}/events",
    rf"{API_PREFIX}/insights/waste/classify",
    rf"{API_PREFIX}/insights/restock/refresh",
    rf"{API_PREFIX}/insights/order-notes/classify",
    rf"{API_PREFIX}/billing/invoices(/\d+/(resend|void|email|pdf|xml|cdr))?",
    # Anular envía la nota de crédito: cortarla a medias desharía una nota que SUNAT
    # quizá ya aceptó, y su número se volvería a usar.
    rf"{API_PREFIX}/billing/credit-notes/\d+/(resend|pdf|xml|cdr)",
    rf"{API_PREFIX}/billing/settings/certificate",
)
# Rutas cuyas respuestas no se comprimen: el acceso entrega el `csrf_token` (BREACH, ver
# `core/compression.py`).
UNCOMPRESSED_PATHS = (
    f"{API_PREFIX}/auth",
    f"{API_PREFIX}/platform/auth",
)
UNTRACKED_PATHS = (
    f"{API_PREFIX}/health",
    f"{API_PREFIX}/events",
    f"{API_PREFIX}/platform/observability",
)

# Cuánto espera el sondeo de vida a la base antes de darla por caída. Corto a
# propósito: el sondeo tiene que contestar aunque la base no conteste.
HEALTH_DATABASE_TIMEOUT_SECONDS = 2.0
_health_probes: set[asyncio.Task[None]] = set()


async def _check_database(factory: async_sessionmaker[AsyncSession]) -> None:
    async with factory() as session:
        await session.execute(text("SELECT 1"))


def _health_probe_done(task: asyncio.Task[None]) -> None:
    if not task.cancelled():
        with suppress(Exception):
            task.exception()


# Cuánto vale la última respuesta de la base para los sondeos que llegan juntos.
HEALTH_RESULT_TTL_SECONDS = 1.0


class DatabaseProbe:
    """Mira la base para el sondeo de vida con una sola conexión a la vez.

    El sondeo no lleva sesión ni límite de tasa (lo piden la plataforma y el
    armazón sin parar), pero toma una conexión del mismo pool que las
    peticiones. Una ráfaga de sondeos ocupaba las 15 y los cobros esperaban
    hasta el plazo. Los sondeos que llegan juntos esperan al que ya está
    mirando y usan su resultado durante `HEALTH_RESULT_TTL_SECONDS`.
    """

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._checked_at: float | None = None
        self._available = False

    def _fresh(self) -> bool:
        return (
            self._checked_at is not None
            and time.monotonic() - self._checked_at < HEALTH_RESULT_TTL_SECONDS
        )

    async def available(self, factory: async_sessionmaker[AsyncSession]) -> bool:
        if self._fresh():
            return self._available
        async with self._lock:
            if not self._fresh():
                self._available = await _probe_database(factory)
                self._checked_at = time.monotonic()
            return self._available


async def _probe_database(factory: async_sessionmaker[AsyncSession]) -> bool:
    task = asyncio.create_task(_check_database(factory))
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=HEALTH_DATABASE_TIMEOUT_SECONDS)
    except (TimeoutError, OSError, SQLAlchemyError):
        return False
    finally:
        if not task.done():
            # El pool puede tardar varios segundos en deshacer una consulta
            # cancelada; no se espera ese cierre antes de responder al monitor.
            task.cancel()
            _health_probes.add(task)
            task.add_done_callback(_health_probes.discard)
            task.add_done_callback(_health_probe_done)
    return True


settings = get_settings()
logger = get_logger("resthub.app")


class HealthResponse(BaseModel):
    """Respuesta del sondeo de vida.

    Está tipada, y no devuelta como diccionario suelto, para que el esquema
    OpenAPI describa los campos y el frontend derive el tipo exacto.
    """

    status: str
    service: str
    version: str
    # `ok` o `unavailable`. Con la base caída el sondeo responde 503: el
    # proceso está vivo, pero no puede atender pedidos.
    database: str


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # El esquema lo crean las migraciones de Alembic, también en desarrollo.
    # Crearlo al arrancar dejaría que la base local se apartara del historial
    # de migraciones sin que nadie se enterara hasta el despliegue.
    broker = get_broker()
    await broker.start()
    # La telemetría del panel de observabilidad se guarda en la propia base.
    # El sumidero es de `platform`, que es quien la consulta; el núcleo solo
    # conoce su puerto. Apagada (`OBSERVABILITY_ENABLED=false`), no se instala
    # y la captura no hace nada.
    telemetry = get_telemetry()
    if telemetry.enabled:
        telemetry.install(SqlAlchemyTelemetrySink(get_session_factory()))
        await telemetry.start()
    # Revisa cada minuto si hay un pico de accesos fallidos, bloqueos o 403 (RFS-31).
    security_alerts = SecurityAlertLoop(get_session_factory(), SystemClock(), settings)
    security_alerts.start()
    # Cada `DATA_RETENTION_INTERVAL_SECONDS` borra o anonimiza los datos personales
    # que ya cumplieron su plazo (Ley N.º 29733).
    data_retention = DataRetentionLoop(get_session_factory(), SystemClock(), settings)
    data_retention.start()
    logger.info("app.started", version=settings.app_version, debug=settings.debug)
    warn_if_any_proxy_is_trusted(settings)
    warn_if_transport_unprotected(settings)
    yield
    await data_retention.stop()
    await security_alerts.stop()
    # Lo que quedó corriendo en segundo plano (clasificar notas con la IA)
    # tiene unos segundos para terminar antes de cortar la base.
    await get_background_jobs().shutdown()
    # Escribe lo que quedó en la cola antes de cerrar la base.
    await telemetry.stop()
    await broker.stop()
    await engine.dispose()
    # Entrega las trazas que quedaron en la cola del exportador.
    tracing: Tracing | None = app.state.tracing
    if tracing is not None:
        tracing.shutdown()
    logger.info("app.stopped")


def _install_middlewares(app: FastAPI) -> None:
    """Registra los middlewares; el orden importa (el último agregado queda por fuera)."""
    # El más interno: el 500 de un error del programa sale en JSON con su
    # `code` y pasa por CORS, el registro y las cabeceras de seguridad.
    app.add_middleware(UnhandledErrorMiddleware)
    # Por dentro de CORS: el 503 del plazo también lleva
    # sus cabeceras y el navegador deja leerlo.
    app.add_middleware(
        RequestDeadlineMiddleware,
        seconds=settings.request_deadline_seconds,
        exempt=DEADLINE_EXEMPT_PATHS,
    )
    # También por dentro de CORS, para que el navegador deje leer el 429. El
    # sondeo de vida y el canal de avisos quedan fuera: los pide la plataforma
    # y el armazón sin parar, y no son lo que se quiere frenar.
    app.add_middleware(
        RateLimitMiddleware,
        per_minute=settings.rate_limit_per_minute,
        exempt=(f"{API_PREFIX}/health", f"{API_PREFIX}/events"),
    )
    # Por dentro de CORS, para que el navegador deje leer el 413, y por fuera
    # de todo lo que lee el cuerpo. Vale también sin sesión.
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.max_request_body_bytes)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_allowed_origins,
        allow_origin_regex=settings.cors_allowed_origin_regex,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "Accept",
            "Cache-Control",
            "Last-Event-ID",
            CSRF_HEADER,
            REQUEST_ID_HEADER,
        ],
        # Sin exponerla, el navegador no deja leer la cabecera desde otro
        # origen y el frontend no podría anotar el identificador de un error.
        expose_headers=[REQUEST_ID_HEADER],
    )
    # Por fuera de CORS y por dentro de las cabeceras de seguridad y del registro: comprime el
    # cuerpo ya terminado, y el registro anota el estado sin leer el cuerpo.
    app.add_middleware(CompressionMiddleware, excluded_prefixes=UNCOMPRESSED_PATHS)
    # Una base caída responde 503 en JSON, no un 500 genérico.
    install_database_error_handlers(app)
    # Cada error lleva su `code`; el 422 de validación conserva su lista.
    install_error_handlers(app)
    # El esquema OpenAPI declara también los errores que el servidor devuelve de verdad.
    document_error_responses(app)
    # Se agrega al final para quedar por fuera de CORS: así también se
    # registran las respuestas que CORS corta antes de llegar a un router.
    # Por fuera de todo lo demás, para que también las respuestas cortadas
    # (un 429, un preflight de CORS) lleven las cabeceras de seguridad.
    app.add_middleware(
        SecurityHeadersMiddleware, csp_exempt=(f"{API_PREFIX}/docs", f"{API_PREFIX}/redoc")
    )
    app.add_middleware(RequestLoggingMiddleware, untracked_paths=UNTRACKED_PATHS)


def warn_if_any_proxy_is_trusted(config: Settings) -> bool:
    """Avisa si uvicorn cree `X-Forwarded-*` de cualquiera fuera de desarrollo.

    Con `FORWARDED_ALLOW_IPS=*`, la IP y el esquema que uvicorn anota los escribe el cliente.
    Los límites no se engañan (leen la última IP de `X-Forwarded-For`), pero sí los logs de
    uvicorn y cualquier código futuro que lea `request.client`. Devuelve si avisó.
    """
    trusts_anyone = "*" in (part.strip() for part in config.forwarded_allow_ips.split(","))
    if trusts_anyone and not config.debug:
        logger.warning(
            "app.forwarded_allow_ips_wildcard",
            hint="Acota FORWARDED_ALLOW_IPS al rango del proxy o déjala sin definir.",
        )
        return True
    return False


def create_app() -> FastAPI:
    # Se configura acá y no al importar el módulo: uvicorn instala sus propios
    # handlers antes de cargar la aplicación, y esta llamada los reemplaza.
    configure_logging(level=settings.log_level, json=settings.log_json)

    app = FastAPI(
        title="RestHub API",
        version=settings.app_version,
        description="API modular para la gestión de restaurantes pequeños.",
        lifespan=lifespan,
        # El esquema y la documentación cuelgan del prefijo versionado para
        # que el proxy del frontend, que solo reenvía `/api`, los alcance.
        # Fuera de depuración no se publican: el esquema completo del API no
        # tiene por qué estar a la vista de cualquiera.
        openapi_url=f"{API_PREFIX}/openapi.json" if settings.debug else None,
        docs_url=f"{API_PREFIX}/docs" if settings.debug else None,
        redoc_url=f"{API_PREFIX}/redoc" if settings.debug else None,
        # FastAPI trae su propia telemetría OpenTelemetry desde 0.143. Las trazas
        # ya las instala `core/tracing.py` solo cuando hay colector; la nativa
        # duplicaría el span de cada petición, así que va apagada entera.
        telemetry={
            "tracing": False,
            "metrics": False,
            "logs": False,
            "operation_spans": False,
            "auto_configure": False,
        },
    )

    _install_middlewares(app)
    database_probe = DatabaseProbe()

    @app.get(
        f"{API_PREFIX}/health",
        tags=["system"],
        summary="Sondeo de vida",
        responses={status.HTTP_503_SERVICE_UNAVAILABLE: {"model": HealthResponse}},
    )
    async def health(
        response: Response,
        factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
    ) -> HealthResponse:
        # Sin mirar la base, el sondeo decía «ok» con PostgreSQL caído y todos
        # los pedidos fallando (experimento de caos 01).
        database = "ok" if await database_probe.available(factory) else "unavailable"
        if database != "ok":
            response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return HealthResponse(
            status="ok" if database == "ok" else "degraded",
            service=settings.app_name,
            version=settings.app_version,
            database=database,
        )

    app.include_router(events_router, prefix=f"{API_PREFIX}/events", tags=["system"])
    app.include_router(auth_router, prefix=f"{API_PREFIX}/auth", tags=["auth"])
    # Estos routers avisan su tema a todo el local con cada cambio: sus casos
    # de uso no dirigen el aviso a nadie en particular.
    app.include_router(
        restaurant_router,
        prefix=f"{API_PREFIX}/restaurant",
        tags=["restaurant"],
        dependencies=[Depends(announces(RESTAURANT_TOPIC))],
    )
    app.include_router(public_router, prefix=f"{API_PREFIX}/public", tags=["public"])
    app.include_router(staff_router, prefix=f"{API_PREFIX}/staff", tags=["staff"])
    app.include_router(roles_router, prefix=f"{API_PREFIX}/roles", tags=["roles"])
    app.include_router(permissions_router, prefix=f"{API_PREFIX}/permissions", tags=["roles"])
    app.include_router(activity_router, prefix=f"{API_PREFIX}/activity", tags=["activity"])
    app.include_router(menu_router, prefix=f"{API_PREFIX}/menu", tags=["menu"])
    app.include_router(
        tables_router,
        prefix=f"{API_PREFIX}/tables",
        tags=["tables"],
        dependencies=[Depends(announces(TABLES_TOPIC))],
    )
    app.include_router(orders_router, prefix=f"{API_PREFIX}/orders", tags=["orders"])
    app.include_router(cash_router, prefix=f"{API_PREFIX}/cash", tags=["cash"])
    # El inventario cuelga de un solo prefijo, repartido en tres routers.
    for inventory_part, tag in (
        (inventory_router, "inventory"),
        (purchasing_router, "purchasing"),
        (stock_control_router, "stock-control"),
    ):
        app.include_router(inventory_part, prefix=f"{API_PREFIX}/inventory", tags=[tag])
    app.include_router(insights_router, prefix=f"{API_PREFIX}/insights", tags=["insights"])
    app.include_router(
        billing_router,
        prefix=f"{API_PREFIX}/billing",
        tags=["billing"],
        dependencies=[Depends(announces(BILLING_TOPIC))],
    )
    app.include_router(
        customers_router,
        prefix=f"{API_PREFIX}/customers",
        tags=["customers"],
        dependencies=[Depends(announces(CUSTOMERS_TOPIC))],
    )
    app.include_router(
        reservations_router,
        prefix=f"{API_PREFIX}/reservations",
        tags=["reservations"],
        dependencies=[Depends(announces(RESERVATIONS_TOPIC))],
    )
    app.include_router(lookup_router, prefix=f"{API_PREFIX}/lookup", tags=["lookup"])
    # La administración del sistema: otra credencial, otro alcance. Un token
    # de restaurante no pasa de acá, ni uno de plataforma de las rutas de arriba.
    app.include_router(
        platform_auth_router, prefix=f"{API_PREFIX}/platform/auth", tags=["platform"]
    )
    app.include_router(
        platform_restaurants_router,
        prefix=f"{API_PREFIX}/platform/restaurants",
        tags=["platform"],
    )
    app.include_router(
        platform_activity_router, prefix=f"{API_PREFIX}/platform/activity", tags=["platform"]
    )
    # La vista previa: solo entra al local de muestra, nunca a uno real.
    app.include_router(
        platform_sandbox_router, prefix=f"{API_PREFIX}/platform/sandbox", tags=["platform"]
    )
    app.include_router(
        platform_preview_router, prefix=f"{API_PREFIX}/platform/preview", tags=["platform"]
    )
    # Cómo anda la aplicación: tráfico, errores, latencias y logs.
    app.include_router(
        platform_observability_router,
        prefix=f"{API_PREFIX}/platform/observability",
        tags=["platform"],
    )

    # `orders` declara qué avisa al servir un pedido pero no quién escucha; su
    # dependencia por omisión no hace nada. Acá se reemplaza por el consumo de
    # insumos del inventario. Es el mecanismo de inyección de FastAPI usado
    # para lo que es: elegir la implementación de un puerto al ensamblar.
    app.dependency_overrides[get_served_order_hook] = get_inventory_consumption
    # Igual con el aviso de platos que llegan a cocina: lo escucha la
    # clasificación de notas de `insights`, que busca alergias sin demorar al
    # mesero (corre después de responder).
    app.dependency_overrides[get_sent_to_kitchen_hook] = get_kitchen_note_classification
    # `billing` declara que un comprobante aceptado se respalda, no cómo: acá se lanza como
    # tarea en segundo plano, tras confirmar la transacción, para no frenar el cobro.
    app.dependency_overrides[get_invoice_archive_hook] = get_invoice_archive_launcher
    # `platform` pide dar de alta y editar restaurantes y encargados, que son
    # de `restaurants` y `accounts`; lo hacen sus casos de uso.
    app.dependency_overrides[get_restaurant_provisioning] = get_module_restaurant_provisioning
    # Igual con el local de muestra y los códigos de vista previa, que son de
    # `restaurants` y `accounts`.
    app.dependency_overrides[get_sandbox_provisioning] = get_module_sandbox_provisioning
    # El acceso es único: `accounts` pide verificar también las cuentas de la
    # administración del sistema, que son de `platform`.
    app.dependency_overrides[get_platform_sign_in] = get_module_platform_sign_in
    # `customers` pide, para los derechos ARCO, los pedidos y reservas de un
    # cliente, que son de `orders` y `reservations`.
    app.dependency_overrides[get_linked_records] = get_customer_linked_records
    # `orders` pregunta si un pedido tiene comprobante antes de anularle un cobro;
    # los comprobantes son de `billing`.
    app.dependency_overrides[get_invoice_status_reader] = get_order_invoice_status
    # Al final, para que la traza de OpenTelemetry quede por fuera de todos los middlewares y
    # el log de cada petición ya lleve su `trace_id`. Sin endpoint, no hace nada.
    app.state.tracing = install_tracing(app, settings, engine=engine)
    return app


app = create_app()
