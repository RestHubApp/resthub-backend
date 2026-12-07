"""Entidad de dominio de restaurantes.

Python puro. Sin FastAPI, sin SQLAlchemy, sin Pydantic. Los contratos de Import
Linter lo verifican.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from resthub.core.clock import utc_now
from resthub.core.local_time import DEFAULT_TIMEZONE, is_valid_timezone
from resthub.core.opening_hours import (
    InvalidOpeningHoursError as InvalidHoursError,
)
from resthub.core.opening_hours import (
    OpeningPeriod,
    validate_opening_hours,
)
from resthub.modules.restaurants.domain.exceptions import (
    InvalidDiscountLimitError,
    InvalidIdleLockError,
    InvalidOpeningHoursError,
    InvalidRestaurantNameError,
    InvalidSlugError,
    InvalidTimezoneError,
    InvalidWasteApprovalThresholdError,
)

MAX_NAME_LENGTH = 120
MAX_SLUG_LENGTH = 60
# El identificador corto sirve en URLs y en el nombre de archivos exportados,
# así que se limita a lo que no necesita escaparse en ninguno de los dos.
_SLUG_PATTERN = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
# Los del local de muestra. Un restaurante real no los toma: si pudiera,
# bloquearía la creación del local de muestra o su reinicio.
SANDBOX_SLUG_PREFIX = "muestra"
# Los subdominios que ya tienen dueño: la entrada general, la administración del
# sistema, el API y el sitio. Un local con uno de ellos chocaría con esos hosts.
RESERVED_HOST_SLUGS = frozenset({"app", "admin", "api", "www"})
# Lo que cabe en una etiqueta de nombre de dominio (60 como máximo, sin guion en los extremos).
_PUBLIC_SLUG_PATTERN = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,58}[a-z0-9])?")
# Lo que un mesero puede descontar sin el encargado, si nadie lo cambió.
DEFAULT_WAITER_DISCOUNT_PERCENT = Decimal("10.00")
# Desde qué monto (en soles, a costo vigente) una merma espera al encargado.
DEFAULT_WASTE_APPROVAL_THRESHOLD = Decimal("50.00")
_MAX_THRESHOLD = Decimal("99999999.99")
# Bloqueo de la sesión por inactividad (RFS-29): diez minutos si nadie lo cambió.
DEFAULT_IDLE_LOCK_MINUTES = 10
MAX_IDLE_LOCK_MINUTES = 120
_CENT = Decimal("0.01")
MAX_PERCENT = Decimal(100)


@dataclass(slots=True)
class Restaurant:
    name: str
    slug: str
    timezone: str = DEFAULT_TIMEZONE
    # Tope del descuento que aplica un mesero al cobrar; por encima, y las
    # cortesías, solo el encargado.
    max_waiter_discount_percent: Decimal = DEFAULT_WAITER_DISCOUNT_PERCENT
    # Un plato cuya receta pide más insumo del que hay se muestra agotado y no
    # se puede pedir. Se apaga si el local todavía no lleva el stock al día.
    auto_out_of_stock: bool = True
    # Las notas y los motivos de merma se envían, sin datos personales, a un
    # proveedor de IA externo. Apagado, deciden las reglas y nada sale.
    external_ai_enabled: bool = True
    # Una merma que vale más que esto no toca el stock hasta que la aprueba
    # alguien con `inventory.approve_waste`. `None`: ninguna pide aprobación.
    waste_approval_threshold: Decimal | None = DEFAULT_WASTE_APPROVAL_THRESHOLD
    # Minutos sin uso tras los que se bloquea la sesión hasta poner el PIN
    # (RFS-29); 0 lo apaga.
    idle_lock_minutes: int = DEFAULT_IDLE_LOCK_MINUTES
    # El horario de atención (RFS-32): un acceso fuera de él queda marcado en
    # el historial. Vacío, ninguno se marca.
    opening_hours: tuple[OpeningPeriod, ...] = ()
    is_active: bool = True
    # El local de muestra de la vista previa (ver `platform`). Para el resto
    # del sistema es un restaurante como cualquier otro; se fija al crearlo y
    # no cambia.
    is_sandbox: bool = False
    id: int | None = None
    created_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        self.name = validate_name(self.name)
        self.slug = validate_slug(self.slug)
        self.timezone = validate_timezone(self.timezone)
        self.max_waiter_discount_percent = validate_discount_limit(self.max_waiter_discount_percent)
        self.waste_approval_threshold = validate_waste_threshold(self.waste_approval_threshold)
        self.idle_lock_minutes = validate_idle_lock_minutes(self.idle_lock_minutes)

    def set_opening_hours(self, periods: tuple[OpeningPeriod, ...]) -> None:
        try:
            self.opening_hours = validate_opening_hours(periods)
        except InvalidHoursError as error:
            raise InvalidOpeningHoursError(str(error)) from error

    def rename(self, name: str) -> None:
        self.name = validate_name(name)

    def move_to_timezone(self, timezone: str) -> None:
        self.timezone = validate_timezone(timezone)

    def limit_waiter_discount(self, percent: Decimal) -> None:
        self.max_waiter_discount_percent = validate_discount_limit(percent)

    def require_waste_approval_above(self, amount: Decimal | None) -> None:
        self.waste_approval_threshold = validate_waste_threshold(amount)

    def archive(self, slug: str) -> None:
        """Lo desactiva y le cambia el identificador corto, para que otro pueda usar el suyo."""
        self.slug = validate_slug(slug)
        self.is_active = False


def validate_name(raw: str) -> str:
    # Espacios repetidos en el medio también se colapsan: el nombre sale en el
    # encabezado de la aplicación y en los comprobantes.
    name = " ".join(raw.split())
    if not name:
        message = "El nombre del restaurante no puede quedar vacío."
        raise InvalidRestaurantNameError(message)
    if len(name) > MAX_NAME_LENGTH:
        message = f"El nombre del restaurante no puede pasar de {MAX_NAME_LENGTH} caracteres."
        raise InvalidRestaurantNameError(message)
    return name


def validate_slug(raw: str) -> str:
    slug = raw.strip().lower()
    if len(slug) > MAX_SLUG_LENGTH or not _SLUG_PATTERN.fullmatch(slug):
        raise InvalidSlugError(raw)
    return slug


def is_reserved_slug(slug: str) -> bool:
    return slug.startswith(SANDBOX_SLUG_PREFIX) or slug in RESERVED_HOST_SLUGS


def is_public_slug(raw: str) -> bool:
    """¿La forma sirve como subdominio de un local? Se decide antes de tocar la base."""
    return _PUBLIC_SLUG_PATTERN.fullmatch(raw) is not None


def validate_idle_lock_minutes(minutes: int) -> int:
    if not 0 <= minutes <= MAX_IDLE_LOCK_MINUTES:
        message = f"El bloqueo por inactividad va de 0 (apagado) a {MAX_IDLE_LOCK_MINUTES} minutos."
        raise InvalidIdleLockError(message)
    return minutes


def validate_discount_limit(raw: Decimal) -> Decimal:
    percent = Decimal(raw)
    if percent < 0 or percent > MAX_PERCENT:
        message = "El descuento máximo del mesero va de 0 a 100 %."
        raise InvalidDiscountLimitError(message)
    if percent != percent.quantize(_CENT):
        message = "El descuento máximo admite como máximo dos decimales."
        raise InvalidDiscountLimitError(message)
    return percent.quantize(_CENT)


def validate_waste_threshold(raw: Decimal | None) -> Decimal | None:
    if raw is None:
        return None
    amount = Decimal(raw)
    if not amount.is_finite() or amount < 0 or amount > _MAX_THRESHOLD:
        message = "El monto para aprobar mermas tiene que ser cero o un monto positivo."
        raise InvalidWasteApprovalThresholdError(message)
    if amount != amount.quantize(_CENT):
        message = "El monto para aprobar mermas admite como máximo dos decimales."
        raise InvalidWasteApprovalThresholdError(message)
    return amount.quantize(_CENT)


def validate_timezone(raw: str) -> str:
    timezone = raw.strip()
    if not is_valid_timezone(timezone):
        raise InvalidTimezoneError(raw)
    return timezone
