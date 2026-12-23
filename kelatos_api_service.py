import asyncio
import logging
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

import httpx

from config import settings
from sheets_service import REPAIR_COLUMNS, _extract_repair, phones_match, normalize_phone

logger = logging.getLogger(__name__)

# Reintentos ante fallos transitorios (timeout, caida momentanea, 5xx) antes
# de darnos por vencidos y avisar al cliente de un problema tecnico. NO se
# reintenta ante 404 (resguardo real no encontrado) ni 4xx como 401/403
# (credenciales invalidas: reintentar no lo arregla, solo demora la respuesta).
_MAX_INTENTOS = 3
_ESPERA_ENTRE_INTENTOS = 1.0  # segundos


class KelatosApiUnavailable(Exception):
    """El backend Kelatos no respondio correctamente (dominio caido, timeout,
    401, 5xx...). Se distingue de un 404 real (resguardo/telefono que
    efectivamente no existe) para que el bot nunca le diga al cliente que su
    resguardo esta mal cuando en realidad la API esta inaccesible."""


def _inferir_tipo_equipo(marca: str, modelo: str, caracteristicas: str) -> str:
    """El Sheet 'Equipos' original tenia una columna tipo con valores como
    'Gamer'/'Surface' que _categoria() (sheets_service.format_equipos_for_prompt)
    usa para clasificar. La tabla kelatos_app.equipos no trajo ese dato con el
    mismo significado (solo 'Portatil'/'Normal'), asi que se reconstruye aqui
    a partir de marca/modelo/caracteristicas — _categoria() sigue intacta, solo
    cambia lo que le llega en 'tipo'. Nunca debe devolver "" (una tipo vacia
    hace que _categoria() devuelva "" y el equipo se descarte silenciosamente
    en format_equipos_for_prompt)."""
    texto = f"{marca} {modelo} {caracteristicas}".lower()
    if "surface" in marca.lower():
        return "Microsoft Surface"
    if any(k in texto for k in ("gaming", "gamer", "rtx", "gtx", "radeon rx")):
        return "Gamer"
    return "Portátil"


_IVA_RATE = Decimal("1.21")  # IVA 21% — ver "Siempre se emite factura con IVA (21%)" en config.py


def _precio_con_iva(precio_cliente: str) -> str:
    """"precio_cliente" en /v1/stock_piezas es el precio SIN IVA (columna
    "Precio cliente" del dashboard) — el que se le debe mostrar al cliente
    es "Total cliente" (CON IVA), una columna distinta que la API no expone
    directamente. Se calcula aqui aplicando el 21% fijo del negocio, en vez
    de mostrar el precio sin IVA tal cual (bug detectado: el bot enseñaba
    70,25€ cuando el precio real de venta es 85,00€)."""
    try:
        total = (Decimal(precio_cliente) * _IVA_RATE).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return str(total)
    except (InvalidOperation, TypeError):
        return precio_cliente


def _candidate_phones(phone: str) -> list[str]:
    """Reproduce la tolerancia de phones_match() (Sheets) contra un filtro de
    igualdad exacta (la API del dashboard no soporta LIKE) — genera varias
    variantes plausibles del mismo numero (con/sin '+', con/sin espacio tras
    el prefijo de pais, con/sin el propio prefijo 34) y las prueba en orden
    hasta encontrar coincidencia. cliente_telefono en Postgres no tiene un
    formato unico — se ha visto guardado como "+34 XXXXXXXXX" (con espacio,
    el mas comun en datos reales) y como "34XXXXXXXXX" (sin espacio) segun
    el origen del alta. No es tan tolerante como phones_match() (que compara
    TODOS los registros ya normalizados), pero cubre los formatos reales mas
    comunes sin tener que traer toda la tabla al bot."""
    base = normalize_phone(phone)
    if not base:
        return []
    sin_prefijo = base[2:] if base.startswith("34") and len(base) > 9 else base
    con_prefijo = base if base.startswith("34") else f"34{base}"
    candidatos = [
        con_prefijo,
        f"+{con_prefijo}",
        f"+34 {sin_prefijo}",
        f"34 {sin_prefijo}",
        sin_prefijo,
    ]
    vistos: set[str] = set()
    resultado = []
    for c in candidatos:
        if c and c not in vistos:
            vistos.add(c)
            resultado.append(c)
    return resultado


class KelatosApiService:
    """Sustituye a SheetsService para la busqueda de reparaciones por
    resguardo/telefono — el Sheet "Reparaciones" que usaba este bot ya no es
    la fuente real: los datos viven ahora en Postgres, servidos por la API
    del dashboard (kelatos-rep-back) en KELATOS_API_BASE_URL. El resto del
    bot (precios, equipos, Chatwoot, Calendar, EspoCRM) sigue igual, sin
    tocar — solo esta pieza cambia de origen de datos.

    Mismo contrato publico que SheetsService.get_repair_by_resguardo() /
    get_repairs_by_phone() (misma forma de dict, misma lista REPAIR_COLUMNS)
    para no tener que tocar main.py mas alla de instanciar esta clase en
    vez de SheetsService — format_repairs_for_prompt() sigue viviendo en
    sheets_service.py (es un formateador puro, no toca Sheets ni la API).
    """

    def __init__(self):
        self.base_url = settings.KELATOS_API_BASE_URL.rstrip("/")
        self.token = settings.KELATOS_API_TOKEN

    async def _get(self, path: str, params: dict | None = None) -> dict | None:
        if not self.base_url or not self.token:
            logger.error("KELATOS_API_BASE_URL/KELATOS_API_TOKEN no configurados")
            raise KelatosApiUnavailable("KELATOS_API_BASE_URL/KELATOS_API_TOKEN no configurados")

        last_error: Exception | None = None
        for intento in range(1, _MAX_INTENTOS + 1):
            try:
                async with httpx.AsyncClient(timeout=10) as client:
                    resp = await client.get(
                        f"{self.base_url}{path}",
                        headers={"Authorization": f"Bearer {self.token}"},
                        params=params,
                    )
                    if resp.status_code == 404:
                        # Un 404 real de la API es JSON. Un 404 en HTML/texto
                        # (p.ej. Vercel "DEPLOYMENT_NOT_FOUND" por una
                        # KELATOS_API_BASE_URL antigua) es un fallo de
                        # configuracion, no un resguardo inexistente.
                        if "application/json" not in resp.headers.get("content-type", ""):
                            logger.error(
                                f"Kelatos API 404 no-JSON en {path} (URL base mal configurada?): "
                                f"{resp.text[:200]}"
                            )
                            raise KelatosApiUnavailable(f"404 no-JSON en {self.base_url}{path}")
                        return None
                    resp.raise_for_status()
                    return resp.json()
            except httpx.HTTPStatusError as e:
                if e.response.status_code < 500:
                    # 401/403/etc: error del cliente, reintentar no sirve de nada.
                    logger.error(f"Kelatos API HTTP error on {path}: {e.response.status_code} - {e.response.text}")
                    raise KelatosApiUnavailable(f"HTTP {e.response.status_code}") from e
                last_error = e
                logger.warning(
                    f"Kelatos API HTTP {e.response.status_code} en {path} "
                    f"(intento {intento}/{_MAX_INTENTOS})"
                )
            except (httpx.TimeoutException, httpx.ConnectError) as e:
                last_error = e
                logger.warning(f"Kelatos API no responde en {path} (intento {intento}/{_MAX_INTENTOS}): {e}")
            except Exception as e:
                logger.error(f"Error calling Kelatos API {path}: {e}", exc_info=True)
                raise KelatosApiUnavailable(str(e)) from e

            if intento < _MAX_INTENTOS:
                await asyncio.sleep(_ESPERA_ENTRE_INTENTOS)

        logger.error(f"Kelatos API no disponible tras {_MAX_INTENTOS} intentos en {path}: {last_error}")
        raise KelatosApiUnavailable(str(last_error))

    async def get_repair_by_resguardo(self, resguardo: str, phone: str | None = None) -> dict | None:
        """Reproduce SheetsService.get_repair_by_resguardo() contra
        GET /v1/reparaciones/:resguardo (fila cruda completa) — se filtra
        aqui mismo a REPAIR_COLUMNS antes de devolver, igual que
        _extract_repair() hacia con las filas del Sheet."""
        resguardo_clean = resguardo.strip()
        data = await self._get(f"/v1/reparaciones/{resguardo_clean}")
        if not data or not data.get("ok") or not data.get("row"):
            return None
        row = data["row"]
        if phone is not None:
            record_phone = str(row.get("cliente_telefono", ""))
            if not record_phone or not phones_match(record_phone, phone):
                return None
        return _extract_repair(row)

    async def get_repairs_by_phone(self, phone: str) -> list[dict]:
        """Reproduce SheetsService.get_repairs_by_phone() — la API del
        dashboard solo filtra por igualdad exacta (GET /v1/reparaciones?
        cliente_telefono=...), asi que se prueban unas pocas variantes
        normalizadas del numero (ver _candidate_phones) en vez de traer
        toda la tabla para comparar en Python."""
        vistos: set[str] = set()
        resultado: list[dict] = []
        for candidato in _candidate_phones(phone):
            data = await self._get("/v1/reparaciones", {"cliente_telefono": candidato, "limit": 50})
            if not data or not data.get("ok"):
                continue
            for row in data.get("rows", []):
                resguardo = str(row.get("resguardo", ""))
                if resguardo and resguardo not in vistos:
                    vistos.add(resguardo)
                    resultado.append(_extract_repair(row))
        logger.info(f"Found {len(resultado)} repairs by phone for {phone}")
        return resultado

    async def get_available_equipos(self) -> list[dict]:
        """Reproduce SheetsService.get_available_equipos() — antes leia la
        pestana "Equipos" del Sheet de reparaciones (ya no existe / no es la
        fuente real); ahora usa GET /v1/equipos, el mismo endpoint canonico
        que ya usa el dashboard (kelatos-rep-back server.js) para el modulo
        de Alquileres. Mismo filtro de disponibilidad que el original: activo,
        estado=DISPONIBLE, sin defectos, sin observaciones. Devuelve la misma
        forma de dict (marca/modelo/tipo/sistema_operativo/caracteristicas)
        que espera format_equipos_for_prompt() (sheets_service.py, sin tocar).

        No se atrapa KelatosApiUnavailable aqui: un fallo/timeout real del
        backend se propaga para que main.py lo distinga de "no hay equipos
        disponibles" (antes se devolvia [] en ambos casos, y el bot le decia
        al cliente que no habia NINGUN equipo en stock aunque el problema
        real fuera que la API no respondio a tiempo)."""
        data = await self._get("/v1/equipos")
        if not data or not data.get("ok"):
            return []
        disponibles: list[dict] = []
        for e in data.get("equipos", []):
            estado = str(e.get("estado", "")).strip().upper()
            defectos = str(e.get("defectos", "")).strip()
            observaciones = str(e.get("observaciones", "")).strip()
            if estado != "DISPONIBLE" or defectos or observaciones:
                continue
            marca = str(e.get("marca", "")).strip()
            modelo = str(e.get("modelo", "")).strip()
            sistema_operativo = str(e.get("sistemaOperativo", "")).strip()
            caracteristicas = str(e.get("caracteristicas", "")).strip()
            disponibles.append({
                "marca": marca,
                "modelo": modelo,
                "tipo": _inferir_tipo_equipo(marca, modelo, caracteristicas),
                "sistema_operativo": sistema_operativo,
                "caracteristicas": caracteristicas,
            })
        logger.info(f"Found {len(disponibles)} available rental equipos")
        return disponibles

    async def get_cargadores_disponibles(self) -> list[dict]:
        """Catalogo real de cargadores de portatil/ordenador (Don Cargador),
        desde GET /v1/stock_piezas (tabla "Stock de Piezas" del dashboard,
        filtrada a categoria CARGADOR). Incluye precio real y stock
        disponible — no es solo gestion bajo pedido ciega, hay unidades ya
        en tienda. Se excluyen filas inactivas y entradas de prueba
        (nombre contiene "prueba", usadas para testear el dashboard)."""
        # limit explicito: el default de la API es 100 y ya hay 87 piezas
        # activas en total (todas las categorias, no solo cargadores) — sin
        # esto, si el inventario crece se perderian silenciosamente filas
        # mas alla de la pagina 1.
        # No se atrapa KelatosApiUnavailable aqui: un fallo/timeout real del
        # backend se propaga para que main.py lo distinga de "no hay
        # cargadores" (antes se devolvia [] en ambos casos, y el bot le
        # decia al cliente "no tengo informacion de stock" aunque el cargador
        # SI existiera y el problema fuera solo que la API no respondio a
        # tiempo — mismo patron ya corregido en get_repairs_by_phone).
        data = await self._get("/v1/stock_piezas", {"limit": 1000})
        if not data or not data.get("ok"):
            return []
        cargadores: list[dict] = []
        for r in data.get("rows", []):
            if r.get("activo") is False:
                continue
            categoria = str(r.get("categoria", "")).strip().upper()
            nombre = str(r.get("nombre", "")).strip()
            if "CARGADOR" not in categoria or "PRUEBA" in nombre.upper():
                continue
            precio_cliente = str(r.get("precio_cliente", "")).strip()
            cargadores.append({
                "referencia": str(r.get("referencia", "")).strip(),
                "nombre": nombre,
                "precio_con_iva": _precio_con_iva(precio_cliente),
                "stock_disponible": r.get("stock_disponible") or 0,
            })
        logger.info(f"Found {len(cargadores)} cargadores en stock_piezas")
        return cargadores
