import logging
import json
import re
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from fastapi import FastAPI, Request, Response, HTTPException, Query
from fastapi.responses import JSONResponse
from contextlib import asynccontextmanager
from slowapi import Limiter
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded

from config import settings

# Rate limiter: max requests per IP
limiter = Limiter(key_func=get_remote_address)

# Per-phone rate limit settings
PHONE_RATE_LIMIT = 10  # max messages per phone number
PHONE_RATE_WINDOW = 60  # in seconds

from database import Database
from openai_service import OpenAIService
from whatsapp_service import WhatsAppService
from sheets_service import SheetsService
from kelatos_api_service import KelatosApiService, KelatosApiUnavailable
from chatwoot_service import ChatwootService
# Odoo DESCONECTADO - reemplazado por EspoCRM.
# from odoo_service import OdooService
from espocrm_service import EspoCRMService
from intent_classifier import classify_intent
from faq_service import load_brand_faq
from calendar_service import CalendarService, process_ai_calendar_command

# Logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger(__name__)

# Services
db = Database()
openai_svc = OpenAIService()
whatsapp_svc = WhatsAppService()
sheets_svc = SheetsService()
kelatos_svc = KelatosApiService()
chatwoot_svc = ChatwootService()
# Odoo DESCONECTADO - reemplazado por EspoCRM.
# odoo_svc = OdooService()
espocrm_svc = EspoCRMService()
calendar_svc = CalendarService()


# Marcadores del flujo de cita/recogida que aparecen en el último mensaje del bot
# cuando está pidiendo al cliente que confirme el resumen antes de registrar.
APPOINTMENT_FLOW_MARKERS = (
    "Resumen de tu cita",
    "Resumen de tu recogida",
    "Resumen de tu solicitud de alquiler",
    "Resumen de tu envío de vuelta",
    "¿Es correcto?",
)


def _is_in_appointment_flow(history: list[dict]) -> bool:
    """True si el último mensaje del bot pidió confirmación de cita/recogida.

    Sirve para rescatar turnos donde el cliente responde solo 'si' y el
    clasificador no detecta wants_appointment por falta de contexto.
    """
    if not history:
        return False
    for msg in reversed(history):
        if msg.get("role") == "assistant":
            content = msg.get("content", "") or ""
            return any(m in content for m in APPOINTMENT_FLOW_MARKERS)
    return False


_BUDGET_DECISION_KEYWORDS = [
    "rechaz", "no acepto", "no lo acepto", "acepto el presupuesto",
    "acepto la reparacion", "acepto la reparación", "sí acepto",
    "si acepto", "no quiero que lo reparen", "cancelar la reparacion",
    "cancelar la reparación", "no me interesa la reparacion",
    "no me interesa la reparación",
]
_BUDGET_CONTEXT_KEYWORDS = ["presupuesto", "reparacion", "reparación", "precio"]

BUDGET_DECISION_RESPONSE = (
    "Para aceptar o rechazar el presupuesto es necesario que respondas al correo "
    "electrónico en el que te lo enviamos. Por WhatsApp no podemos gestionar esa "
    "confirmación. 😊"
)

# Etiqueta que n8n añade a la conversación mientras espera la respuesta del
# cliente a la encuesta de satisfacción. Si está presente, el bot debe
# ignorar la respuesta para que no compitan ambos sistemas por contestar.
SURVEY_LABEL = "encuesta_reseña_pendiente"

SURVEY_RESPONSES = {
    "muy bueno",
    "bueno",
    "malo",
    "muy malo",
}

# ── Webhook idempotency & aviso de adjuntos (en memoria; despliegue de un solo proceso) ──
#
# Meta y Chatwoot reintentan la entrega del webhook si la respuesta tarda
# (la generación de la respuesta con IA puede tardar varios segundos). Sin
# protección, cada reintento se procesaba como un mensaje nuevo: se volvía a
# clasificar la intención y a generar una respuesta con IA distinta cada vez,
# de ahí que el cliente recibiera varias contestaciones distintas para el
# mismo mensaje ("¡Claro! ¿modelo de tu Mac...?" repetido con variaciones).
_SEEN_EVENTS_TTL = 600  # segundos que se recuerda un id de evento ya procesado
_seen_events: dict[str, float] = {}

# Cuando el cliente envía varias imágenes seguidas, cada una llega como un
# evento de webhook independiente. Sin control, el bot respondía "solo puedo
# leer mensajes de texto" una vez por cada imagen. Este cooldown limita ese
# aviso a como mucho uno por conversación cada N segundos.
_ATTACHMENT_NOTICE_COOLDOWN = 20
_last_attachment_notice: dict[str, float] = {}


def _is_duplicate_event(event_key: str) -> bool:
    """True si event_key ya se proceso recientemente (reintento de webhook).

    Marca el evento como visto como efecto secundario. Purga entradas viejas
    para que el diccionario no crezca sin límite (estado en memoria, se
    reinicia si el proceso se reinicia).
    """
    now = time.monotonic()
    stale = [k for k, ts in _seen_events.items() if now - ts > _SEEN_EVENTS_TTL]
    for k in stale:
        del _seen_events[k]
    if event_key in _seen_events:
        return True
    _seen_events[event_key] = now
    return False


def _should_send_attachment_notice(key: str) -> bool:
    """False si ya se envio el aviso de 'solo texto' a esta conversacion
    dentro de la ventana de cooldown (evita repetirlo una vez por cada
    imagen cuando el cliente envia varias seguidas)."""
    now = time.monotonic()
    last = _last_attachment_notice.get(key)
    if last is not None and now - last < _ATTACHMENT_NOTICE_COOLDOWN:
        return False
    _last_attachment_notice[key] = now
    return True


# El dedup por "id" de evento (_is_duplicate_event) no detecta todos los
# reintentos: si Chatwoot/Meta reenvian el mensaje con un id distinto (o el
# aviso interno de "error with the agent bot" dispara un segundo
# procesamiento), el bot volvia a clasificar y generar una respuesta de IA
# nueva para el mismo mensaje del cliente, enviando 2-3 respuestas distintas
# (caso real: cliente preguntó una sola vez "Hacen este tipo de arreglos?" y
# recibió 3 respuestas con redacciones distintas). Esta ventana recuerda, por
# conversacion, el ultimo mensaje del cliente ya atendido, para no volver a
# procesarlo si llega de nuevo poco despues.
_REPLY_DEBOUNCE_SECONDS = 120
_last_replied_message: dict[str, tuple[str, float]] = {}


def _is_already_replied(conversation_key: str, message_text: str) -> bool:
    """True si ya se empezo a responder a este mismo mensaje del cliente en
    esta conversacion dentro de la ventana de debounce."""
    now = time.monotonic()
    stale = [k for k, (_, ts) in _last_replied_message.items() if now - ts > _REPLY_DEBOUNCE_SECONDS]
    for k in stale:
        del _last_replied_message[k]
    last = _last_replied_message.get(conversation_key)
    if last is None:
        return False
    last_text, _ts = last
    return last_text == message_text.strip().lower()


def _mark_replied(conversation_key: str, message_text: str) -> None:
    _last_replied_message[conversation_key] = (message_text.strip().lower(), time.monotonic())


_CONDITIONAL_BUDGET_PREFIX_RE = re.compile(r"\bsi\b[^.?!,]{0,25}$")


def _is_budget_decision(text: str, history: list[dict]) -> bool:
    """True si el mensaje es una aceptación o rechazo REAL de presupuesto.

    Excluye menciones condicionales/hipotéticas ("si no acepto...", "si
    rechazo...") -- son preguntas sobre un escenario hipotético, no una
    decisión real del cliente. Caso real: cliente pregunta "¿Cuánto cuesta
    el diagnóstico si no acepto el presupuesto?" y luego "Y si rechazo el
    presupuesto, ¿tengo que pagar algo por el diagnóstico?" -- el bot
    respondía ambas veces con el mensaje de aceptar/rechazar por correo,
    ignorando por completo la pregunta real sobre el coste del diagnóstico.
    """
    t = text.lower()
    for kw in _BUDGET_DECISION_KEYWORDS:
        idx = t.find(kw)
        if idx != -1 and not _CONDITIONAL_BUDGET_PREFIX_RE.search(t[:idx]):
            return True
    # "rechazarlo", "aceptarlo" solos necesitan contexto de presupuesto en el historial
    for kw in ["rechazarlo", "aceptarlo", "no lo quiero", "adelante"]:
        idx = t.find(kw)
        if idx == -1 or _CONDITIONAL_BUDGET_PREFIX_RE.search(t[:idx]):
            continue
        combined = " ".join(
            m.get("content", "") for m in (history or []) if m.get("content")
        ).lower()
        if any(ctx_kw in combined for ctx_kw in _BUDGET_CONTEXT_KEYWORDS):
            return True
    return False


# El prompt le exige al modelo cerrar el bloque de beneficios con este aviso
# (ver config.py, seccion ESTADO... PROTOCOLO DE REPARACION), pero en la
# practica el modelo lo omite con cierta frecuencia pese a varias rondas de
# refuerzo del prompt (reportado repetidas veces en produccion). Como ultima
# red de seguridad, se inserta por codigo si el bloque de beneficios aparecio
# sin el aviso, en vez de seguir confiando unicamente en que el modelo lo
# recuerde.
_BENEFITS_BLOCK_MARKER = "Lo bueno es que trabajamos con total transparencia"
_WARRANTY_DISCLAIMER_KEY = "servicio técnico independiente"
_WARRANTY_DISCLAIMER_TEXT = (
    "ℹ️ Recuerda, somos un servicio técnico independiente. "
    "No reparamos equipos con garantía del fabricante."
)


def _ensure_warranty_disclaimer(text: str) -> str:
    """Si la respuesta incluye el bloque de beneficios pero el modelo omitio
    el aviso de garantia de fabricante, lo inserta justo despues de la ultima
    linea con ✅ (antes de cualquier otra cosa, como las opciones de entrega)."""
    if _BENEFITS_BLOCK_MARKER not in text or _WARRANTY_DISCLAIMER_KEY in text:
        return text

    lines = text.split("\n")
    last_bullet_idx = None
    for i, line in enumerate(lines):
        if line.strip().startswith("✅"):
            last_bullet_idx = i
    if last_bullet_idx is None:
        return text

    logger.warning("Bloque de beneficios sin aviso de garantia de fabricante — insertado por codigo")
    lines[last_bullet_idx + 1:last_bullet_idx + 1] = ["", _WARRANTY_DISCLAIMER_TEXT]
    return "\n".join(lines)


# Mismo problema que el aviso de garantia: dentro del bloque de beneficios,
# el modelo repetidamente afirma "GRATUITO" sin condicion para equipos que en
# realidad son de pago (reportado con KitchenAid y Xiaomi) — y a la inversa,
# un primer intento de arreglarlo por prompt hizo que el modelo empezara a
# pegar la plantilla condicional completa ("GRATUITO para X — 20€+IVA para
# Y") tal cual al cliente, en vez de resolverla (reportado con Rowenta). Esta
# funcion resuelve la linea en base a si el texto menciona algun equipo del
# grupo gratuito — nunca deja la plantilla sin resolver ni un "GRATUITO" sin
# base real.
#
# IMPORTANTE (casos reales: ThinkPad X1 Carbon, PS5, Lenovo 2-en-1, Lenovo
# Legion 5): al principio esta funcion solo corregia la linea cuando quedaba
# "sin resolver" (mencionando literalmente "gratuito" en la propia linea de
# diagnostico). Pero el modelo tambien escribe, con total confianza y sin
# rastro de la palabra "gratuito", una linea "20€+IVA" ya "resuelta" pero con
# el valor EQUIVOCADO para un portatil/consola/etc. — ese caso no activaba
# ninguna correccion. Ahora se detecta CUALQUIER linea de diagnostico (este o
# no "resuelta") y se recalcula siempre contra las palabras clave del resto
# del mensaje, salvo que el mensaje mencione explicitamente un "monitor"
# (ambiguedad real: Legion/ROG/Predator/HP/Dell/Asus/Acer/MSI se usan tanto
# para portatiles como para monitores, y un monitor de esas marcas SI es de
# pago) — en ese caso se respeta la decision del modelo sin tocarla.
_FREE_DIAGNOSTIC_KEYWORDS = (
    "ordenador", "portátil", "portatil", "consola", "surface", "dyson", "thermomix",
    "laptop", "notebook", "pc gaming", " pc ", "mac", "hp", "dell", "lenovo", "asus",
    "msi", "toshiba", "acer", "gigabyte", "xbox", "playstation", "nintendo", "switch",
    "thinkpad", "legion", "ideapad", "vostro", "inspiron", "pavilion", "zenbook",
    "vivobook", "aspire", "satellite", "macbook",
)
_DIAGNOSTIC_LINE_RE = re.compile(r"diagn[oó]stic", re.IGNORECASE)
_DIAGNOSTIC_COST_RE = re.compile(r"gratuit|20\s*€?\s*\+?\s*iva|20\s*€", re.IGNORECASE)
_MONITOR_EXCLUSION_RE = re.compile(r"\bmonitor(es)?\b", re.IGNORECASE)
_DIAGNOSTIC_FREE_LINE = "✅ Diagnostico *GRATUITO*"
_DIAGNOSTIC_PAID_LINE = "✅ Diagnostico *20€+IVA* (se descuenta si aceptas el presupuesto)"


def _ensure_conditional_diagnostic_line(text: str) -> str:
    """Corrige la linea de diagnostico del bloque de beneficios. Detecta
    CUALQUIER linea de diagnostico con coste (resuelta o no) y la recalcula
    en base a si el resto del mensaje menciona algun equipo del grupo
    gratuito, salvo que el mensaje mencione explicitamente "monitor"
    (ambiguedad real con marcas/lineas compartidas con portatiles)."""
    if _BENEFITS_BLOCK_MARKER not in text:
        return text

    lines = text.split("\n")
    diag_idx = [
        i for i, l in enumerate(lines)
        if _DIAGNOSTIC_LINE_RE.search(l) and _DIAGNOSTIC_COST_RE.search(l)
    ]
    if not diag_idx:
        return text

    # Busca las palabras del grupo gratuito SOLO fuera de las lineas de
    # diagnostico — esas lineas pueden listar "ordenadores/portatiles/..."
    # como parte de la plantilla sin resolver, lo que daria un falso
    # positivo si se buscara en el texto completo.
    rest_text = "\n".join(l for i, l in enumerate(lines) if i not in diag_idx)
    rest_lower = rest_text.lower()

    if _MONITOR_EXCLUSION_RE.search(rest_text):
        # Ambiguedad real (p.ej. "monitor Dell", "monitor Legion") — no
        # hay forma fiable de decidir por palabras clave, se respeta lo
        # que decidio el modelo.
        return text

    es_gratuito = any(kw in rest_lower for kw in _FREE_DIAGNOSTIC_KEYWORDS)
    resolved = _DIAGNOSTIC_FREE_LINE if es_gratuito else _DIAGNOSTIC_PAID_LINE

    changed = False
    for i in diag_idx:
        if lines[i].strip() != resolved:
            logger.warning(f"Linea de diagnostico incorrecta o sin resolver — corregida por codigo a: {resolved}")
            lines[i] = resolved
            changed = True
    return "\n".join(lines) if changed else text


# Red de seguridad por codigo: pese a reforzar el prompt (PRIORIDAD ABSOLUTA,
# punto 4), el modelo repitio la afirmacion falsa de que no reparamos Xbox,
# aunque faq/consolas.txt lista Xbox 360/One/Series X/S como consolas
# soportadas igual que PlayStation y Nintendo (casos reales: conversaciones
# #3761 y #3765, el segundo ocurrido DESPUES de reforzar el prompt). No hay
# ninguna exclusion real de modelo para Xbox, asi que esta negacion siempre
# es un dato inventado — se sustituye la respuesta completa por una correcta.
_XBOX_EXCLUSION_RE = re.compile(
    r"no\s+(?:trabajamos\s+con|reparamos|realizamos\s+la\s+reparaci[oó]n\s+de)\s+(?:consolas?\s+)?xbox",
    re.IGNORECASE,
)
_XBOX_CORRECTED_RESPONSE = (
    "¡Hola! 😊 Sí reparamos consolas Xbox (360, One, Series X/S), además de PlayStation y Nintendo. "
    "Cuéntame qué modelo tienes y qué avería presenta para poder ayudarte."
)


def _ensure_no_false_xbox_exclusion(text: str) -> str:
    """Corrige la afirmacion falsa de que no reparamos Xbox (ver nota arriba)."""
    if not _XBOX_EXCLUSION_RE.search(text):
        return text
    logger.warning("Exclusion falsa de Xbox detectada en la respuesta — corregida por codigo")
    return _XBOX_CORRECTED_RESPONSE


# Red de seguridad por codigo: pese a que config.py ya documentaba este caso
# exacto como ejemplo prohibido (conversion de cintas, tramo de precio por
# cantidad), el modelo repitio el mismo error con los mismos numeros (6 cintas
# VHS cobradas a 15€/cinta en vez de 12€/cinta del tramo 5-9) en una
# conversacion real. Como el precio tiene tramos (1-4: 15€, 5-9: 12€, 10+:
# 10€, Video8 fijo a 20€ sin tramos), se recalcula por codigo cuando no
# coincide con la cantidad real indicada en la propia respuesta.
_CINTAS_TIER_RE = re.compile(
    r"(?P<qty>\d+)\s*cintas?[^\n€]{0,60}?[×xX]\s*(?P<unit>\d+(?:[.,]\d+)?)\s*€\s*\+?\s*IVA/cinta\s*=\s*"
    r"(?P<amount>\d+(?:[.,]\d+)?)\s*€\s*(?P<tag>\(base\)|\(IVA incluido\))?",
    re.IGNORECASE,
)
_CINTAS_IVA_TOTAL_RE = re.compile(
    r"IVA\s*21%:\s*(?P<ivaamt>\d+(?:[.,]\d+)?)\s*€(?P<between>.{0,60}?)Total:\s*"
    r"(?P<total>\d+(?:[.,]\d+)?)\s*€\s*\(IVA incluido\)",
    re.IGNORECASE | re.DOTALL,
)


def _cintas_tier_unit_price(qty: int) -> int:
    if qty <= 4:
        return 15
    if qty <= 9:
        return 12
    return 10


def _fmt_eur(value: float) -> str:
    return f"{value:.2f}".replace(".", ",")


def _ensure_correct_tape_pricing_tier(text: str) -> str:
    """Corrige el tramo de precio de conversion de cintas si no coincide con la cantidad (ver nota arriba)."""
    match = _CINTAS_TIER_RE.search(text)
    if not match:
        return text
    qty = int(match.group("qty"))
    unit = float(match.group("unit").replace(",", "."))
    if unit == 20:
        return text  # Vídeo8 es precio fijo, no tiene tramos por cantidad.
    correct_unit = _cintas_tier_unit_price(qty)
    if unit == correct_unit:
        return text
    logger.warning(
        "Tramo de precio de cintas incorrecto detectado (%s cintas a %s€/cinta, correcto %s€/cinta) — corregido por codigo",
        qty, match.group("unit"), correct_unit,
    )
    base = qty * correct_unit
    total_with_iva = round(base * 1.21, 2)
    tag = (match.group("tag") or "").lower()
    if tag == "(base)":
        new_fragment = f"{qty} cintas × {correct_unit}€+IVA/cinta = {_fmt_eur(base)}€ (base)"
        text = text[:match.start()] + new_fragment + text[match.end():]
        iva_total_match = _CINTAS_IVA_TOTAL_RE.search(text, match.start())
        if iva_total_match:
            iva_amount = round(base * 0.21, 2)
            new_iva_total = (
                f"IVA 21%: {_fmt_eur(iva_amount)}€{iva_total_match.group('between')}"
                f"Total: {_fmt_eur(total_with_iva)}€ (IVA incluido)"
            )
            text = text[:iva_total_match.start()] + new_iva_total + text[iva_total_match.end():]
    else:
        new_fragment = f"{qty} cintas × {correct_unit}€+IVA/cinta = {_fmt_eur(total_with_iva)}€ (IVA incluido)"
        text = text[:match.start()] + new_fragment + text[match.end():]
    return text


# Red de seguridad por codigo: config.py ya documentaba este caso exacto como
# ejemplo prohibido (texto del flujo de ALQUILER filtrandose en un mensaje de
# conversion de cintas), y el modelo lo repitio en una conversacion real con
# las mismas frases ("al alquilar por 7 dias...", "las devoluciones solo se
# pueden hacer..."). Esas frases son exclusivas del flujo de alquiler y nunca
# tienen sentido en un mensaje que tambien habla de cintas, asi que se
# eliminan por codigo si aparecen juntas.
_CINTA_ALQUILER_BLEED_LINE_RES = (
    re.compile(r"^.*alquilar por 7[^\n]*$", re.IGNORECASE | re.MULTILINE),
    re.compile(r"^.*devoluciones solo se pueden hac[^\n]*$", re.IGNORECASE | re.MULTILINE),
)


def _strip_alquiler_boilerplate_from_cinta_messages(text: str) -> str:
    """Quita frases del flujo de ALQUILER filtradas por error en mensajes de CINTAS (ver nota arriba)."""
    if not re.search(r"cinta", text, re.IGNORECASE):
        return text
    cleaned = text
    stripped_any = False
    for pattern in _CINTA_ALQUILER_BLEED_LINE_RES:
        if pattern.search(cleaned):
            cleaned = pattern.sub("", cleaned)
            stripped_any = True
    if not stripped_any:
        return text
    logger.warning("Texto de ALQUILER filtrado en mensaje de CINTAS detectado — eliminado por codigo")
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup and shutdown events."""
    await db.init()
    logger.info("Database initialized")
    await sheets_svc.connect()
    logger.info(f"Webhook verify token: {settings.VERIFY_TOKEN}")
    yield
    await db.close()
    logger.info("Database closed")


app = FastAPI(title="WhatsApp Bot API", version="1.0.2", lifespan=lifespan)
app.state.limiter = limiter


@app.exception_handler(RateLimitExceeded)
async def rate_limit_handler(request: Request, exc: RateLimitExceeded):
    """Return 429 when IP rate limit is exceeded."""
    logger.warning(f"IP rate limit exceeded: {get_remote_address(request)}")
    return JSONResponse(
        status_code=429,
        content={"error": "Too many requests. Try again later."},
    )


@app.get("/")
async def health():
    """Health check endpoint."""
    return {"status": "ok", "service": "whatsapp-bot"}


@app.get("/webhook")
async def verify_webhook(
    hub_mode: str = Query(None, alias="hub.mode"),
    hub_verify_token: str = Query(None, alias="hub.verify_token"),
    hub_challenge: str = Query(None, alias="hub.challenge"),
):
    """
    Meta webhook verification.
    Meta sends a GET request with a challenge to verify your endpoint.
    """
    if hub_mode == "subscribe" and hub_verify_token == settings.VERIFY_TOKEN:
        logger.info("Webhook verified successfully")
        return Response(content=hub_challenge, media_type="text/plain")

    logger.warning(f"Webhook verification failed. Mode: {hub_mode}")
    raise HTTPException(status_code=403, detail="Verification failed")


@app.post("/webhook")
@limiter.limit("30/minute")
async def receive_message(request: Request):
    """
    Receive incoming WhatsApp messages from Meta.
    Must return 200 quickly to avoid Meta retrying.
    """
    body = await request.json()
    logger.info(f"Incoming webhook: {json.dumps(body, indent=2)}")

    try:
        # Extract message data from Meta's webhook format
        entry = body.get("entry", [])
        if not entry:
            return {"status": "no entry"}

        changes = entry[0].get("changes", [])
        if not changes:
            return {"status": "no changes"}

        value = changes[0].get("value", {})
        messages = value.get("messages", [])

        if not messages:
            # Could be a status update (delivered, read, etc.)
            logger.info("No messages in webhook (status update)")
            return {"status": "no messages"}

        message = messages[0]
        sender = message.get("from")  # Phone number of sender
        msg_type = message.get("type")
        message_id = message.get("id")

        # Ignore webhook retries of a message already processed (Meta reenvia
        # el evento si no recibe 200 a tiempo, p.ej. mientras la IA genera
        # respuesta). wamid es unico por mensaje.
        if message_id and _is_duplicate_event(f"wa:{message_id}"):
            logger.info(f"Duplicate WhatsApp webhook delivery ignored (id={message_id})")
            return {"status": "duplicate_ignored"}

        # Si el cliente manda una imagen/video/documento CON texto (caption),
        # WhatsApp lo entrega como message[msg_type]["caption"], no como
        # message["text"]["body"]. Antes se ignoraba por completo (el cliente
        # escribia su pregunta junto a la foto y el bot respondia "solo puedo
        # leer mensajes de texto" sin ver ni una palabra de lo que pregunto).
        # Si hay caption, se trata como mensaje de texto normal.
        caption = None
        if msg_type in ("image", "video", "document"):
            caption = (message.get(msg_type) or {}).get("caption")

        # Only handle text messages (or media with a caption) for now
        if msg_type != "text" and not caption:
            logger.info(f"Ignoring non-text message type: {msg_type}")
            if not _should_send_attachment_notice(sender):
                logger.info(f"Attachment notice suppressed for {sender} (cooldown)")
                return {"status": "non-text ignored (cooldown)"}
            if msg_type in ("image", "video"):
                response_text = "Por ahora no puedo ver imágenes, solo puedo leer mensajes de texto. 😊 ¿Podrías escribir tu consulta?"
            elif msg_type == "audio":
                response_text = "Por ahora no puedo escuchar audios, solo puedo leer mensajes de texto. 😊 ¿Podrías escribir tu consulta con palabras?"
            else:
                response_text = "Por ahora no puedo ver imágenes, solo puedo leer mensajes de texto. 😊 ¿Podrías describir tu consulta con palabras?"
            await whatsapp_svc.send_message(
                to=sender,
                text=response_text,
            )
            return {"status": "non-text ignored"}

        text = message["text"]["body"] if msg_type == "text" else caption
        logger.info(f"Message from {sender}: {text}")

        # Per-phone rate limiting
        recent = await db.count_recent_messages(sender, seconds=PHONE_RATE_WINDOW)
        if recent >= PHONE_RATE_LIMIT:
            logger.warning(f"Phone rate limit exceeded for {sender} ({recent} msgs in {PHONE_RATE_WINDOW}s)")
            await whatsapp_svc.send_message(
                to=sender,
                text="Estás enviando mensajes muy rápido. Por favor espera un momento antes de continuar.",
            )
            return {"status": "phone_rate_limited"}

        # Check conversation mode (bot or human)
        mode = await db.get_conversation_mode(sender)

        if mode == "human":
            # In human mode, just save the message (agent sees it in panel)
            await db.save_message(sender, "user", text)
            logger.info(f"Message saved for human agent (sender: {sender})")
            return {"status": "human mode"}

        # Bot mode: get conversation history for context
        history = await db.get_history(sender, limit=20)

        # Detect returning session (gap > 4 hours)
        last_msg_time_wa = await db.get_last_message_time(sender)
        now_utc_wa = datetime.now(timezone.utc)
        session_context_wa = None
        if last_msg_time_wa:
            gap_hours = (now_utc_wa - last_msg_time_wa).total_seconds() / 3600
            if gap_hours >= 4:
                session_context_wa = (
                    f"[SESIÓN RETOMADA]\n"
                    f"Han pasado aproximadamente {gap_hours:.0f} horas desde el último mensaje del cliente.\n"
                    f"Revisa el historial para identificar el tema de la última consulta y saluda en consecuencia."
                )
                logger.info(f"Returning session detected for {sender} (gap: {gap_hours:.1f}h)")

        # Evita responder dos/tres veces al mismo mensaje si llega un
        # reintento o disparo duplicado que el dedup por id no detectó.
        if _is_already_replied(sender, text):
            logger.info(f"Skipping duplicate reply trigger for {sender} (same message already answered recently)")
            return {"status": "duplicate_reply_skipped"}
        _mark_replied(sender, text)

        # Save user message
        await db.save_message(sender, "user", text)

        # Classify intent (cheap gpt-4o-mini call)
        intent = await classify_intent(
            client=openai_svc.client,
            user_message=text,
            history=history,
        )
        logger.info(f"Intent for {sender}: {intent}")
        logger.info(
            f"[PRICES] needs_prices={intent.needs_prices} | "
            f"PRICES_SHEET_ID_SET={bool(settings.GOOGLE_PRICES_SHEET_ID)}"
        )

        # Handoff to human agent if requested
        if intent.needs_human:
            if is_within_business_hours():
                await db.save_message(sender, "assistant", HANDOFF_MESSAGE)
                await whatsapp_svc.send_message(to=sender, text=HANDOFF_MESSAGE)
                await _handle_handoff(sender)
                return {"status": "handoff"}
            else:
                # Outside hours: show the notice only once. On subsequent messages
                # keep the bot active so it can continue helping in the customer's language.
                if not _outside_hours_already_sent(history):
                    msg = get_outside_hours_message()
                    await db.save_message(sender, "assistant", msg)
                    await whatsapp_svc.send_message(to=sender, text=msg)
                    logger.info(f"Handoff denied for {sender} — outside business hours; notice sent")
                    return {"status": "outside_hours"}
                logger.info(
                    f"Handoff denied for {sender} — outside business hours; "
                    "notice already sent, continuing with bot"
                )
                intent.needs_human = False

        # Fetch only what's needed based on classification
        extra_context_parts = []

        if caption:
            extra_context_parts.append(
                "[ADJUNTO RECIBIDO]\n"
                "El cliente envió una imagen/video junto con este texto. INSTRUCCIONES "
                "OBLIGATORIAS para tu respuesta: 1) responde normalmente a lo que escribió en "
                "el texto (síguelo como un mensaje de texto normal), Y 2) indica con amabilidad "
                "que todavía no puedes ver el contenido de imágenes/videos, así que si su "
                "consulta depende de algo que solo se ve ahí (ej: 'esta pieza', 'este fallo', "
                "'aquí tienes'), que lo describa también con palabras. Ambas partes van SIEMPRE "
                "juntas en la misma respuesta, nunca solo una de las dos."
            )

        if session_context_wa:
            extra_context_parts.append(session_context_wa)

        needs_repair = intent.needs_repair_lookup or _looks_like_resguardo(text)
        if needs_repair:
            repair_ctx = await _repair_lookup(sender, text)
            if repair_ctx:
                extra_context_parts.append(repair_ctx)

        if intent.needs_prices:
            try:
                prices = await sheets_svc.get_all_prices()
                if prices:
                    extra_context_parts.append(sheets_svc.format_prices_for_prompt(prices))
            except Exception as e:
                logger.error(f"Error fetching prices: {e}", exc_info=True)

        if intent.needs_rental_lookup:
            try:
                equipos = await kelatos_svc.get_available_equipos()
                extra_context_parts.append(sheets_svc.format_equipos_for_prompt(equipos))
            except KelatosApiUnavailable as e:
                logger.error(f"Kelatos API no disponible al buscar equipos de alquiler: {e}")
                extra_context_parts.append(
                    "[EQUIPOS DISPONIBLES PARA ALQUILER]\n"
                    "ERROR TECNICO: el sistema de consulta de equipos no esta disponible ahora mismo. "
                    "Esto NO significa que no haya stock disponible.\n"
                    "INSTRUCCIONES: Discúlpate con el cliente, indica que el sistema de consulta está "
                    "teniendo un problema técnico temporal y pídele que lo intente de nuevo en unos "
                    "minutos, u ofrece transferirlo con un compañero. NUNCA digas que no hay equipos "
                    "disponibles ni que el stock está vacío."
                )
            except Exception as e:
                logger.error(f"Error fetching rental equipment: {e}", exc_info=True)

        if intent.needs_charger_lookup:
            try:
                cargadores = await kelatos_svc.get_cargadores_disponibles()
                extra_context_parts.append(sheets_svc.format_cargadores_for_prompt(cargadores))
            except KelatosApiUnavailable as e:
                logger.error(f"Kelatos API no disponible al buscar cargadores: {e}")
                extra_context_parts.append(
                    "[CARGADORES DISPONIBLES - DON CARGADOR]\n"
                    "ERROR TECNICO: el sistema de consulta de cargadores no esta disponible ahora mismo. "
                    "Esto NO significa que no tengamos ese cargador.\n"
                    "INSTRUCCIONES: Discúlpate con el cliente, indica que el sistema de consulta está "
                    "teniendo un problema técnico temporal, y pídele que lo intente de nuevo en unos "
                    "minutos o que envíe la marca y modelo del cargador a soporte@kelatos.com para "
                    "confirmarle disponibilidad y precio manualmente. NUNCA digas que no tenemos ese "
                    "cargador ni que no hay información de stock, como si el catálogo estuviera vacío."
                )
            except Exception as e:
                logger.error(f"Error fetching cargadores: {e}", exc_info=True)

        if not intent.wants_appointment and _is_in_appointment_flow(history):
            intent.wants_appointment = True
            logger.info("Forced wants_appointment=True (active appointment flow detected in history)")

        if intent.wants_appointment:
            extra_context_parts.append(calendar_svc.get_appointment_context())

        extra_context = "\n\n".join(extra_context_parts) if extra_context_parts else None

        # Load brand-specific FAQ if classified
        brand_faq = None
        if intent.brand:
            brand_faq = load_brand_faq(intent.brand)

        # Intercept: aceptación/rechazo de presupuesto — respuesta fija, sin LLM
        if _is_budget_decision(text, history):
            ai_response = BUDGET_DECISION_RESPONSE
            logger.info("Budget decision intercepted (WhatsApp), returning fixed response.")
        else:
        # Generate AI response
            ai_response = await openai_svc.generate_response(
                user_message=text,
                history=history,
                extra_context=extra_context,
                brand_faq=brand_faq,
            )
        logger.info("RAW AI RESPONSE (WhatsApp):\n%s", ai_response)
        ai_response = _ensure_warranty_disclaimer(ai_response)
        ai_response = _ensure_conditional_diagnostic_line(ai_response)
        ai_response = _ensure_no_false_xbox_exclusion(ai_response)
        ai_response = _ensure_correct_tape_pricing_tier(ai_response)
        ai_response = _strip_alquiler_boilerplate_from_cinta_messages(ai_response)

        # Check if AI wants to transfer to agent (product purchase)
        if "TRANSFERIR_AGENTE" in ai_response:
            if is_within_business_hours():
                clean_response = ai_response.replace("TRANSFERIR_AGENTE", "").strip()
                full_msg = f"{clean_response}\n\n{HANDOFF_MESSAGE}" if clean_response else HANDOFF_MESSAGE
                await db.save_message(sender, "assistant", full_msg)
                await whatsapp_svc.send_message(to=sender, text=full_msg)
                await _handle_handoff(sender)
            else:
                # Outside hours: keep whatever the model already answered, append closing note
                clean_response = ai_response.replace("TRANSFERIR_AGENTE", "").strip()
                closing = "" if _outside_hours_already_sent(history) else get_outside_hours_message()
                full_msg = f"{clean_response}\n\n{closing}".strip() if closing else clean_response
                await db.save_message(sender, "assistant", full_msg)
                await whatsapp_svc.send_message(to=sender, text=full_msg)
            return {"status": "handoff"}

        # Check if AI confirmed an appointment or pickup
        clean_response, created_event = await process_ai_calendar_command(
            calendar_service=calendar_svc,
            ai_response=ai_response,
            attendee_phone=sender,
            history=history,
        )
        logger.info("CLEAN RESPONSE (WhatsApp):\n%s", clean_response)
        logger.info("CREATED EVENT (WhatsApp): %s", created_event)

        # Save bot response
        await db.save_message(sender, "assistant", clean_response)

        # Send response via WhatsApp
        await whatsapp_svc.send_message(to=sender, text=clean_response)

        logger.info(f"Response sent to {sender}: {clean_response[:100]}...")
        return {"status": "ok"}

    except Exception as e:
        logger.error(f"Error processing message: {e}", exc_info=True)
        return {"status": "error"}


HANDOFF_MESSAGE = (
    "🔄 Te transfiero con un compañero del *equipo técnico*. "
    "En breve te atenderán."
)

# Spanish holidays 2026 (update yearly)
HOLIDAYS_2026 = {
    # Nacionales
    "01-01", "01-06", "04-02", "04-03", "05-01",
    "08-15", "10-12", "11-02", "12-07", "12-08", "12-25",
    # Madrid
    "05-02", "05-15", "11-09",
}

WEEKDAY_NAMES = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]


def _get_madrid_now() -> datetime:
    return datetime.now(ZoneInfo("Europe/Madrid"))


def is_within_business_hours() -> bool:
    """Check if current time is within L-V 9:30-18:00 Madrid time, excluding holidays."""
    now = _get_madrid_now()
    if now.weekday() >= 5:
        return False
    if now.strftime("%m-%d") in HOLIDAYS_2026:
        return False
    current_time = now.hour * 60 + now.minute
    return 9 * 60 + 30 <= current_time < 18 * 60


def get_outside_hours_message() -> str:
    """Build message with the next business day/time."""
    now = _get_madrid_now()
    current_time = now.hour * 60 + now.minute

    from datetime import timedelta

    # Find next business day/time
    if now.weekday() < 5 and now.strftime("%m-%d") not in HOLIDAYS_2026 and current_time < 9 * 60 + 30:
        when = "hoy dentro de nuestro horario de atención"
        next_day_is_monday = False
    else:
        next_day = now + timedelta(days=1)
        for _ in range(7):
            if next_day.weekday() < 5 and next_day.strftime("%m-%d") not in HOLIDAYS_2026:
                break
            next_day += timedelta(days=1)

        diff_days = (next_day.date() - now.date()).days
        if diff_days == 1:
            when = "mañana dentro de nuestro horario de atención"
        else:
            day_name = WEEKDAY_NAMES[next_day.weekday()]
            when = f"el *{day_name}* dentro de nuestro horario de atención"

        # Pedir contacto si el siguiente día laborable es lunes (viernes noche, sábado o domingo).
        # WhatsApp solo permite responder dentro de las 24h del último mensaje del cliente,
        # por lo que si escribe el fin de semana, para el lunes puede haber vencido esa ventana.
        next_day_is_monday = next_day.weekday() == 0
    if next_day_is_monday:
        contact_line = (
            "\n\nComo el local está cerrado hasta el lunes y WhatsApp solo permite responder "
            "dentro de las 24h, te recomiendo que vuelvas a escribir el lunes por la mañana "
            "o déjame tu *nombre* y *número de contacto* para llamarte en cuanto abramos. 😊"
        )
    else:
        contact_line = "\n\nMientras tanto, puedo seguir ayudándote con cualquier consulta. 😊"

    return (
        f"🕐 En este momento estamos fuera de horario. Un compañero te atenderá "
        f"{when}.{contact_line}"
    )


def _outside_hours_already_sent(history) -> bool:
    """Return True when the outside-hours notice is already in recent history."""
    marker = "En este momento estamos fuera de horario."
    for item in history or []:
        role = item.get("role") if isinstance(item, dict) else getattr(item, "role", None)
        content = item.get("content", "") if isinstance(item, dict) else getattr(item, "content", "")
        if role == "assistant" and marker in (content or ""):
            return True
    return False


async def _handle_handoff(sender_key: str, conversation_id: int | None = None):
    """
    Transfer the conversation to a human agent.
    - If conversation_id is provided (Chatwoot webhook), use it directly.
    - Otherwise (WhatsApp webhook), search Chatwoot by phone.
    Sets mode to 'human' so the bot stops responding.
    """
    # Find conversation_id if not provided
    if conversation_id is None:
        conversation_id = await chatwoot_svc.find_conversation_by_phone(sender_key)

    # Toggle conversation to open in Chatwoot so agent sees it
    if conversation_id:
        try:
            await chatwoot_svc.handoff_to_agent(conversation_id)
        except Exception as e:
            logger.error(f"Failed to handoff conversation {conversation_id}: {e}", exc_info=True)

        # Auto-assign to handoff agent (round-robin: Iván/Daniela)
        try:
            assigned = await chatwoot_svc.assign_handoff_agent(conversation_id)
            if assigned:
                logger.info(f"Handoff agent {assigned} auto-assigned to conversation {conversation_id}")
        except Exception as e:
            logger.error(f"Failed to auto-assign agent for conversation {conversation_id}: {e}", exc_info=True)

    # Set mode to human so bot stops responding
    await db.set_conversation_mode(sender_key, "human")
    logger.info(f"Handoff complete for {sender_key} (conversation: {conversation_id})")


# ── Repair lookup helper ──────────────────────────────────────────────

_RESGUARDO_RE = re.compile(r"\b(\d{4,6})\b")


def _looks_like_resguardo(message: str) -> bool:
    """Red de seguridad por codigo: el clasificador a veces no marca
    needs_repair_lookup cuando el cliente manda solo el numero ("19369",
    "y este 19369") y entonces el modelo copia del historial un "No se
    encontro ningun resguardo" sin haber buscado. Fuerza la busqueda si hay
    un numero de 4-6 digitos y el mensaje es corto o menciona el resguardo
    (no en mensajes largos: "macbook pro 2010 ..." no es un resguardo)."""
    if not _RESGUARDO_RE.search(message):
        return False
    return "resguardo" in message.lower() or len(message.split()) <= 6


async def _repair_lookup(phone: str, message: str) -> str | None:
    """Try to find repair data for the user.

    Prioridad:
    1. Si el mensaje contiene un numero de resguardo (4-6 digitos), buscar
       por ese resguardo sin validar el telefono. Es el flujo principal:
       el cliente da su resguardo y el bot le dice el estado.
    2. Si no hay resguardo en el mensaje, intentar buscar por el telefono
       del remitente por si coincide (atajo opcional).
    3. Si no hay nada, pedir amablemente el resguardo.
    """
    # Step 1: resguardo directly in message → lookup without phone check
    match = _RESGUARDO_RE.search(message)
    if match:
        resguardo = match.group(1)
        try:
            repair = await kelatos_svc.get_repair_by_resguardo(resguardo)
            if repair:
                logger.info(f"Found repair by resguardo {resguardo}")
                return sheets_svc.format_repairs_for_prompt([repair])
            else:
                logger.info(f"Resguardo {resguardo} not found")
                return (
                    "[RESULTADO BUSQUEDA RESGUARDO]\n"
                    f"No se encontro ningun resguardo con el numero {resguardo}. NO EXISTE NINGUN DATO "
                    "de equipo, marca, modelo ni estado para este numero.\n"
                    "INSTRUCCIONES: Informa al cliente amablemente que no se encuentra "
                    "ese numero de resguardo y pidele que lo revise y lo vuelva a enviar con "
                    "este texto, en dos parrafos:\n"
                    "📋 Por favor, compruebe el número de resguardo que le entregamos al dejar su "
                    "equipo en nuestra tienda y envíenoslo nuevamente.\n\n"
                    "🔎 El número de resguardo debe tener un formato similar a este ejemplo: 19420\n"
                    "(Uso interno, NO lo copies en la respuesta: solo si en un mensaje POSTERIOR el "
                    "cliente insiste en que el numero es correcto, ofrece transferirlo con un compañero.) "
                    "PROHIBIDO ABSOLUTO: NO inventes ni menciones ningun estado de reparacion "
                    "(Reparado, En Reparacion, Pendiente, etc.) ni ningun equipo/marca/modelo para "
                    f"este resguardo {resguardo} bajo ninguna circunstancia — no existe ese dato."
                )
        except KelatosApiUnavailable as e:
            logger.error(f"Kelatos API no disponible al buscar resguardo {resguardo}: {e}")
            return (
                "[RESULTADO BUSQUEDA RESGUARDO]\n"
                "ERROR TECNICO: el sistema de consulta de reparaciones no esta disponible ahora mismo. "
                "Esto NO significa que el resguardo sea invalido.\n"
                "INSTRUCCIONES: Discúlpate con el cliente, indica que el sistema de consulta está teniendo "
                "un problema técnico temporal y ofrece transferirlo con un compañero para que revise su "
                "reparación manualmente. NUNCA digas que el número de resguardo está mal o no se encuentra."
            )
        except Exception as e:
            logger.error(f"Error fetching resguardo {resguardo}: {e}", exc_info=True)
            return (
                "[RESULTADO BUSQUEDA RESGUARDO]\n"
                "ERROR TECNICO: ocurrio un error inesperado al consultar el sistema de reparaciones. "
                "Esto NO significa que el resguardo sea invalido.\n"
                "INSTRUCCIONES: Discúlpate con el cliente, indica que el sistema de consulta está teniendo "
                "un problema técnico temporal y ofrece transferirlo con un compañero para que revise su "
                f"reparación manualmente. NUNCA digas que el número de resguardo {resguardo} está mal o no "
                "se encuentra, y NUNCA le pidas que lo vuelva a enviar como si no lo hubiera dado."
            )

    # Step 2: try by sender phone as a shortcut (in case registered from same number)
    try:
        repairs = await kelatos_svc.get_repairs_by_phone(phone)
        if repairs:
            logger.info(f"Found {len(repairs)} repairs by phone for {phone}")
            return sheets_svc.format_repairs_for_prompt(repairs)
    except KelatosApiUnavailable as e:
        logger.error(f"Kelatos API no disponible al buscar por telefono: {e}")
        return (
            "[RESULTADO BUSQUEDA REPARACIONES]\n"
            "ERROR TECNICO: el sistema de consulta de reparaciones no esta disponible ahora mismo.\n"
            "INSTRUCCIONES: Discúlpate con el cliente, indica que el sistema de consulta está teniendo "
            "un problema técnico temporal y pídele su número de resguardo para intentar la búsqueda "
            "directa, u ofrece transferirlo con un compañero."
        )
    except Exception as e:
        logger.error(f"Error fetching repairs by phone: {e}", exc_info=True)

    # Step 3: nothing found → ask for resguardo
    return (
        "[RESULTADO BUSQUEDA REPARACIONES]\n"
        "No se encontraron reparaciones para este cliente.\n"
        "INSTRUCCIONES: Pide al cliente su numero de resguardo usando EXACTAMENTE este "
        "texto, en dos parrafos:\n"
        "📋 Por favor, compruebe el número de resguardo que le entregamos al dejar su "
        "equipo en nuestra tienda y envíenoslo.\n\n"
        "🔎 El número de resguardo debe tener un formato similar a este ejemplo: 19420"
    )


# ── Chatwoot Agent Bot webhook ──────────────────────────────────────────


@app.post("/chatwoot/webhook")
@limiter.limit("30/minute")
async def chatwoot_webhook(request: Request):
    """
    Receive incoming events from Chatwoot Agent Bot.
    Chatwoot sends message_created events when a customer writes.
    """
    body = await request.json()
    logger.info(f"Chatwoot webhook: {json.dumps(body, indent=2)}")

    try:
        event = body.get("event")
        message_type = body.get("message_type")

        # Handle conversation resolved → restore bot mode
        if event == "conversation_status_changed":
            status = body.get("status")
            if status == "resolved":
                conversation = body.get("id") or body.get("conversation", {}).get("id")
                if conversation:
                    sender_key = f"chatwoot_{conversation}"
                    await db.set_conversation_mode(sender_key, "bot")
                    logger.info(f"Conversation {conversation} resolved — bot mode restored")

                    # Also restore by phone if available
                    contact_inbox = body.get("contact_inbox", {})
                    source_id = contact_inbox.get("source_id")
                    if source_id:
                        await db.set_conversation_mode(source_id, "bot")
                        logger.info(f"Bot mode restored for phone {source_id}")

                return {"status": "bot_restored"}
            return {"status": "ignored"}

        # Handle agent assigned/unassigned → toggle human/bot mode
        if event == "conversation_updated":
            # changed_attributes is an array of dicts, merge into one
            changed_list = body.get("changed_attributes", [])
            changed = {}
            for item in changed_list:
                changed.update(item)

            if "assignee_id" in changed:
                assignee = changed["assignee_id"]
                current = assignee.get("current_value")
                previous = assignee.get("previous_value")
                conversation_id = body.get("id")

                if conversation_id:
                    sender_key = f"chatwoot_{conversation_id}"
                    contact_inbox = body.get("contact_inbox", {})
                    source_id = contact_inbox.get("source_id")

                    if current and not previous:
                        # Agent assigned → human mode
                        await db.set_conversation_mode(sender_key, "human")
                        if source_id:
                            await db.set_conversation_mode(source_id, "human")
                        logger.info(f"Agent {current} assigned to conversation {conversation_id} — human mode")
                        return {"status": "agent_assigned"}

                    elif not current and previous:
                        # Agent unassigned → restore bot mode
                        await db.set_conversation_mode(sender_key, "bot")
                        if source_id:
                            await db.set_conversation_mode(source_id, "bot")
                        logger.info(f"Agent unassigned from conversation {conversation_id} — bot mode restored")
                        return {"status": "agent_unassigned"}

            return {"status": "ignored"}

        # Only process incoming messages (from the customer)
        if event != "message_created" or message_type != "incoming":
            # Agent sent a message → activate human mode so bot doesn't interfere
            # But ignore messages from the bot itself (sender type "agent_bot")
            if event == "message_created" and message_type == "outgoing":
                sender_info = body.get("sender", {})
                sender_type = sender_info.get("type", "")
                if sender_type == "agent_bot":
                    logger.info(f"Ignoring bot's own outgoing message")
                    return {"status": "bot_echo_ignored"}

                conversation = body.get("conversation", {})
                conv_id = conversation.get("id")
                if conv_id:
                    # Si el mensaje saliente pertenece a la encuesta de
                    # satisfacción (por etiqueta o por nombre de plantilla),
                    # el bot no debe activar human mode: ese mensaje lo envía
                    # n8n y no implica que un agente humano haya tomado la
                    # conversación.
                    outgoing_labels = [
                        l.lower()
                        for l in conversation.get("labels", [])
                    ]
                    template_name = (
                        body.get("additional_attributes", {})
                        .get("template_params", {})
                        .get("name", "")
                        or ""
                    )
                    if (
                        SURVEY_LABEL in outgoing_labels
                        or template_name == "encuesta_satisfaccion_servicio_v2"
                    ):
                        logger.info(
                            f"event=survey_outgoing_ignored "
                            f"conversation_id={conv_id} "
                            f"template_name={template_name or 'none'}"
                        )
                        return {"status": "survey_outgoing_ignored"}

                    sender_key = f"chatwoot_{conv_id}"
                    await db.set_conversation_mode(sender_key, "human")

                    # Also set by phone so WhatsApp webhook respects it
                    contact_inbox = conversation.get("contact_inbox", {})
                    source_id = contact_inbox.get("source_id")
                    if source_id:
                        await db.set_conversation_mode(source_id, "human")

                    logger.info(f"Agent message detected — human mode set for conversation {conv_id}")
                    return {"status": "agent_mode"}

            logger.info(f"Ignoring Chatwoot event: {event}, type: {message_type}")
            return {"status": "ignored"}

        # Ignore webhook retries of a message already processed (Chatwoot
        # reenvia el evento si no recibe 200 a tiempo, p.ej. mientras la IA
        # genera respuesta). El "id" de un evento message_created es el id
        # del mensaje, unico por evento.
        event_id = body.get("id")
        if event_id is not None and _is_duplicate_event(f"cw:{event_id}"):
            logger.info(f"Duplicate Chatwoot webhook delivery ignored (id={event_id})")
            return {"status": "duplicate_ignored"}

        # Extract data from Chatwoot payload
        # Chatwoot envía "content": null (no ausente) en mensajes de solo
        # adjunto (imagen/audio/video sin texto). Usar "or" en vez de
        # .get(..., "") para que null tambien caiga a cadena vacia y no
        # rompa el .strip() de mas abajo con un mensaje sin respuesta.
        content = body.get("content") or ""
        conversation = body.get("conversation", {})
        conversation_id = conversation.get("id")
        sender = body.get("sender", {})
        contact_id = sender.get("id")

        if not conversation_id:
            logger.warning("Missing conversation_id in Chatwoot webhook")
            return {"status": "missing data"}

        # Survey response exclusion: si el texto es exactamente una de las
        # respuestas de la encuesta de satisfacción y la conversación está
        # marcada por n8n como pendiente de esa encuesta, el bot debe
        # ignorar el mensaje para que no compitan ambos sistemas por
        # responder al cliente. Se comprueba antes de cualquier otro
        # procesamiento (prompt, LLM, guardado de historial, etc.) y solo
        # consulta las etiquetas de Chatwoot cuando el texto coincide
        # exactamente, para no añadir overhead al resto de mensajes.
        normalized_text = content.strip().lower()
        if normalized_text in SURVEY_RESPONSES:
            # Chatwoot incluye las etiquetas actuales en el propio payload del
            # webhook (conversation.labels). Si están presentes se usan
            # directamente para evitar la llamada HTTP. Solo si el payload no
            # incluye etiquetas se hace la consulta como fallback.
            payload_labels = [l.lower() for l in conversation.get("labels", [])]
            if payload_labels:
                if SURVEY_LABEL in payload_labels:
                    log_response = normalized_text.replace(" ", "_")
                    logger.info(
                        f"event=survey_response_ignored conversation_id={conversation_id} "
                        f"survey_response={log_response} reason=pending_survey_label"
                    )
                    return {
                        "status": "survey_response_ignored",
                        "conversation_id": conversation_id,
                        "survey_response": normalized_text,
                    }
                # El payload tiene etiquetas pero ninguna es la de encuesta →
                # procesamiento normal, sin llamada HTTP adicional.
            else:
                # El payload no incluye etiquetas — usar HTTP como fallback.
                try:
                    labels = await chatwoot_svc.get_conversation_labels(conversation_id)
                    if SURVEY_LABEL in labels:
                        log_response = normalized_text.replace(" ", "_")
                        logger.info(
                            f"event=survey_response_ignored conversation_id={conversation_id} "
                            f"survey_response={log_response} reason=pending_survey_label"
                        )
                        return {
                            "status": "survey_response_ignored",
                            "conversation_id": conversation_id,
                            "survey_response": normalized_text,
                        }
                except Exception:
                    log_response = normalized_text.replace(" ", "_")
                    logger.exception(
                        f"event=survey_label_check_failed conversation_id={conversation_id} "
                        f"survey_response={log_response}"
                    )
                    # Fail-open: la consulta de etiquetas falló, se continúa
                    # con el procesamiento normal del bot para no dejar al
                    # cliente sin respuesta.

        # Detect attachments (images, audio, video, files) with no caption text,
        # or empty content. Si el cliente manda una foto CON texto (caption),
        # Chatwoot lo entrega igualmente en "content" — antes se ignoraba ese
        # texto por completo solo porque tambien venia un adjunto.
        attachments = body.get("attachments", [])
        if not content:
            file_type = None
            if attachments:
                file_type = attachments[0].get("file_type", "file")
                logger.info(f"Received {file_type} attachment with no caption in conversation {conversation_id}")
            else:
                logger.info(f"Empty content in conversation {conversation_id}")
            if _should_send_attachment_notice(f"chatwoot_{conversation_id}"):
                if file_type == "audio":
                    notice_text = "Por ahora no puedo escuchar audios, solo puedo leer mensajes de texto. 😊 ¿Podrías escribir tu consulta con palabras?"
                elif file_type in ("image", "video"):
                    notice_text = "Por ahora no puedo ver imágenes, solo puedo leer mensajes de texto. 😊 ¿Podrías escribir tu consulta?"
                else:
                    notice_text = "Por ahora no puedo ver imágenes, solo puedo leer mensajes de texto. 😊 ¿Podrías describir tu consulta con palabras?"
                await chatwoot_svc.send_message(
                    conversation_id,
                    notice_text,
                )
            else:
                logger.info(f"Attachment notice suppressed for conversation {conversation_id} (cooldown)")
            return {"status": "non-text ignored"}

        # Ignore non-text content_type
        content_type = body.get("content_type", "text")
        if content_type != "text":
            logger.info(f"Ignoring non-text content_type: {content_type}")
            if _should_send_attachment_notice(f"chatwoot_{conversation_id}"):
                await chatwoot_svc.send_message(
                    conversation_id,
                    "Por ahora no puedo ver imágenes, solo puedo leer mensajes de texto. 😊 ¿Podrías describir tu consulta con palabras?",
                )
            else:
                logger.info(f"Attachment notice suppressed for conversation {conversation_id} (cooldown)")
            return {"status": "non-text ignored"}

        # Get the customer's phone number for repair lookups
        # First try source_id from contact_inbox (WhatsApp number)
        phone = None
        contact_inbox = conversation.get("contact_inbox", {})
        source_id = contact_inbox.get("source_id")
        if source_id:
            phone = source_id
            logger.info(f"Phone from source_id: {phone}")

        # Fallback: fetch phone from Chatwoot Contacts API
        if not phone and contact_id:
            phone = await chatwoot_svc.get_contact_phone(contact_id)
            logger.info(f"Phone from Contacts API: {phone}")

        # Use conversation_id as the "sender" key for mode/rate tracking
        sender_key = f"chatwoot_{conversation_id}"
        # Use phone as history key when available so context persists across
        # new conversations (new conversation_id) from the same client.
        history_key = phone if phone else sender_key

        # Per-phone rate limiting
        recent = await db.count_recent_messages(sender_key, seconds=PHONE_RATE_WINDOW)
        if recent >= PHONE_RATE_LIMIT:
            logger.warning(f"Rate limit exceeded for conversation {conversation_id} ({recent} msgs in {PHONE_RATE_WINDOW}s)")
            await chatwoot_svc.send_message(
                conversation_id,
                "Estás enviando mensajes muy rápido. Por favor espera un momento antes de continuar.",
            )
            return {"status": "phone_rate_limited"}

        # Check conversation mode (bot or human)
        mode = await db.get_conversation_mode(sender_key)

        if mode == "human":
            await db.save_message(history_key, "user", content)
            logger.info(f"Message saved for human agent (conversation: {conversation_id})")
            return {"status": "human mode"}

        # Get conversation history
        history = await db.get_history(history_key, limit=20)

        # Si la conversacion es nueva (sin historial) o lleva mas de
        # ESPOCRM_NEW_LEAD_AFTER_SECONDS inactiva, programar un volcado
        # diferido de la conversacion completa hacia EspoCRM.
        last_msg_time = await db.get_last_message_time(history_key)
        now_utc = datetime.now(timezone.utc)
        gap = (now_utc - last_msg_time).total_seconds() if last_msg_time else None
        is_new_session = last_msg_time is None or (
            gap is not None and gap > settings.ESPOCRM_NEW_LEAD_AFTER_SECONDS
        )
        logger.info(
            f"EspoCRM check for {sender_key}: last_msg={last_msg_time}, "
            f"gap={gap}s, threshold={settings.ESPOCRM_NEW_LEAD_AFTER_SECONDS}s, "
            f"is_new_session={is_new_session}"
        )
        if is_new_session:
            sender_name = sender.get("name", "")
            sender_email = sender.get("email", "")
            if not phone:
                phone = sender.get("phone_number", "")
            lead_label = sender_name or phone or f"Conversación {conversation_id}"
            try:
                espocrm_svc.schedule_lead_from_conversation(
                    db=db,
                    sender_key=history_key,
                    lead_label=lead_label,
                    contact_name=sender_name,
                    phone=phone or "",
                    email=sender_email,
                    session_started_at=now_utc,
                )
            except Exception as e:
                logger.error(f"Error scheduling EspoCRM lead: {e}", exc_info=True)

        # Evita responder dos/tres veces al mismo mensaje si llega un
        # reintento o disparo duplicado que el dedup por id no detectó.
        if _is_already_replied(sender_key, content):
            logger.info(f"Skipping duplicate reply trigger for conversation {conversation_id} (same message already answered recently)")
            return {"status": "duplicate_reply_skipped"}
        _mark_replied(sender_key, content)

        # Save user message
        await db.save_message(history_key, "user", content)

        # Classify intent (cheap gpt-4o-mini call)
        intent = await classify_intent(
            client=openai_svc.client,
            user_message=content,
            history=history,
        )
        logger.info(f"Intent for conversation {conversation_id}: {intent}")
        logger.info(
            f"[PRICES] needs_prices={intent.needs_prices} | "
            f"PRICES_SHEET_ID_SET={bool(settings.GOOGLE_PRICES_SHEET_ID)}"
        )

        # Handoff to human agent if requested
        if intent.needs_human:
            if is_within_business_hours():
                await db.save_message(history_key, "assistant", HANDOFF_MESSAGE)
                await chatwoot_svc.send_message(conversation_id, HANDOFF_MESSAGE)
                await _handle_handoff(sender_key, conversation_id=conversation_id)
                return {"status": "handoff"}
            else:
                # Outside hours: show the notice only once. On subsequent messages
                # keep the bot active so it can continue helping in the customer's language.
                if not _outside_hours_already_sent(history):
                    msg = get_outside_hours_message()
                    await db.save_message(history_key, "assistant", msg)
                    await chatwoot_svc.send_message(conversation_id, msg)
                    logger.info(
                        f"Handoff denied for conversation {conversation_id} — "
                        "outside business hours; notice sent"
                    )
                    return {"status": "outside_hours"}
                logger.info(
                    f"Handoff denied for conversation {conversation_id} — "
                    "outside business hours; notice already sent, continuing with bot"
                )
                intent.needs_human = False

        # Fetch only what's needed based on classification
        extra_context_parts = []

        if attachments and content:
            extra_context_parts.append(
                "[ADJUNTO RECIBIDO]\n"
                "El cliente envió una imagen/video/archivo junto con este texto. INSTRUCCIONES "
                "OBLIGATORIAS para tu respuesta: 1) responde normalmente a lo que escribió en "
                "el texto (síguelo como un mensaje de texto normal), Y 2) indica con amabilidad "
                "que todavía no puedes ver el contenido de imágenes/videos/archivos, así que si "
                "su consulta depende de algo que solo se ve ahí (ej: 'esta pieza', 'este fallo', "
                "'aquí tienes'), que lo describa también con palabras. Ambas partes van SIEMPRE "
                "juntas en la misma respuesta, nunca solo una de las dos."
            )

        # Detect returning session (gap > 4 hours)
        if last_msg_time and gap is not None and gap >= 4 * 3600:
            gap_hours = gap / 3600
            extra_context_parts.append(
                f"[SESIÓN RETOMADA]\n"
                f"Han pasado aproximadamente {gap_hours:.0f} horas desde el último mensaje del cliente.\n"
                f"Revisa el historial para identificar el tema de la última consulta y saluda en consecuencia."
            )
            logger.info(f"Returning session detected for {sender_key} (gap: {gap_hours:.1f}h)")

        needs_repair = intent.needs_repair_lookup or _looks_like_resguardo(content)
        if needs_repair:
            repair_ctx = await _repair_lookup(phone or "", content)
            if repair_ctx:
                extra_context_parts.append(repair_ctx)

        if intent.needs_prices:
            try:
                prices = await sheets_svc.get_all_prices()
                if prices:
                    extra_context_parts.append(sheets_svc.format_prices_for_prompt(prices))
            except Exception as e:
                logger.error(f"Error fetching prices: {e}", exc_info=True)

        if intent.needs_rental_lookup:
            try:
                equipos = await kelatos_svc.get_available_equipos()
                extra_context_parts.append(sheets_svc.format_equipos_for_prompt(equipos))
            except KelatosApiUnavailable as e:
                logger.error(f"Kelatos API no disponible al buscar equipos de alquiler: {e}")
                extra_context_parts.append(
                    "[EQUIPOS DISPONIBLES PARA ALQUILER]\n"
                    "ERROR TECNICO: el sistema de consulta de equipos no esta disponible ahora mismo. "
                    "Esto NO significa que no haya stock disponible.\n"
                    "INSTRUCCIONES: Discúlpate con el cliente, indica que el sistema de consulta está "
                    "teniendo un problema técnico temporal y pídele que lo intente de nuevo en unos "
                    "minutos, u ofrece transferirlo con un compañero. NUNCA digas que no hay equipos "
                    "disponibles ni que el stock está vacío."
                )
            except Exception as e:
                logger.error(f"Error fetching rental equipment: {e}", exc_info=True)

        if intent.needs_charger_lookup:
            try:
                cargadores = await kelatos_svc.get_cargadores_disponibles()
                extra_context_parts.append(sheets_svc.format_cargadores_for_prompt(cargadores))
            except KelatosApiUnavailable as e:
                logger.error(f"Kelatos API no disponible al buscar cargadores: {e}")
                extra_context_parts.append(
                    "[CARGADORES DISPONIBLES - DON CARGADOR]\n"
                    "ERROR TECNICO: el sistema de consulta de cargadores no esta disponible ahora mismo. "
                    "Esto NO significa que no tengamos ese cargador.\n"
                    "INSTRUCCIONES: Discúlpate con el cliente, indica que el sistema de consulta está "
                    "teniendo un problema técnico temporal, y pídele que lo intente de nuevo en unos "
                    "minutos o que envíe la marca y modelo del cargador a soporte@kelatos.com para "
                    "confirmarle disponibilidad y precio manualmente. NUNCA digas que no tenemos ese "
                    "cargador ni que no hay información de stock, como si el catálogo estuviera vacío."
                )
            except Exception as e:
                logger.error(f"Error fetching cargadores: {e}", exc_info=True)

        if not intent.wants_appointment and _is_in_appointment_flow(history):
            intent.wants_appointment = True
            logger.info("Forced wants_appointment=True (active appointment flow detected in history)")

        if intent.wants_appointment:
            extra_context_parts.append(calendar_svc.get_appointment_context())

        extra_context = "\n\n".join(extra_context_parts) if extra_context_parts else None

        # Load brand-specific FAQ if classified
        brand_faq = None
        if intent.brand:
            brand_faq = load_brand_faq(intent.brand)

        # Intercept: aceptación/rechazo de presupuesto — respuesta fija, sin LLM
        if _is_budget_decision(content, history):
            ai_response = BUDGET_DECISION_RESPONSE
            logger.info("Budget decision intercepted (Chatwoot), returning fixed response.")
        else:
        # Generate AI response
            ai_response = await openai_svc.generate_response(
                user_message=content,
                history=history,
                extra_context=extra_context,
                brand_faq=brand_faq,
            )
        logger.info("RAW AI RESPONSE (Chatwoot):\n%s", ai_response)
        ai_response = _ensure_warranty_disclaimer(ai_response)
        ai_response = _ensure_conditional_diagnostic_line(ai_response)
        ai_response = _ensure_no_false_xbox_exclusion(ai_response)
        ai_response = _ensure_correct_tape_pricing_tier(ai_response)
        ai_response = _strip_alquiler_boilerplate_from_cinta_messages(ai_response)

        # Check if AI wants to transfer to agent (product purchase)
        if "TRANSFERIR_AGENTE" in ai_response:
            if is_within_business_hours():
                clean_response = ai_response.replace("TRANSFERIR_AGENTE", "").strip()
                full_msg = f"{clean_response}\n\n{HANDOFF_MESSAGE}" if clean_response else HANDOFF_MESSAGE
                await db.save_message(history_key, "assistant", full_msg)
                await chatwoot_svc.send_message(conversation_id, full_msg)
                await _handle_handoff(sender_key, conversation_id=conversation_id)
            else:
                # Outside hours: keep whatever the model already answered, append closing note
                clean_response = ai_response.replace("TRANSFERIR_AGENTE", "").strip()
                closing = "" if _outside_hours_already_sent(history) else get_outside_hours_message()
                full_msg = f"{clean_response}\n\n{closing}".strip() if closing else clean_response
                await db.save_message(history_key, "assistant", full_msg)
                await chatwoot_svc.send_message(conversation_id, full_msg)
            return {"status": "handoff"}

        # Check if AI confirmed an appointment or pickup
        clean_response, created_event = await process_ai_calendar_command(
            calendar_service=calendar_svc,
            ai_response=ai_response,
            attendee_phone=phone or sender_key,
            history=history,
        )
        logger.info("CLEAN RESPONSE (Chatwoot):\n%s", clean_response)
        logger.info("CREATED EVENT (Chatwoot): %s", created_event)

        # Save bot response
        await db.save_message(history_key, "assistant", clean_response)

        # Send response via Chatwoot
        await chatwoot_svc.send_message(conversation_id, clean_response)

        logger.info(f"Response sent to conversation {conversation_id}: {clean_response[:100]}...")
        return {"status": "ok"}

    except Exception as e:
        logger.error(f"Error processing Chatwoot webhook: {e}", exc_info=True)
        return {"status": "error"}


# ── Admin: reset conversation mode ──────────────────────────────────────────


@app.post("/admin/reset-conversation/{conversation_id}")
async def reset_conversation_mode(conversation_id: int, request: Request):
    """
    Fuerza el restablecimiento al modo bot de una conversación de Chatwoot.
    Requiere el mismo token que usa Meta para verificar el webhook (VERIFY_TOKEN).
    Útil para corregir conversaciones que quedaron bloqueadas en human mode
    por mensajes automáticos de n8n antes de aplicar la exclusión de encuesta.
    """
    token = request.headers.get("x-admin-token", "")
    if token != settings.VERIFY_TOKEN:
        raise HTTPException(status_code=403, detail="Forbidden")

    sender_key = f"chatwoot_{conversation_id}"
    await db.set_conversation_mode(sender_key, "bot")
    logger.info(f"Admin reset: conversation {conversation_id} restored to bot mode")
    return {"status": "reset", "conversation_id": conversation_id, "mode": "bot"}
