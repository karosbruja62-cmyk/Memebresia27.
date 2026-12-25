"""
Bot de Telegram para controlar membresías de un canal o grupo (v2).

- Registra solo a quien entra al canal (30 días por defecto).
- Envía recordatorios antes de vencer (una sola vez cada uno).
- Expulsa automáticamente al vencer (sin bloquear: puede volver si renueva).
- Usa Postgres si existe DATABASE_URL (Railway); si no, usa SQLite local.
- Varios canales: cada canal tiene un #alias; membresías, llaves y enlaces son por canal.
- Llaves de un solo uso (/llave, /canjear): el admin crea una llave con la
  duración que quiera; al canjearla empieza a correr el tiempo y al vencer
  se expulsa automáticamente. La llave queda inutilizable.
- Los pagos aprobados envían un enlace personal; la membresía empieza al entrar.

Variables de entorno:
    BOT_TOKEN         token de @BotFather                      (obligatoria)
    GROUP_ID          canal inicial (alias #principal)         (opcional)
                      Los demás canales se registran solos al agregar el bot como admin.
    ADMIN_IDS         tus IDs separados por coma               (obligatoria)
    DATABASE_URL      cadena de Postgres (Railway la da)       (opcional)
    DIAS_MEMBRESIA    días por defecto                         (def. 30)
    REMINDER_DAYS     recordatorios, días antes de vencer      (def. 5,2,1)
    REVISION_SEGUNDOS cada cuánto revisa vencimientos          (def. 60)
    TZ_OFFSET         diferencia horaria para mostrar fechas   (def. -5)
    AUTO_REGISTRO     1 registra a quien entra, 0 no           (def. 1)
    TELEGRAM_API_PROXY URL de un proxy hacia api.telegram.org  (opcional)
    VIGENCIA_ENLACE_DIAS días que dura un enlace de ingreso    (def. 7)
    BOT_ATENCION_USUARIO @usuario del bot de atención          (opcional)
    REVISION_PAGOS    cada cuántos segundos busca comprobantes
                      nuevos del bot de atención               (def. 5)

Integración con el bot de atención (misma base de datos):
- El bot de atención guarda cada comprobante en `pagos` con origen = 'atencion',
  el plan elegido (plan_dias), el método, el monto, la moneda y la foto (bytes).
- Este bot los busca cada REVISION_PAGOS segundos y los envía a los administradores.
- Al aprobar suma los días del plan; al rechazar pide un motivo.
- Los mensajes para usuarios del bot de atención se dejan en la tabla
  `notificaciones`; el bot de atención se los entrega.
"""

import csv
import html
import io
import json
import logging
import math
import os
import re
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone

from telegram import (
    BotCommand,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(
    format="%(asctime)s %(levelname)s: %(message)s", level=logging.INFO
)
# Evita que el token aparezca en los logs (httpx imprime la URL completa)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("membresias")

# ---------- Configuración ----------
TOKEN = os.environ["BOT_TOKEN"]
_g = os.environ.get("GROUP_ID", "").strip()
GROUP_ID = int(_g) if _g else None  # opcional: canal inicial (alias "principal")
ADMIN_IDS = {int(x) for x in os.environ["ADMIN_IDS"].split(",") if x.strip()}
DATABASE_URL = os.environ.get("DATABASE_URL")
DB_PATH = os.environ.get("DB_PATH", "membresias_v2.db")
DIAS_MEMBRESIA = int(os.environ.get("DIAS_MEMBRESIA", "30"))
REMINDER_DAYS = sorted(
    {int(x) for x in os.environ.get("REMINDER_DAYS", "5,2,1").split(",") if x.strip()},
    reverse=True,
)
REVISION_SEGUNDOS = int(os.environ.get("REVISION_SEGUNDOS", "60"))
LOCAL_TZ = timezone(timedelta(hours=float(os.environ.get("TZ_OFFSET", "-5"))))
AUTO_REGISTRO = os.environ.get("AUTO_REGISTRO", "1") == "1"
# Si el hosting no puede llegar a api.telegram.org, pasa por tu proxy (ej. Cloudflare Worker)
TELEGRAM_API_PROXY = os.environ.get("TELEGRAM_API_PROXY", "").strip().rstrip("/")
ALFABETO = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # sin 0/O/1/I para no confundir
UNIDADES = {"m": 60, "h": 3600, "d": 86400}
# Duración de los enlaces de ingreso (personales y de pago)
VIGENCIA_ENLACE = int(float(os.environ.get("VIGENCIA_ENLACE_DIAS", "7")) * 86400)
REVISION_PAGOS = int(os.environ.get("REVISION_PAGOS", "5"))
# @usuario del bot de atención, para indicarles a los usuarios antiguos dónde renovar
BOT_ATENCION = os.environ.get("BOT_ATENCION_USUARIO", "").strip().lstrip("@")
MOTIVOS_RECHAZO = [
    "No se ve claro",
    "Valor incorrecto",
    "Pago no recibido",
    "Comprobante repetido",
]
NOMBRES_METODO = {
    "nequi": "Nequi",
    "breb": "Llave Bre-B",
    "plin": "Plin (Perú)",
    "mexico": "Transferencia México",
    "paypal": "PayPal",
    "zelle": "Zelle",
    "binance": "Binance",
}

# ---------- Tiempo ----------
FMT = "%Y-%m-%dT%H:%M:%S"


def ahora():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.astimezone(timezone.utc).strftime(FMT)


def parse(s):
    return datetime.strptime(s, FMT).replace(tzinfo=timezone.utc)


def dias_restantes(vence_iso):
    seg = (parse(vence_iso) - ahora()).total_seconds()
    return max(0, math.ceil(seg / 86400))


def fecha_local(vence_iso):
    return parse(vence_iso).astimezone(LOCAL_TZ).strftime("%d/%m/%Y %H:%M")


def fmt_seg(seg):
    """Segundos a texto corto: 2d 3h 10m."""
    seg = max(int(seg), 0)
    d, r = divmod(seg, 86400)
    h, r = divmod(r, 3600)
    m = r // 60
    partes = []
    if d:
        partes.append(f"{d}d")
    if h:
        partes.append(f"{h}h")
    if m or not partes:
        partes.append(f"{m}m")
    return " ".join(partes)


def tiempo_restante(vence_iso):
    return fmt_seg((parse(vence_iso) - ahora()).total_seconds())


def texto_vigencia():
    """Duración de un enlace en palabras: '7 días', '12 horas', '10 minutos'."""
    s = VIGENCIA_ENLACE
    if s % 86400 == 0:
        n, u = s // 86400, "día"
    elif s % 3600 == 0:
        n, u = s // 3600, "hora"
    else:
        n, u = max(1, s // 60), "minuto"
    return f"{n} {u}" + ("" if n == 1 else "s")


def fmt_monto(valor, moneda):
    if valor is None:
        return "-"
    v = float(valor)
    txt = f"{int(v):,}".replace(",", ".") if v.is_integer() else f"{v:.2f}"
    return f"{txt} {moneda or ''}".strip()


# ---------- Base de datos (Postgres o SQLite) ----------
def run(sql, params=(), fetch=None):
    """Ejecuta SQL escrito con '?'. fetch: None, 'one' o 'all'."""
    if DATABASE_URL:
        import psycopg2
        import psycopg2.extras

        conn = psycopg2.connect(DATABASE_URL)
        try:
            with conn:
                with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                    cur.execute(sql.replace("?", "%s"), params)
                    if fetch == "all":
                        return [dict(r) for r in cur.fetchall()]
                    if fetch == "one":
                        r = cur.fetchone()
                        return dict(r) if r else None
        finally:
            conn.close()
    else:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                cur = conn.execute(sql, params)
                if fetch == "all":
                    return [dict(r) for r in cur.fetchall()]
                if fetch == "one":
                    r = cur.fetchone()
                    return dict(r) if r else None
        finally:
            conn.close()


def init_db():
    run(
        """
        CREATE TABLE IF NOT EXISTS miembros (
            user_id BIGINT PRIMARY KEY,
            nombre TEXT,
            ultimo_pago TEXT,
            vence TEXT NOT NULL,
            recordatorios TEXT NOT NULL DEFAULT '',
            estado TEXT NOT NULL DEFAULT 'activo'
        )
        """
    )
    for col in ("renovaciones INTEGER NOT NULL DEFAULT 0", "expulsado_en TEXT"):
        try:  # migración simple: ignora si la columna ya existe
            run(f"ALTER TABLE miembros ADD COLUMN {col}")
        except Exception:
            pass
    run(
        """
        CREATE TABLE IF NOT EXISTS llaves (
            codigo TEXT PRIMARY KEY,
            segundos BIGINT NOT NULL,
            creada TEXT NOT NULL,
            estado TEXT NOT NULL DEFAULT 'disponible',
            usada_por BIGINT,
            usada_en TEXT
        )
        """
    )
    try:  # migración simple: cada llave pertenece a un canal
        run("ALTER TABLE llaves ADD COLUMN chat_id BIGINT")
    except Exception:
        pass
    run(
        """
        CREATE TABLE IF NOT EXISTS canales (
            chat_id BIGINT PRIMARY KEY,
            alias TEXT UNIQUE NOT NULL,
            titulo TEXT,
            activo INTEGER NOT NULL DEFAULT 1
        )
        """
    )
    run(
        """
        CREATE TABLE IF NOT EXISTS membresias (
            user_id BIGINT NOT NULL,
            chat_id BIGINT NOT NULL,
            nombre TEXT,
            ultimo_pago TEXT,
            vence TEXT NOT NULL,
            recordatorios TEXT NOT NULL DEFAULT '',
            estado TEXT NOT NULL DEFAULT 'activo',
            renovaciones INTEGER NOT NULL DEFAULT 0,
            expulsado_en TEXT,
            PRIMARY KEY (user_id, chat_id)
        )
        """
    )
    if GROUP_ID is not None and not run(
        "SELECT 1 AS x FROM canales WHERE chat_id = ?", (GROUP_ID,), "one"
    ):
        # Primera vez con varios canales: el canal de GROUP_ID hereda a los miembros actuales
        run(
            "INSERT INTO canales (chat_id, alias, activo) VALUES (?, 'principal', 1)",
            (GROUP_ID,),
        )
        try:
            run(
                "INSERT INTO membresias (user_id, chat_id, nombre, ultimo_pago, vence, "
                "recordatorios, estado, renovaciones, expulsado_en) "
                "SELECT m.user_id, ?, m.nombre, m.ultimo_pago, m.vence, m.recordatorios, "
                "m.estado, m.renovaciones, m.expulsado_en FROM miembros m WHERE 1=1 "
                "ON CONFLICT (user_id, chat_id) DO NOTHING",
                (GROUP_ID,),
            )
        except Exception:
            log.exception("No pude migrar los miembros anteriores")
    log.info("Base de datos: %s", "Postgres" if DATABASE_URL else f"SQLite ({DB_PATH})")



def obtener(uid, chat_id):
    return run(
        "SELECT * FROM membresias WHERE user_id = ? AND chat_id = ?", (uid, chat_id), "one"
    )


def registrar_td(uid, chat_id, nombre, delta, sumar=True):
    """Crea o renueva en UN canal. Si sumar=True y sigue vigente, suma desde su vencimiento."""
    ahora_ = ahora()
    fila = obtener(uid, chat_id)
    base = ahora_
    if sumar and fila and fila["estado"] == "activo" and parse(fila["vence"]) > base:
        base = parse(fila["vence"])
    vence = base + delta
    run(
        """
        INSERT INTO membresias (user_id, chat_id, nombre, ultimo_pago, vence, recordatorios, estado)
        VALUES (?, ?, ?, ?, ?, '', 'activo')
        ON CONFLICT (user_id, chat_id) DO UPDATE SET
            nombre = COALESCE(EXCLUDED.nombre, membresias.nombre),
            ultimo_pago = EXCLUDED.ultimo_pago,
            vence = EXCLUDED.vence,
            recordatorios = '',
            estado = 'activo',
            renovaciones = membresias.renovaciones + ?,
            expulsado_en = NULL
        """,
        (uid, chat_id, nombre, iso(ahora_), iso(vence), 1 if fila else 0),
    )
    return iso(vence)


def registrar(uid, chat_id, nombre, dias, sumar=True):
    return registrar_td(uid, chat_id, nombre, timedelta(days=dias), sumar)


# ---------- Canales ----------
def canales_activos():
    return run("SELECT * FROM canales WHERE activo = 1 ORDER BY alias", (), "all")


def alias_unico(titulo):
    base = re.sub(r"[^a-z0-9]", "", (titulo or "canal").lower())[:12] or "canal"
    alias, n = base, 1
    while run("SELECT 1 AS x FROM canales WHERE alias = ?", (alias,), "one"):
        n += 1
        alias = f"{base}{n}"
    return alias


def registrar_canal(chat_id, titulo, alias=None):
    """Alta o reactivación de un canal. Devuelve su alias."""
    f = run("SELECT alias FROM canales WHERE chat_id = ?", (chat_id,), "one")
    if f:
        run(
            "UPDATE canales SET titulo = ?, activo = 1 WHERE chat_id = ?", (titulo, chat_id)
        )
        return f["alias"]
    alias = alias or alias_unico(titulo)
    run(
        "INSERT INTO canales (chat_id, alias, titulo, activo) VALUES (?, ?, ?, 1)",
        (chat_id, alias, titulo),
    )
    return alias


def canal_activo(chat_id):
    return run(
        "SELECT * FROM canales WHERE chat_id = ? AND activo = 1", (chat_id,), "one"
    )


def etiqueta(f):
    """Nombre legible del canal de una fila que trae titulo/alias."""
    return f.get("titulo") or f.get("alias") or str(f.get("chat_id"))


def separar_alias(args):
    """Saca el primer '#alias' de los argumentos. Devuelve (alias, resto)."""
    alias, resto = None, []
    for a in args or []:
        if a.startswith("#") and len(a) > 1 and alias is None:
            alias = a[1:].lower()
        else:
            resto.append(a)
    return alias, resto


def elegir_canal(alias):
    """Devuelve (canal, error). Con un solo canal activo no hace falta #alias."""
    activos = canales_activos()
    if alias:
        for c in activos:
            if c["alias"] == alias:
                return c, None
        return None, f"No existe el canal #{alias}.\n" + texto_canales(activos)
    if len(activos) == 1:
        return activos[0], None
    if not activos:
        return None, "No hay canales registrados. Agrega el bot como administrador de un canal."
    return None, "Hay varios canales, indica cuál con #alias:\n" + texto_canales(activos)


def texto_canales(activos=None):
    activos = canales_activos() if activos is None else activos
    return "\n".join(f"#{c['alias']} - {c['titulo'] or c['chat_id']}" for c in activos) or "—"


# ---------- Utilidades ----------
def solo_admin(func):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = update.effective_user
        if not user or user.id not in ADMIN_IDS:
            await update.message.reply_text("No tienes permiso para usar este comando.")
            return
        return await func(update, context)

    return wrapper


async def avisar_admins(context, texto):
    for adm in ADMIN_IDS:
        try:
            await context.bot.send_message(adm, texto)
        except TelegramError as e:
            log.warning("No pude avisar al admin %s: %s", adm, e)



def usa_bot_atencion(uid):
    """True si el usuario ya envió algún comprobante por el bot de atención."""
    return bool(
        run(
            "SELECT 1 AS x FROM pagos WHERE user_id = ? AND origen = 'atencion' LIMIT 1",
            (uid,),
            "one",
        )
    )


def encolar_notificacion(uid, texto, botones=None):
    """Deja un mensaje para que lo entregue el bot de atención.

    texto: HTML de Telegram. botones: filas de [texto, dato]; un dato
    'url:https://...' abre un enlace; 'm' = menú, 'g' = grupos, 'ec' = enviar comprobante.
    """
    run(
        "INSERT INTO notificaciones (user_id, texto, botones, creada) VALUES (?, ?, ?, ?)",
        (uid, texto, json.dumps(botones, ensure_ascii=False) if botones else None, iso(ahora())),
    )


def como_renovar(uid):
    """Instrucción para renovar según el bot que usa la persona."""
    if usa_bot_atencion(uid):
        return "Para renovar, toca Renovar y elige tu plan."
    if BOT_ATENCION:
        return f"Para renovar, escribe a @{BOT_ATENCION} y envía tu comprobante desde el menú."
    return "Para renovar, usa /pago y envía tu comprobante, o contacta al administrador."


async def avisar_usuario(context, uid, texto, botones=None, por_atencion=None):
    """Envía un mensaje al usuario por el bot que él usa.

    Los usuarios del bot de atención quizá nunca iniciaron este bot, así que a
    ellos se les deja en `notificaciones`. Devuelve True si se envió o se encoló.
    """
    if por_atencion is None:
        por_atencion = usa_bot_atencion(uid)
    if por_atencion:
        try:
            encolar_notificacion(uid, texto, botones)
            return True
        except Exception:
            log.exception("No pude encolar la notificación para %s", uid)
            return False
    try:
        await context.bot.send_message(uid, texto, parse_mode="HTML")
        return True
    except TelegramError as e:
        log.warning("No pude avisar al usuario %s: %s", uid, e)
        return False


async def sacar_del_canal(context, chat_id, uid):
    """Expulsa sin bloquear. Devuelve True si funcionó."""
    try:
        await context.bot.ban_chat_member(chat_id, uid)
        await context.bot.unban_chat_member(chat_id, uid, only_if_banned=True)
        return True
    except TelegramError as e:
        log.error("No pude expulsar a %s de %s: %s", uid, chat_id, e)
        return False


def uid_arg(args):
    if args and args[0].isdigit():
        return int(args[0])
    return None


def parse_duracion(txt):
    """'30d', '12h', '90m' -> segundos (o None si no es válido)."""
    m = re.fullmatch(r"(\d+)([mhd])", txt.strip().lower())
    if not m or int(m.group(1)) <= 0:
        return None
    return int(m.group(1)) * UNIDADES[m.group(2)]


def nuevo_codigo():
    return "-".join(
        "".join(secrets.choice(ALFABETO) for _ in range(4)) for _ in range(3)
    )


async def crear_enlace(context, chat_id, uid):
    """Crea un enlace de un solo uso asociado a una cuenta de Telegram."""
    return await crear_enlace_personal(context, chat_id, uid)


async def ya_esta_en_canal(context, uid, chat_id):
    try:
        m = await context.bot.get_chat_member(chat_id, uid)
        return m.status in ("member", "administrator", "creator")
    except TelegramError:
        return False


# ---------- Comandos ----------
# Se muestran como menú con su descripción al escribir "/" en el chat.
COMANDOS_USUARIO = [
    ("start", "Cómo funciona el bot"),
    ("tiempo", "Ver cuánto te queda en cada canal"),
    ("canjear", "/canjear LLAVE: activa tu llave y recibe tu enlace"),
    ("enlace", "Pedir un nuevo enlace de entrada a tu canal"),
    ("miid", "Ver tu ID de Telegram"),
]
COMANDO_PAGO_USUARIO = [("pago", "Enviar tu comprobante de pago")]  # solo menú de usuarios
COMANDOS_ADMIN = COMANDOS_USUARIO + [
    ("ayuda", "Lista de comandos de administrador"),
    ("canales", "Ver los canales que administra el bot (#alias)"),
    ("addcanal", "/addcanal CHAT_ID [alias]: registrar un canal a mano"),
    ("quitarcanal", "/quitarcanal #alias: dejar de ofrecer un canal"),
    ("llave", "/llave 30d [#alias]: crear una llave para un canal"),
    ("llaves", "Ver llaves disponibles y usadas, con su canal"),
    ("revocar", "/revocar CODIGO: anular una llave sin usar"),
    ("pago", "/pago ID [Nombre] [#alias]: renovar con los días por defecto"),
    ("importar", "Envía un Excel/CSV con el pie /importar [#alias]: cargar miembros"),
    ("agregar", "/agregar ID DIAS [Nombre] [#alias]: registrar o sumar días"),
    ("estado", "/estado ID [#alias]: días restantes de un usuario"),
    ("lista", "[#alias]: miembros activos"),
    ("usuarios", "[#alias]: activos y salidos, con tiempo y renovaciones"),
    ("vencer", "/vencer ID [#alias]: hacer vencer ahora (pruebas)"),
    ("quitar", "/quitar ID [#alias]: eliminar y expulsar de un canal"),
    ("cancelar", "Cancelar el motivo de rechazo que estabas escribiendo"),
]


async def post_init(app: Application):
    try:
        await app.bot.set_my_commands(
            [BotCommand(c, d[:256]) for c, d in COMANDOS_USUARIO + COMANDO_PAGO_USUARIO],
            scope=BotCommandScopeDefault(),
        )
        for adm in ADMIN_IDS:
            await app.bot.set_my_commands(
                [BotCommand(c, d[:256]) for c, d in COMANDOS_ADMIN],
                scope=BotCommandScopeChat(adm),
            )
    except TelegramError as e:
        log.warning("No pude publicar el menú de comandos: %s", e)
    # Completa el título de canales sembrados desde GROUP_ID
    for c in run("SELECT chat_id FROM canales WHERE titulo IS NULL", (), "all"):
        try:
            ch = await app.bot.get_chat(c["chat_id"])
            run("UPDATE canales SET titulo = ? WHERE chat_id = ?", (ch.title, c["chat_id"]))
        except TelegramError as e:
            log.warning("No pude leer el canal %s: %s", c["chat_id"], e)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Hola. Este bot controla las membresías de los canales.\n"
        "Si aprobaron tu comprobante, usa el enlace que recibiste para entrar; no necesitas canjear una llave.\n"
        "Si el administrador te dio una llave manual, actívala con: /canjear TU-LLAVE\n"
        "Para ver cuánto tiempo te queda: /tiempo\n"
        "Si tu enlace venció y tu membresía sigue activa: /enlace\n"
        "Usa /miid para ver tu ID y compartirlo con el administrador."
    )


async def miid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"Tu ID de Telegram es: {update.effective_user.id}")


@solo_admin
async def ayuda(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Comandos de administrador:\n"
        + "\n".join(f"/{c} - {d}" for c, d in COMANDOS_ADMIN)
        + "\n\nCon varios canales añade #alias al comando (mira /canales). "
        "Con un solo canal no hace falta."
    )


# ---------- Administración de canales ----------
@solo_admin
async def canales(update: Update, context: ContextTypes.DEFAULT_TYPE):
    txt = texto_canales()
    await update.message.reply_text(
        f"Canales activos:\n{txt}\n\nPara agregar uno, añade el bot como administrador "
        "del canal (con permiso de invitar) y se registra solo."
    )


@solo_admin
async def addcanal(update: Update, context: ContextTypes.DEFAULT_TYPE):
    a = context.args
    if not a or not re.fullmatch(r"-?\d+", a[0]):
        await update.message.reply_text("Uso: /addcanal CHAT_ID [alias]")
        return
    chat_id = int(a[0])
    alias = re.sub(r"[^a-z0-9]", "", a[1].lower())[:12] if len(a) > 1 else None
    if alias and run("SELECT 1 AS x FROM canales WHERE alias = ? AND chat_id <> ?", (alias, chat_id), "one"):
        await update.message.reply_text("Ese alias ya está en uso.")
        return
    try:
        ch = await context.bot.get_chat(chat_id)
    except TelegramError as e:
        await update.message.reply_text(f"No pude acceder a ese canal: {e}")
        return
    alias = registrar_canal(chat_id, ch.title, alias or None)
    await update.message.reply_text(f"Canal registrado: #{alias} - {ch.title}")


@solo_admin
async def quitarcanal(update: Update, context: ContextTypes.DEFAULT_TYPE):
    alias, _ = separar_alias(context.args)
    if not alias:
        await update.message.reply_text("Uso: /quitarcanal #alias")
        return
    c, err = elegir_canal(alias)
    if err:
        await update.message.reply_text(err)
        return
    run("UPDATE canales SET activo = 0 WHERE chat_id = ?", (c["chat_id"],))
    await update.message.reply_text(
        f"#{alias} ya no se ofrece. Las membresías existentes no se tocan "
        "y no se revisan mientras el canal esté desactivado."
    )


async def canal_cambio(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """El bot fue agregado o quitado como administrador de un canal o grupo."""
    m = update.my_chat_member
    if m is None or m.chat.type == "private":
        return
    estado_nuevo = m.new_chat_member.status
    if estado_nuevo == "administrator":
        alias = registrar_canal(m.chat.id, m.chat.title)
        await avisar_admins(context, f"Canal registrado: #{alias} - {m.chat.title} ({m.chat.id}).")
    elif estado_nuevo in ("left", "kicked"):
        run("UPDATE canales SET activo = 0 WHERE chat_id = ?", (m.chat.id,))
        await avisar_admins(context, f"El bot salió de {m.chat.title}. Canal desactivado.")


# ---------- Membresías (admin) ----------
@solo_admin
async def agregar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    alias, a = separar_alias(context.args)
    if len(a) < 2 or not a[0].isdigit() or not a[1].isdigit():
        await update.message.reply_text("Uso: /agregar ID DIAS [Nombre] [#alias]")
        return
    canal, err = elegir_canal(alias)
    if err:
        await update.message.reply_text(err)
        return
    uid, dias = int(a[0]), int(a[1])
    nombre = " ".join(a[2:]) or None
    vence = registrar(uid, canal["chat_id"], nombre, dias)
    log.info("Membresía registrada: %s (%s) +%s días en %s", nombre, uid, dias, canal["alias"])
    await update.message.reply_text(
        f"Membresía de {nombre or uid} en #{canal['alias']} activa hasta {fecha_local(vence)}."
    )


@solo_admin
async def pago_admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    alias, a = separar_alias(context.args)
    uid = uid_arg(a)
    if uid is None:
        await update.message.reply_text("Uso: /pago ID [Nombre] [#alias]")
        return
    canal, err = elegir_canal(alias)
    if err:
        await update.message.reply_text(err)
        return
    nombre = " ".join(a[1:]) or None
    vence = registrar(uid, canal["chat_id"], nombre, DIAS_MEMBRESIA)
    log.info("Pago registrado: %s en %s (+%s días)", uid, canal["alias"], DIAS_MEMBRESIA)
    await update.message.reply_text(
        f"Pago registrado en #{canal['alias']}. Activa hasta {fecha_local(vence)} "
        f"({DIAS_MEMBRESIA} días)."
    )


# ---------- Importar miembros desde Excel/CSV ----------
def _fecha(v):
    """Celda (texto dd/mm/aaaa, aaaa-mm-dd o fecha de Excel) -> date, o None."""
    if hasattr(v, "date") and callable(v.date):
        return v.date()
    t = str(v or "").strip()[:10]
    for f in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(t, f).date()
        except ValueError:
            pass
    return None


def leer_filas(nombre_archivo, datos):
    """Devuelve (filas, errores). fila = (user_id, nombre, ultimo_pago, vence)."""
    if nombre_archivo.lower().endswith((".xlsx", ".xlsm")):
        from openpyxl import load_workbook

        ws = load_workbook(io.BytesIO(datos), read_only=True, data_only=True).active
        tabla = [list(r) for r in ws.iter_rows(values_only=True)]
    else:
        texto = datos.decode("utf-8-sig", errors="replace")
        delim = "\t" if texto.count("\t") >= texto.count(",") else (
            ";" if texto.count(";") > texto.count(",") else ","
        )
        tabla = list(csv.reader(io.StringIO(texto), delimiter=delim))
    tabla = [r for r in tabla if any(str(c or "").strip() for c in r)]
    if not tabla:
        return [], ["El archivo está vacío."]
    enc = [str(c or "").strip().lower() for c in tabla[0]]

    def col(*claves):
        for i, h in enumerate(enc):
            if any(k in h for k in claves):
                return i
        return None

    i_id, i_venc = col("id"), col("vencimiento", "vence")
    i_pago, i_nom = col("pago"), col("nombre")
    if i_id is None or i_venc is None:
        return [], ["No encuentro las columnas 'ID del usuario' y 'Fecha de vencimiento'."]
    filas, errores = [], []
    for n, r in enumerate(tabla[1:], start=2):
        g = lambda i: r[i] if i is not None and i < len(r) else None
        try:
            uid = int(float(str(g(i_id)).strip()))
        except ValueError:
            errores.append(f"Fila {n}: ID inválido ({g(i_id)!r})")
            continue
        vence = _fecha(g(i_venc))
        if not vence:
            errores.append(f"Fila {n}: fecha de vencimiento inválida ({g(i_venc)!r})")
            continue
        pago_ = _fecha(g(i_pago)) or (vence - timedelta(days=DIAS_MEMBRESIA))
        filas.append((uid, (str(g(i_nom) or "").strip() or None), pago_, vence))
    return filas, errores


def _a_utc(d, fin_dia):
    """Fecha local -> instante UTC. El vencimiento vale hasta el final de ese día."""
    hora = (23, 59, 59) if fin_dia else (0, 0, 0)
    local = datetime(d.year, d.month, d.day, *hora, tzinfo=LOCAL_TZ)
    return local.astimezone(timezone.utc)


@solo_admin
async def importar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg.document:
        await msg.reply_text(
            "Envíame el archivo Excel (.xlsx) o CSV y escribe en el pie del archivo:\n"
            "/importar [#alias]\nColumnas: Último pago, Fecha de vencimiento, "
            "Nombre de usuario, ID del usuario."
        )
        return
    alias, _ = separar_alias((msg.caption or "").split()[1:])
    canal, err = elegir_canal(alias)
    if err:
        await msg.reply_text(err)
        return
    f = await msg.document.get_file()
    datos = bytes(await f.download_as_bytearray())
    try:
        filas, errores = leer_filas(msg.document.file_name or "", datos)
    except Exception as e:
        log.exception("Error leyendo el archivo")
        await msg.reply_text(f"No pude leer el archivo: {e}")
        return
    if not filas:
        await msg.reply_text("No encontré filas válidas.\n" + "\n".join(errores[:10]))
        return
    existentes = {
        r["user_id"]
        for r in run(
            "SELECT user_id FROM membresias WHERE chat_id = ?", (canal["chat_id"],), "all"
        )
    }
    nuevos = sum(1 for r in filas if r[0] not in existentes)
    ya_vencidos = sum(1 for r in filas if _a_utc(r[3], True) <= ahora())
    clave = secrets.token_hex(4)
    context.bot_data.setdefault("importaciones", {})[clave] = (canal["chat_id"], filas)
    txt = (
        f"Importación a #{canal['alias']}: {len(filas)} filas válidas "
        f"({nuevos} nuevas, {len(filas) - nuevos} ya existen)."
    )
    if ya_vencidos:
        txt += f"\n{ya_vencidos} ya están vencidas y se expulsarían en el próximo minuto."
    if errores:
        txt += f"\n{len(errores)} filas con error, se omiten:\n" + "\n".join(errores[:8])
    txt += "\nLos que ya existen solo se actualizan si el archivo trae un vencimiento más tardío."
    await msg.reply_text(
        txt,
        reply_markup=InlineKeyboardMarkup(
            [[
                InlineKeyboardButton("Confirmar", callback_data=f"imp:s:{clave}"),
                InlineKeyboardButton("Cancelar", callback_data=f"imp:n:{clave}"),
            ]]
        ),
    )


async def importar_boton(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if q.from_user.id not in ADMIN_IDS:
        await q.answer("Sin permiso.", show_alert=True)
        return
    _, ok, clave = q.data.split(":")
    datos = context.bot_data.get("importaciones", {}).pop(clave, None)
    await q.answer()
    if not datos:
        await q.edit_message_text("Esta importación ya no está disponible. Envía el archivo de nuevo.")
        return
    if ok != "s":
        await q.edit_message_text("Importación cancelada.")
        return
    chat_id, filas = datos
    n = 0
    for uid, nombre, pago_, vence in filas:
        run(
            """
            INSERT INTO membresias (user_id, chat_id, nombre, ultimo_pago, vence, recordatorios, estado)
            VALUES (?, ?, ?, ?, ?, '', 'activo')
            ON CONFLICT (user_id, chat_id) DO UPDATE SET
                nombre = COALESCE(EXCLUDED.nombre, membresias.nombre),
                ultimo_pago = EXCLUDED.ultimo_pago,
                vence = EXCLUDED.vence,
                recordatorios = '',
                estado = 'activo',
                expulsado_en = NULL
            WHERE EXCLUDED.vence > membresias.vence
            """,
            (uid, chat_id, nombre, iso(_a_utc(pago_, False)), iso(_a_utc(vence, True))),
        )
        n += 1
    log.info("Importadas %s membresías en %s", n, chat_id)
    await q.edit_message_text(f"Importación lista: {n} filas procesadas.")


SQL_MEMB = (
    "SELECT m.*, c.titulo, c.alias FROM membresias m "
    "LEFT JOIN canales c ON c.chat_id = m.chat_id "
)


@solo_admin
async def estado(update: Update, context: ContextTypes.DEFAULT_TYPE):
    alias, a = separar_alias(context.args)
    uid = uid_arg(a)
    if uid is None:
        await update.message.reply_text("Uso: /estado ID [#alias]")
        return
    filas = run(SQL_MEMB + "WHERE m.user_id = ? ORDER BY c.alias", (uid,), "all")
    if alias:
        filas = [f for f in filas if f["alias"] == alias]
    if not filas:
        await update.message.reply_text("Ese usuario no está registrado.")
        return
    lineas = []
    for f in filas:
        if f["estado"] != "activo":
            lineas.append(f"{etiqueta(f)}: expulsado por vencimiento.")
        else:
            lineas.append(
                f"{etiqueta(f)}: quedan {tiempo_restante(f['vence'])} "
                f"(vence {fecha_local(f['vence'])})."
            )
    await update.message.reply_text(f"{filas[0]['nombre'] or uid}\n" + "\n".join(lineas))


async def tiempo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    filas = run(
        SQL_MEMB + "WHERE m.user_id = ? ORDER BY c.alias", (update.effective_user.id,), "all"
    )
    if not filas:
        await update.message.reply_text(
            "No tienes una membresía registrada. Para pagar y enviar tu comprobante usa /pago. "
            "Si el administrador te dio una llave manual, usa /canjear TU-LLAVE."
        )
        return
    lineas = []
    for f in filas:
        if f["estado"] != "activo" or parse(f["vence"]) <= ahora():
            lineas.append(
                f"{etiqueta(f)}: venció. Para renovar, usa /pago y envía tu comprobante "
                "o contacta al administrador. Si te dio una llave manual, usa /canjear."
            )
        else:
            lineas.append(
                f"{etiqueta(f)}: te quedan {tiempo_restante(f['vence'])} "
                f"(vence {fecha_local(f['vence'])})."
            )
    await update.message.reply_text("\n".join(lineas))


async def enviar_bloques(update, lineas):
    bloque = ""
    for linea in lineas:
        if len(bloque) + len(linea) > 3500:
            await update.message.reply_text(bloque)
            bloque = ""
        bloque += linea + "\n"
    if bloque:
        await update.message.reply_text(bloque)


@solo_admin
async def lista(update: Update, context: ContextTypes.DEFAULT_TYPE):
    alias, _ = separar_alias(context.args)
    filas = run(SQL_MEMB + "WHERE m.estado = 'activo' ORDER BY c.alias, m.vence", (), "all")
    if alias:
        filas = [f for f in filas if f["alias"] == alias]
    if not filas:
        await update.message.reply_text("No hay membresías activas.")
        return
    lineas = [f"Activos: {len(filas)}"] + [
        f"[#{f['alias']}] {f['nombre'] or '-'} ({f['user_id']}): {tiempo_restante(f['vence'])}"
        for f in filas
    ]
    await enviar_bloques(update, lineas)


@solo_admin
async def usuarios(update: Update, context: ContextTypes.DEFAULT_TYPE):
    alias, _ = separar_alias(context.args)
    filas = run(SQL_MEMB + "ORDER BY c.alias, m.vence", (), "all")
    if alias:
        filas = [f for f in filas if f["alias"] == alias]
    if not filas:
        await update.message.reply_text("No hay usuarios registrados.")
        return
    activos = [f for f in filas if f["estado"] == "activo"]
    salidos = [f for f in filas if f["estado"] != "activo"]
    lineas = [f"ACTIVOS ({len(activos)})"]
    for f in activos:
        lineas.append(
            f"[#{f['alias']}] {f['nombre'] or '-'} ({f['user_id']}): quedan "
            f"{tiempo_restante(f['vence'])}, vence {fecha_local(f['vence'])}, "
            f"renovaciones: {f['renovaciones']}"
        )
    lineas.append("")
    lineas.append(f"SALIERON POR VENCIMIENTO ({len(salidos)})")
    for f in salidos:
        cuando = f" el {fecha_local(f['expulsado_en'])}" if f.get("expulsado_en") else ""
        lineas.append(
            f"[#{f['alias']}] {f['nombre'] or '-'} ({f['user_id']}): venció "
            f"{fecha_local(f['vence'])}, expulsado{cuando}, renovaciones: {f['renovaciones']}"
        )
    await enviar_bloques(update, lineas)


@solo_admin
async def vencer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    alias, a = separar_alias(context.args)
    uid = uid_arg(a)
    if uid is None:
        await update.message.reply_text("Uso: /vencer ID [#alias]")
        return
    canal, err = elegir_canal(alias)
    if err:
        await update.message.reply_text(err)
        return
    if not obtener(uid, canal["chat_id"]):
        await update.message.reply_text("Ese usuario no está registrado en ese canal.")
        return
    run(
        "UPDATE membresias SET vence = ?, estado = 'activo' WHERE user_id = ? AND chat_id = ?",
        (iso(ahora() - timedelta(minutes=1)), uid, canal["chat_id"]),
    )
    await update.message.reply_text(
        f"Marcado como vencido en #{canal['alias']}. "
        f"Se expulsará en menos de {REVISION_SEGUNDOS} segundos."
    )


@solo_admin
async def quitar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    alias, a = separar_alias(context.args)
    uid = uid_arg(a)
    if uid is None:
        await update.message.reply_text("Uso: /quitar ID [#alias]")
        return
    canal, err = elegir_canal(alias)
    if err:
        await update.message.reply_text(err)
        return
    run(
        "DELETE FROM membresias WHERE user_id = ? AND chat_id = ?", (uid, canal["chat_id"])
    )
    ok = await sacar_del_canal(context, canal["chat_id"], uid)
    await update.message.reply_text(
        f"{uid} eliminado y expulsado de #{canal['alias']}."
        if ok
        else f"{uid} eliminado de la base, pero no pude expulsarlo de #{canal['alias']}."
    )


# ---------- Llaves de un solo uso (cada una vale para UN canal) ----------
def crear_llave(seg, canal):
    codigo = nuevo_codigo()
    run(
        "INSERT INTO llaves (codigo, segundos, creada, chat_id) VALUES (?, ?, ?, ?)",
        (codigo, seg, iso(ahora()), canal["chat_id"]),
    )
    log.info("Llave creada: %s (%s) para %s", codigo, fmt_seg(seg), canal["alias"])
    return (
        f"Llave creada para #{canal['alias']} ({canal['titulo'] or canal['chat_id']}):\n"
        f"<code>{codigo}</code>\n"
        f"Duración: {fmt_seg(seg)} (empieza a contar cuando el usuario la canjee). "
        "Solo abre ese canal."
    )


@solo_admin
async def llave(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        await update.message.reply_text("Crea las llaves por privado con el bot.")
        return
    alias, a = separar_alias(context.args)
    seg = parse_duracion(a[0]) if a else None
    if not seg:
        await update.message.reply_text(
            "Uso: /llave 30d [#alias]\n(m = minutos, h = horas, d = días)"
        )
        return
    if not alias and len(canales_activos()) > 1:
        kb = [
            [InlineKeyboardButton(c["titulo"] or c["alias"], callback_data=f"llave:{seg}:{c['chat_id']}")]
            for c in canales_activos()
        ]
        await update.message.reply_text(
            f"¿Para qué canal es la llave de {fmt_seg(seg)}?",
            reply_markup=InlineKeyboardMarkup(kb),
        )
        return
    canal, err = elegir_canal(alias)
    if err:
        await update.message.reply_text(err)
        return
    await update.message.reply_html(crear_llave(seg, canal))


async def llave_boton(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if q.from_user.id not in ADMIN_IDS:
        await q.answer("Sin permiso.", show_alert=True)
        return
    _, seg, chat_id = q.data.split(":")
    canal = canal_activo(int(chat_id))
    await q.answer()
    if not canal:
        await q.edit_message_text("Ese canal ya no está activo.")
        return
    await q.edit_message_text(crear_llave(int(seg), canal), parse_mode="HTML")


@solo_admin
async def llaves(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        return
    etq = {c["chat_id"]: c["alias"] for c in run("SELECT * FROM canales", (), "all")}

    def canal_de(f):
        return etq.get(f["chat_id"] or GROUP_ID, "?")

    disp = run(
        "SELECT codigo, segundos, chat_id FROM llaves WHERE estado = 'disponible' ORDER BY creada",
        (),
        "all",
    )
    usadas = run(
        "SELECT codigo, usada_por, usada_en, chat_id FROM llaves "
        "WHERE estado = 'usada' ORDER BY usada_en DESC LIMIT 10",
        (),
        "all",
    )
    txt = f"<b>Disponibles ({len(disp)})</b>\n"
    txt += (
        "\n".join(
            f"<code>{f['codigo']}</code> · {fmt_seg(f['segundos'])} · #{canal_de(f)}"
            for f in disp[:30]
        )
        or "—"
    )
    if len(disp) > 30:
        txt += f"\n…y {len(disp) - 30} más"
    txt += "\n\n<b>Usadas (últimas 10)</b>\n"
    txt += (
        "\n".join(
            f"<code>{f['codigo']}</code> · #{canal_de(f)} · {f['usada_por']} · "
            f"{fecha_local(f['usada_en'])}"
            for f in usadas
        )
        or "—"
    )
    await update.message.reply_html(txt)


@solo_admin
async def revocar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Uso: /revocar CODIGO")
        return
    codigo = context.args[0].strip().upper()
    fila = run(
        "UPDATE llaves SET estado = 'revocada' "
        "WHERE codigo = ? AND estado = 'disponible' RETURNING codigo",
        (codigo,),
        "one",
    )
    await update.message.reply_text(
        "Llave revocada." if fila else "No existe o ya fue usada."
    )


async def canjear(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        await update.message.reply_text("Escríbeme por privado para canjear tu llave.")
        return
    if not context.args:
        await update.message.reply_text("Uso: /canjear TU-LLAVE")
        return

    user = update.effective_user
    codigo = context.args[0].strip().upper()

    # Marca la llave como usada en un solo paso: si dos personas la canjean a la
    # vez, solo una recibe la fila de vuelta.
    fila = run(
        "UPDATE llaves SET estado = 'usada', usada_por = ?, usada_en = ? "
        "WHERE codigo = ? AND estado = 'disponible' RETURNING segundos, chat_id",
        (user.id, iso(ahora()), codigo),
        "one",
    )
    if not fila:
        await update.message.reply_text("Llave inválida o ya utilizada.")
        return

    def devolver_llave():
        run(
            "UPDATE llaves SET estado = 'disponible', usada_por = NULL, usada_en = NULL "
            "WHERE codigo = ?",
            (codigo,),
        )

    segundos = int(fila["segundos"])
    chat_id = fila["chat_id"] or GROUP_ID  # llaves antiguas sin canal: el canal original
    canal = canal_activo(chat_id) if chat_id is not None else None
    if not canal:
        devolver_llave()
        await update.message.reply_text(
            "El canal de esta llave no está disponible. Avisa al administrador."
        )
        return
    chat_id = canal["chat_id"]
    nombre_canal = canal["titulo"] or canal["alias"]

    try:
        vence = registrar_td(user.id, chat_id, user.full_name, timedelta(seconds=segundos))
    except Exception:
        log.exception("Error registrando la membresía de la llave %s", codigo)
        devolver_llave()
        await update.message.reply_text(
            "Hubo un error. Tu llave sigue vigente, intenta de nuevo en un momento."
        )
        return

    log.info("Llave %s canjeada por %s (%s) en %s", codigo, user.full_name, user.id, canal["alias"])
    await avisar_admins(
        context,
        f"Llave {codigo} canjeada por {user.full_name} ({user.id}) en #{canal['alias']}. "
        f"Vence {fecha_local(vence)}.",
    )

    texto = (
        f"Llave activada para {nombre_canal} ({fmt_seg(segundos)}). "
        f"Tu membresía vence el {fecha_local(vence)}."
    )
    if await ya_esta_en_canal(context, user.id, chat_id):
        await update.message.reply_text(texto + "\nYa estás dentro del canal.")
        return
    try:
        url = await crear_enlace(context, chat_id, user.id)
    except TelegramError as e:
        log.error("No pude crear el enlace: %s", e)
        await update.message.reply_text(
            texto + "\nNo pude generar el enlace, escribe /enlace en un momento."
        )
        return
    except Exception:
        log.exception("Error guardando el enlace de la llave %s", codigo)
        await update.message.reply_text(
            texto + "\nNo pude generar el enlace, escribe /enlace en un momento."
        )
        return
    await update.message.reply_text(
        texto
        + f"\n\nEntra aquí (sirve una sola vez y vence en {texto_vigencia()}):\n{url}"
    )


def membresias_vigentes(uid):
    filas = run(
        SQL_MEMB + "WHERE m.user_id = ? AND m.estado = 'activo' AND c.activo = 1 "
        "ORDER BY c.alias",
        (uid,),
        "all",
    )
    return [f for f in filas if parse(f["vence"]) > ahora()]


async def enlace(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        return
    pendientes = accesos_pago_pendientes(update.effective_user.id)
    vigentes = membresias_vigentes(update.effective_user.id)
    if not pendientes and not vigentes:
        await update.message.reply_text("No tienes una membresía activa.")
        return
    if len(pendientes) + len(vigentes) > 1:
        kb = [
            [
                InlineKeyboardButton(
                    f"Acceso aprobado · #{f['alias']}",
                    callback_data=f"acc:{f['pago_id']}",
                )
            ]
            for f in pendientes
        ]
        kb.extend(
            [
                [InlineKeyboardButton(etiqueta(f), callback_data=f"enl:{f['chat_id']}")]
                for f in vigentes
            ]
        )
        await update.message.reply_text(
            "¿Para qué acceso necesitas un enlace?",
            reply_markup=InlineKeyboardMarkup(kb),
        )
        return
    if pendientes:
        await entregar_enlace_pago(context, update.message.reply_text, pendientes[0])
        return
    await entregar_enlace(context, update.message.reply_text, vigentes[0])


async def entregar_enlace(context, responder, f):
    try:
        url = await crear_enlace(context, f["chat_id"], f["user_id"])
    except TelegramError as e:
        log.error("No pude crear el enlace: %s", e)
        await responder("No pude generar el enlace, intenta de nuevo.")
        return
    except Exception:
        log.exception("Error guardando el enlace para %s", f["user_id"])
        await responder("No pude generar el enlace, intenta de nuevo.")
        return
    await responder(
        f"{etiqueta(f)}: te quedan {tiempo_restante(f['vence'])}.\n"
        f"Enlace (una sola vez, vence en {texto_vigencia()}):\n{url}"
    )


async def enlace_boton(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    chat_id = int(q.data.split(":")[1])
    # Solo se entrega si ESE usuario tiene membresía vigente en ESE canal
    for f in membresias_vigentes(q.from_user.id):
        if f["chat_id"] == chat_id:
            await entregar_enlace(context, q.message.reply_text, f)
            return
    await q.message.reply_text("No tienes una membresía activa en ese canal.")


async def acceso_pendiente_boton(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    pago_id = int(q.data.split(":", 1)[1])
    acceso = run(
        "SELECT a.*, c.alias, c.titulo FROM accesos_pago a "
        "JOIN canales c ON c.chat_id = a.chat_id "
        "WHERE a.pago_id = ? AND a.user_id = ? AND a.estado = 'pendiente' "
        "AND c.activo = 1",
        (pago_id, q.from_user.id),
        "one",
    )
    if not acceso:
        await q.message.reply_text("Ese acceso ya no está pendiente o no te pertenece.")
        return
    await entregar_enlace_pago(context, q.message.reply_text, acceso)


# ---------- Comprobantes de pago (aprobación por admin) ----------
def init_pagos():
    pk = "BIGSERIAL PRIMARY KEY" if DATABASE_URL else "INTEGER PRIMARY KEY AUTOINCREMENT"
    run(
        f"""
        CREATE TABLE IF NOT EXISTS pagos (
            id {pk},
            user_id BIGINT NOT NULL,
            username TEXT,
            nombre TEXT,
            file_id TEXT NOT NULL,
            chat_id BIGINT,
            fecha TEXT NOT NULL,
            estado TEXT NOT NULL DEFAULT 'pendiente',
            admin_que_decidio TEXT,
            fecha_decision TEXT
        )
        """
    )
    # Mensaje enviado a cada admin, para actualizarlos todos al decidir
    run(
        """
        CREATE TABLE IF NOT EXISTS pagos_mensajes (
            pago_id BIGINT NOT NULL,
            admin_id BIGINT NOT NULL,
            message_id BIGINT NOT NULL,
            PRIMARY KEY (pago_id, admin_id)
        )
        """
    )
    run(
        """
        CREATE TABLE IF NOT EXISTS accesos_pago (
            pago_id BIGINT PRIMARY KEY,
            user_id BIGINT NOT NULL,
            chat_id BIGINT NOT NULL,
            segundos BIGINT NOT NULL,
            estado TEXT NOT NULL DEFAULT 'pendiente',
            creada TEXT NOT NULL,
            activada TEXT
        )
        """
    )
    run(
        """
        CREATE TABLE IF NOT EXISTS enlaces_acceso (
            identificador TEXT PRIMARY KEY,
            pago_id BIGINT,
            user_id BIGINT NOT NULL,
            chat_id BIGINT NOT NULL,
            invite_link TEXT,
            creada TEXT NOT NULL,
            vence TEXT NOT NULL,
            estado TEXT NOT NULL DEFAULT 'pendiente',
            usado_por BIGINT,
            usado_en TEXT
        )
        """
    )
    run(
        "CREATE UNIQUE INDEX IF NOT EXISTS enlaces_acceso_pago_pendiente_unico "
        "ON enlaces_acceso (pago_id) "
        "WHERE pago_id IS NOT NULL AND estado = 'pendiente'"
    )
    run(
        "CREATE UNIQUE INDEX IF NOT EXISTS enlaces_personales_pendiente_unico "
        "ON enlaces_acceso (user_id, chat_id) "
        "WHERE pago_id IS NULL AND estado = 'pendiente'"
    )
    # Columnas que usa el bot de atención (migración simple: ignora si ya existen)
    for col in (
        "origen TEXT",
        "tipo TEXT",
        "plan_meses INTEGER",
        "plan_dias INTEGER",
        "metodo TEXT",
        "monto NUMERIC",
        "moneda TEXT",
        "motivo_rechazo TEXT",
        "foto BYTEA",
        "avisado_admins TEXT",
    ):
        try:
            run(f"ALTER TABLE pagos ADD COLUMN {col}")
        except Exception:
            pass
    run(
        f"""
        CREATE TABLE IF NOT EXISTS notificaciones (
            id {pk},
            user_id BIGINT NOT NULL,
            texto TEXT NOT NULL,
            botones TEXT,
            creada TEXT NOT NULL,
            estado TEXT NOT NULL DEFAULT 'pendiente',
            enviada_en TEXT,
            error TEXT
        )
        """
    )


def accesos_pago_pendientes(uid):
    return run(
        "SELECT a.*, c.alias, c.titulo FROM accesos_pago a "
        "JOIN canales c ON c.chat_id = a.chat_id "
        "WHERE a.user_id = ? AND a.estado = 'pendiente' AND c.activo = 1 "
        "ORDER BY a.creada, a.pago_id",
        (uid,),
        "all",
    )


async def crear_enlace_pago(context, pago_id):
    acceso = run(
        "SELECT * FROM accesos_pago WHERE pago_id = ? AND estado = 'pendiente'",
        (pago_id,),
        "one",
    )
    if not acceso:
        raise ValueError(f"No hay un acceso pendiente para el pago {pago_id}")

    anteriores = run(
        "SELECT identificador, invite_link, vence FROM enlaces_acceso "
        "WHERE pago_id = ? AND estado = 'pendiente'",
        (pago_id,),
        "all",
    )
    for anterior in anteriores:
        if anterior["invite_link"]:
            try:
                await context.bot.revoke_chat_invite_link(
                    acceso["chat_id"], anterior["invite_link"]
                )
            except TelegramError:
                if parse(anterior["vence"]) > ahora():
                    log.exception(
                        "No pude revocar el enlace anterior del pago %s", pago_id
                    )
                    raise
        run(
            "UPDATE enlaces_acceso SET estado = 'reemplazado', invite_link = NULL "
            "WHERE identificador = ? AND estado = 'pendiente'",
            (anterior["identificador"],),
        )

    identificador = "p-" + secrets.token_hex(12)
    creada = ahora()
    vence = creada + timedelta(seconds=VIGENCIA_ENLACE)
    enlace = await context.bot.create_chat_invite_link(
        acceso["chat_id"],
        name=identificador,
        member_limit=1,
        expire_date=int(vence.timestamp()),
    )
    try:
        run(
            "INSERT INTO enlaces_acceso "
            "(identificador, pago_id, user_id, chat_id, invite_link, creada, vence, estado) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'pendiente')",
            (
                identificador,
                pago_id,
                acceso["user_id"],
                acceso["chat_id"],
                enlace.invite_link,
                iso(creada),
                iso(vence),
            ),
        )
    except Exception:
        try:
            await context.bot.revoke_chat_invite_link(
                acceso["chat_id"], enlace.invite_link
            )
        except TelegramError:
            log.exception("No pude revocar un enlace no registrado del pago %s", pago_id)
        raise
    return enlace.invite_link


async def crear_enlace_personal(context, chat_id, uid):
    anteriores = run(
        "SELECT identificador, invite_link, vence FROM enlaces_acceso "
        "WHERE pago_id IS NULL AND user_id = ? AND chat_id = ? AND estado = 'pendiente'",
        (uid, chat_id),
        "all",
    )
    for anterior in anteriores:
        if anterior["invite_link"]:
            try:
                await context.bot.revoke_chat_invite_link(chat_id, anterior["invite_link"])
            except TelegramError:
                if parse(anterior["vence"]) > ahora():
                    log.exception("No pude revocar el enlace anterior de %s en %s", uid, chat_id)
                    raise
        run(
            "UPDATE enlaces_acceso SET estado = 'reemplazado', invite_link = NULL "
            "WHERE identificador = ? AND estado = 'pendiente'",
            (anterior["identificador"],),
        )

    identificador = "u-" + secrets.token_hex(12)
    creada = ahora()
    vence = creada + timedelta(seconds=VIGENCIA_ENLACE)
    enlace = await context.bot.create_chat_invite_link(
        chat_id,
        name=identificador,
        member_limit=1,
        expire_date=int(vence.timestamp()),
    )
    try:
        run(
            "INSERT INTO enlaces_acceso "
            "(identificador, user_id, chat_id, invite_link, creada, vence, estado) "
            "VALUES (?, ?, ?, ?, ?, ?, 'pendiente')",
            (identificador, uid, chat_id, enlace.invite_link, iso(creada), iso(vence)),
        )
    except Exception:
        try:
            await context.bot.revoke_chat_invite_link(chat_id, enlace.invite_link)
        except TelegramError:
            log.exception("No pude revocar un enlace no registrado de %s en %s", uid, chat_id)
        raise
    return enlace.invite_link


async def finalizar_enlace_personal(context, enlace, estado, uid=None):
    if enlace["invite_link"]:
        try:
            await context.bot.revoke_chat_invite_link(
                enlace["chat_id"], enlace["invite_link"]
            )
        except TelegramError as e:
            log.warning(
                "No pude revocar el enlace %s: %s", enlace["identificador"], e
            )
    usado = estado == "usado"
    run(
        "UPDATE enlaces_acceso SET estado = ?, invite_link = NULL, "
        "usado_por = ?, usado_en = ? WHERE identificador = ?",
        (
            estado,
            uid if usado else None,
            iso(ahora()) if usado else None,
            enlace["identificador"],
        ),
    )


async def entregar_enlace_pago(context, responder, acceso):
    try:
        url = await crear_enlace_pago(context, acceso["pago_id"])
    except TelegramError as e:
        log.error("No pude crear el enlace del pago %s: %s", acceso["pago_id"], e)
        await responder("No pude generar el enlace, intenta de nuevo en un momento.")
        return
    except Exception:
        log.exception("Error preparando el enlace del pago %s", acceso["pago_id"])
        await responder("No pude generar el enlace, intenta de nuevo en un momento.")
        return
    await responder(
        f"Tu pago fue aprobado para #{acceso['alias']}.\n"
        "Este enlace personal es de un solo uso y vence en "
        f"{texto_vigencia()}:\n{url}\n\n"
        "La membresía comienza cuando tu cuenta de Telegram entra al canal. "
        "No reenvíes el enlace."
    )


def fecha_seg(iso_s):
    return parse(iso_s).astimezone(LOCAL_TZ).strftime("%d/%m/%Y %H:%M:%S")


def texto_pago(p, canal=None):
    esc = html.escape
    user_txt = f"@{esc(p['username'])}" if p["username"] else "@Sin username"
    lineas = [
        "🔔 <b>Nuevo comprobante de pago</b>",
        "",
        f"👤 Usuario: {esc(p['nombre'] or '-')}",
        f"📛 Username: {user_txt}",
        f"🆔 ID: <a href=\"tg://user?id={p['user_id']}\">{p['user_id']}</a>",
        f"📅 Fecha: {fecha_seg(p['fecha'])}",
    ]
    if canal and (len(canales_activos()) > 1 or p.get("origen") == "atencion"):
        lineas.append(f"📺 Grupo: {esc(canal['titulo'] or '#' + canal['alias'])}")
    if p.get("plan_dias"):
        meses = p.get("plan_meses")
        plan = f"{meses} {'mes' if meses == 1 else 'meses'} " if meses else ""
        lineas.append(f"🗓 Plan: {plan}({p['plan_dias']} días)")
    if p.get("metodo"):
        lineas.append(f"💳 Método: {esc(NOMBRES_METODO.get(p['metodo'], p['metodo']))}")
    if p.get("monto") is not None:
        lineas.append(f"💰 Valor esperado: {esc(fmt_monto(p['monto'], p.get('moneda')))}")
    if p.get("chat_id") is not None:
        m = obtener(p["user_id"], p["chat_id"])
        if m and m["estado"] == "activo" and parse(m["vence"]) > ahora():
            lineas.append(f"⏳ Vence actualmente: {fecha_local(m['vence'])} (renovación)")
        elif m:
            cuando = f" el {fecha_local(m['expulsado_en'])}" if m.get("expulsado_en") else ""
            lineas.append(f"⏳ Membresía vencida{cuando} (reingreso)")
        else:
            lineas.append("⏳ Usuario nuevo en este grupo")
    if p.get("origen") == "atencion" and not p.get("foto"):
        lineas.append("⚠️ Este comprobante llegó sin foto")
    lineas += [
        "",
        "💡 Revisa el comprobante y decide si aprobar o rechazar.",
    ]
    return "\n".join(lineas)


async def pago(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin: igual que antes (/pago ID [Nombre] [#alias]). Usuario: inicia el envío del comprobante."""
    user = update.effective_user
    if user and user.id in ADMIN_IDS:
        return await pago_admin(update, context)
    if update.effective_chat.type != "private":
        await update.message.reply_text("Escríbeme por privado para enviar tu comprobante.")
        return
    alias, _ = separar_alias(context.args)
    activos = canales_activos()
    if not activos:
        await update.message.reply_text("Por ahora no hay canales disponibles. Avisa al administrador.")
        return
    if alias or len(activos) == 1:
        canal, err = elegir_canal(alias)
        if err:
            await update.message.reply_text("Ese canal no existe. Usa /pago sin alias para elegir.")
            return
        await pedir_comprobante(update.message, context, canal)
        return
    botones = [
        [InlineKeyboardButton(c["titulo"] or f"#{c['alias']}", callback_data=f"pagocanal_{c['chat_id']}")]
        for c in activos
    ]
    await update.message.reply_text(
        "¿Para qué canal es tu pago?", reply_markup=InlineKeyboardMarkup(botones)
    )


async def pedir_comprobante(message, context, canal):
    context.user_data["pago_canal"] = canal["chat_id"]
    await message.reply_text(
        f"Envía ahora la foto del comprobante de pago (Nequi) para {canal['titulo'] or '#' + canal['alias']}."
    )


async def pago_canal_boton(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    canal = canal_activo(int(q.data.split("_", 1)[1]))
    if not canal:
        await q.message.reply_text("Ese canal ya no está disponible.")
        return
    await pedir_comprobante(q.message, context, canal)


async def recibir_comprobante(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or user.id in ADMIN_IDS:
        return
    chat_id = context.user_data.get("pago_canal")
    if chat_id is None:
        await update.message.reply_text("Para enviar un comprobante usa primero /pago.")
        return
    canal = canal_activo(chat_id)
    if not canal:
        context.user_data.pop("pago_canal", None)
        await update.message.reply_text("Ese canal ya no está disponible. Usa /pago de nuevo.")
        return

    file_id = update.message.photo[-1].file_id
    fila = run(
        "INSERT INTO pagos (user_id, username, nombre, file_id, chat_id, fecha, estado) "
        "VALUES (?, ?, ?, ?, ?, ?, 'pendiente') RETURNING id",
        (user.id, user.username, user.full_name, file_id, chat_id, iso(ahora())),
        "one",
    )
    pago_id = fila["id"]
    await update.message.reply_text("Comprobante recibido, en revisión")

    p = run("SELECT * FROM pagos WHERE id = ?", (pago_id,), "one")
    enviados = await enviar_pago_a_admins(context, p, canal)
    log.info("Comprobante %s de %s enviado a %s admin(s)", pago_id, user.id, enviados)
    if not enviados:
        await update.message.reply_text(
            "No pude avisar a los administradores. Contáctalos directamente."
        )


def teclado_decision(pago_id):
    return InlineKeyboardMarkup(
        [[
            InlineKeyboardButton("✅ Aprobar", callback_data=f"aprobar_{pago_id}"),
            InlineKeyboardButton("❌ Rechazar", callback_data=f"rechazar_{pago_id}"),
        ]]
    )


def teclado_motivos(pago_id):
    filas = [
        [InlineKeyboardButton(m, callback_data=f"motivo_{pago_id}_{i}")]
        for i, m in enumerate(MOTIVOS_RECHAZO)
    ]
    filas.append([InlineKeyboardButton("✍️ Otro (escribir motivo)", callback_data=f"motivo_{pago_id}_otro")])
    filas.append([InlineKeyboardButton("↩️ Volver", callback_data=f"volver_{pago_id}")])
    return InlineKeyboardMarkup(filas)


async def enviar_pago_a_admins(context, p, canal):
    """Envía el comprobante a cada administrador con Aprobar y Rechazar. Devuelve cuántos lo recibieron."""
    pago_id = p["id"]
    caption = texto_pago(p, canal)
    teclado = teclado_decision(pago_id)
    foto = p.get("foto")
    if p.get("origen") == "atencion":
        # El file_id del bot de atención no sirve aquí: se envían los bytes guardados.
        foto = bytes(foto) if foto else None
    else:
        foto = p["file_id"]
    enviados = 0
    for adm in ADMIN_IDS:
        try:
            if foto:
                m = await context.bot.send_photo(
                    adm, foto, caption=caption, parse_mode="HTML", reply_markup=teclado
                )
                if isinstance(foto, bytes) and m.photo:
                    foto = m.photo[-1].file_id  # para los demás admins se reutiliza
            else:
                m = await context.bot.send_message(
                    adm, caption, parse_mode="HTML", reply_markup=teclado
                )
            run(
                "INSERT INTO pagos_mensajes (pago_id, admin_id, message_id) VALUES (?, ?, ?)",
                (pago_id, adm, m.message_id),
            )
            enviados += 1
        except TelegramError as e:
            log.warning("No pude enviar el comprobante %s al admin %s: %s", pago_id, adm, e)
    return enviados


async def revisar_pagos_atencion(context: ContextTypes.DEFAULT_TYPE):
    """Busca comprobantes nuevos del bot de atención y los envía a los administradores."""
    while True:
        # Se marca antes de enviar para que un mismo pago no salga dos veces
        p = run(
            "UPDATE pagos SET avisado_admins = ? WHERE id = ("
            "SELECT id FROM pagos WHERE origen = 'atencion' AND estado = 'pendiente' "
            "AND avisado_admins IS NULL ORDER BY id LIMIT 1) RETURNING *",
            (iso(ahora()),),
            "one",
        )
        if not p:
            return
        canal = canal_activo(p["chat_id"]) if p["chat_id"] is not None else None
        if not canal:
            log.warning("Pago %s para un canal inactivo (%s)", p["id"], p["chat_id"])
        enviados = await enviar_pago_a_admins(context, p, canal)
        log.info("Comprobante %s (bot de atención) enviado a %s admin(s)", p["id"], enviados)
        if not enviados:
            run("UPDATE pagos SET avisado_admins = NULL WHERE id = ?", (p["id"],))
            return  # se reintenta en la próxima revisión


async def editar_aviso(context, chat_id, message_id, texto, reply_markup=None):
    """Edita el aviso de un pago, sea foto con pie o mensaje de texto."""
    try:
        await context.bot.edit_message_caption(
            chat_id=chat_id, message_id=message_id,
            caption=texto, parse_mode="HTML", reply_markup=reply_markup,
        )
    except TelegramError as e:
        if "no caption" in str(e).lower() or "there is no" in str(e).lower():
            await context.bot.edit_message_text(
                texto, chat_id=chat_id, message_id=message_id,
                parse_mode="HTML", reply_markup=reply_markup,
            )
        else:
            raise


async def decidir_pago(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Botones del aviso: aprobar, rechazar (muestra motivos), volver y motivo."""
    q = update.callback_query
    admin = q.from_user
    if admin.id not in ADMIN_IDS:
        await q.answer("No tienes permiso.", show_alert=True)
        return
    partes = q.data.split("_")
    accion, pago_id = partes[0], int(partes[1])
    p = run("SELECT * FROM pagos WHERE id = ?", (pago_id,), "one")
    if not p:
        await q.answer("Pago no encontrado.", show_alert=True)
        return
    if p["estado"] != "pendiente":
        await q.answer("Este pago ya fue procesado.", show_alert=True)
        return

    if accion == "rechazar":
        await q.answer()
        await q.edit_message_reply_markup(reply_markup=teclado_motivos(pago_id))
        return
    if accion == "volver":
        await q.answer()
        await q.edit_message_reply_markup(reply_markup=teclado_decision(pago_id))
        return
    if accion == "motivo":
        clave = partes[2]
        if clave == "otro":
            context.user_data["motivo_otro"] = pago_id
            await q.answer()
            await q.message.reply_text(
                f"Escribe el motivo del rechazo del pago {pago_id}. "
                "Se lo enviaré tal cual al usuario. Escribe /cancelar para no rechazarlo."
            )
            return
        try:
            motivo = MOTIVOS_RECHAZO[int(clave)]
        except (ValueError, IndexError):
            await q.answer("Motivo no válido.", show_alert=True)
            return
        aviso = await aplicar_decision(context, admin, p, "rechazado", motivo)
        await q.answer(aviso, show_alert=aviso not in ("Aprobado", "Rechazado"))
        return
    # aprobar
    aviso = await aplicar_decision(context, admin, p, "aprobado")
    await q.answer(aviso, show_alert=aviso not in ("Aprobado", "Rechazado"))


async def motivo_escrito(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Texto que escribe un admin después de elegir 'Otro' como motivo de rechazo."""
    pago_id = context.user_data.pop("motivo_otro", None)
    if pago_id is None:
        return
    motivo = (update.message.text or "").strip()[:300]
    if not motivo:
        context.user_data["motivo_otro"] = pago_id
        await update.message.reply_text("Escribe el motivo en un mensaje de texto.")
        return
    p = run("SELECT * FROM pagos WHERE id = ?", (pago_id,), "one")
    if not p or p["estado"] != "pendiente":
        await update.message.reply_text("Ese pago ya fue procesado.")
        return
    aviso = await aplicar_decision(context, update.effective_user, p, "rechazado", motivo)
    await update.message.reply_text(
        f"Pago {pago_id} rechazado. Motivo: {motivo}" if aviso == "Rechazado" else aviso
    )


async def cancelar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        return
    if context.user_data.pop("motivo_otro", None) is not None:
        await update.message.reply_text("Listo, no rechacé el pago. Sigue pendiente.")
    else:
        await update.message.reply_text("No había nada que cancelar.")


async def aplicar_decision(context, admin, p, nuevo, motivo=None):
    """Aprueba o rechaza un pago. Devuelve un texto corto para mostrar al admin."""
    pago_id = p["id"]
    ahora_iso = iso(ahora())
    # Decisión atómica: solo una persona la consigue, aunque pulsen a la vez
    ganado = run(
        "UPDATE pagos SET estado = ?, admin_que_decidio = ?, fecha_decision = ?, "
        "motivo_rechazo = ? WHERE id = ? AND estado = 'pendiente' RETURNING id",
        (nuevo, f"{admin.full_name} ({admin.id})", ahora_iso, motivo, pago_id),
        "one",
    )
    if not ganado:
        return "Este pago ya fue procesado."

    def deshacer():
        run(
            "UPDATE pagos SET estado = 'pendiente', admin_que_decidio = NULL, "
            "fecha_decision = NULL, motivo_rechazo = NULL WHERE id = ?",
            (pago_id,),
        )

    uid = p["user_id"]
    por_atencion = p.get("origen") == "atencion"
    dias = int(p.get("plan_dias") or DIAS_MEMBRESIA)
    canal = canal_activo(p["chat_id"]) if p["chat_id"] is not None else None
    nombre_canal = html.escape((canal["titulo"] or canal["alias"]) if canal else "")
    aviso_base = texto_pago(p, canal)  # antes de cambiar la membresía
    botones = None

    if nuevo == "aprobado":
        if not canal:
            deshacer()
            return "El canal de este pago ya no está disponible."
        try:
            miembro = await context.bot.get_chat_member(canal["chat_id"], uid)
        except TelegramError as e:
            log.error("No pude comprobar la membresía de %s: %s", uid, e)
            deshacer()
            return "No pude comprobar si el usuario ya está en el canal. Intenta de nuevo."

        if miembro.status in ("member", "administrator", "creator"):
            try:
                vence = registrar(uid, canal["chat_id"], p["nombre"], dias)
            except Exception:
                log.exception("Error renovando el pago %s", pago_id)
                deshacer()
                return "Error al renovar la membresía. Intenta de nuevo."
            log.info("Pago %s aprobado por %s: +%s días para %s en %s", pago_id, admin.id, dias, uid, canal["alias"])
            texto = (
                f"✅ Tu pago fue aprobado. Tu membresía de <b>{nombre_canal}</b> "
                f"se renovó por {dias} días y vence el {fecha_local(vence)}."
            )
            botones = [[["Menú principal", "m"]]]
        else:
            try:
                run(
                    "INSERT INTO accesos_pago "
                    "(pago_id, user_id, chat_id, segundos, estado, creada) "
                    "VALUES (?, ?, ?, ?, 'pendiente', ?)",
                    (pago_id, uid, canal["chat_id"], dias * 86400, iso(ahora())),
                )
                url = await crear_enlace_pago(context, pago_id)
            except Exception:
                log.exception("Error creando el enlace de acceso del pago %s", pago_id)
                run("DELETE FROM accesos_pago WHERE pago_id = ?", (pago_id,))
                deshacer()
                return "Error al crear el enlace. Intenta de nuevo."
            vence_enlace = fecha_local(iso(ahora() + timedelta(seconds=VIGENCIA_ENLACE)))
            log.info("Pago %s aprobado por %s: enlace para %s en %s (%s días)", pago_id, admin.id, uid, canal["alias"], dias)
            texto = (
                f"✅ Tu pago fue aprobado. Entra a <b>{nombre_canal}</b> con este enlace "
                f"personal. Sirve una sola vez, solo para tu cuenta, y vence el {vence_enlace}.\n\n"
                f"{url}\n\n"
                f"Tu membresía de {dias} días empieza cuando entres al grupo. No reenvíes el enlace: "
                "si lo usa otra cuenta, será expulsada."
            )
            if not por_atencion:
                texto += " Si vence, escribe /enlace para recibir otro."
            botones = [[["Entrar al grupo", f"url:{url}"]], [["Menú principal", "m"]]]
        etiqueta_dec = "✅ Aprobado"
    else:
        log.info("Pago %s rechazado por %s: %s", pago_id, admin.id, motivo)
        m = obtener(uid, p["chat_id"]) if p["chat_id"] is not None else None
        extra = ""
        if m and m["estado"] == "activo" and parse(m["vence"]) > ahora():
            extra = f"\nTu membresía actual sigue vigente hasta el {fecha_local(m['vence'])}."
        texto = (
            "❌ Tu comprobante fue rechazado."
            + (f"\nMotivo: <b>{html.escape(motivo)}</b>" if motivo else "")
            + extra
            + "\n\nPuedes enviar un comprobante nuevo cuando quieras."
        )
        if not por_atencion:
            texto += " Usa /pago."
        botones = [[["Enviar otro comprobante", "ec"]], [["Menú principal", "m"]]]
        etiqueta_dec = "❌ Rechazado"

    avisado = await avisar_usuario(context, uid, texto, botones, por_atencion=por_atencion)

    resultado = f"{etiqueta_dec} por {html.escape(admin.full_name)} el {fecha_seg(ahora_iso)}"
    if motivo:
        resultado += f"\nMotivo: {html.escape(motivo)}"
    if not avisado:
        resultado += "\n⚠️ No pude avisar al usuario (¿bloqueó el bot?)."
    elif por_atencion:
        resultado += "\n📨 El bot de atención le entregará el aviso."
    caption = aviso_base + "\n\n" + resultado
    destinos = run("SELECT admin_id, message_id FROM pagos_mensajes WHERE pago_id = ?", (pago_id,), "all")
    for d in destinos:
        try:
            await editar_aviso(context, d["admin_id"], d["message_id"], caption, None)
        except TelegramError as e:
            log.warning("No pude editar el mensaje del pago %s al admin %s: %s", pago_id, d["admin_id"], e)
    return "Aprobado" if nuevo == "aprobado" else "Rechazado"


async def revocar_enlaces_acceso_pago(context, accesos, enlace_usado, uid):
    for acceso in accesos:
        enlaces = run(
            "SELECT identificador, invite_link FROM enlaces_acceso "
            "WHERE pago_id = ? AND estado = 'pendiente'",
            (acceso["pago_id"],),
            "all",
        )
        for enlace in enlaces:
            if enlace["invite_link"]:
                try:
                    await context.bot.revoke_chat_invite_link(
                        acceso["chat_id"], enlace["invite_link"]
                    )
                except TelegramError as e:
                    log.warning(
                        "No pude revocar el enlace %s del pago %s: %s",
                        enlace["identificador"],
                        acceso["pago_id"],
                        e,
                    )
            estado = "usado" if enlace["identificador"] == enlace_usado else "revocado"
            run(
                "UPDATE enlaces_acceso SET estado = ?, invite_link = NULL, "
                "usado_por = ?, usado_en = ? WHERE identificador = ?",
                (
                    estado,
                    uid if estado == "usado" else None,
                    iso(ahora()) if estado == "usado" else None,
                    enlace["identificador"],
                ),
            )
    if enlace_usado:
        run(
            "UPDATE enlaces_acceso SET estado = 'usado', invite_link = NULL, "
            "usado_por = ?, usado_en = ? WHERE identificador = ?",
            (uid, iso(ahora()), enlace_usado),
        )


async def procesar_entrada_acceso(context, cm, canal, user):
    invitacion = getattr(cm, "invite_link", None)
    identificador = getattr(invitacion, "name", None) if invitacion else None
    url_invitacion = getattr(invitacion, "invite_link", None) if invitacion else None
    enlace = None
    if identificador:
        enlace = run(
            "SELECT e.*, a.estado AS estado_acceso FROM enlaces_acceso e "
            "LEFT JOIN accesos_pago a ON a.pago_id = e.pago_id "
            "WHERE e.identificador = ?",
            (identificador,),
            "one",
        )
    if not enlace and url_invitacion:
        enlace = run(
            "SELECT e.*, a.estado AS estado_acceso FROM enlaces_acceso e "
            "LEFT JOIN accesos_pago a ON a.pago_id = e.pago_id "
            "WHERE e.invite_link = ?",
            (url_invitacion,),
            "one",
        )
    if not enlace and identificador and re.fullmatch(r"[pu]-[0-9a-f]{24}", identificador):
        removido = await sacar_del_canal(context, cm.chat.id, user.id)
        if url_invitacion:
            try:
                await context.bot.revoke_chat_invite_link(cm.chat.id, url_invitacion)
            except TelegramError as e:
                log.warning("No pude revocar un enlace de pago sin registro: %s", e)
        await avisar_admins(
            context,
            f"Se usó un enlace de pago sin registro en #{canal['alias']} por "
            f"{user.full_name} ({user.id})."
            + ("" if removido else " No pude expulsar a la persona; requiere revisión manual."),
        )
        return True
    if enlace:
        identificador = enlace["identificador"]

    if enlace and (
        enlace["chat_id"] != cm.chat.id or enlace["user_id"] != user.id
    ):
        removido = await sacar_del_canal(context, cm.chat.id, user.id)
        url = enlace["invite_link"] or url_invitacion
        if url:
            try:
                await context.bot.revoke_chat_invite_link(enlace["chat_id"], url)
            except TelegramError as e:
                log.warning(
                    "No pude revocar el enlace usado por la cuenta incorrecta: %s", e
                )
        run(
            "UPDATE enlaces_acceso SET estado = 'rechazado', invite_link = NULL, "
            "usado_por = ?, usado_en = ? "
            "WHERE identificador = ?",
            (user.id, iso(ahora()), identificador),
        )
        log.warning(
            "Enlace %s usado por una cuenta no autorizada: %s (%s)",
            identificador,
            user.full_name,
            user.id,
        )
        await avisar_admins(
            context,
            f"Enlace de acceso {identificador} usado por una cuenta "
            f"no autorizada en #{canal['alias']}: {user.full_name} ({user.id})."
            + ("" if removido else " No pude expulsarla; requiere revisión manual."),
        )
        acceso = (
            run(
                "SELECT * FROM accesos_pago WHERE pago_id = ? AND estado = 'pendiente'",
                (enlace["pago_id"],),
                "one",
            )
            if enlace["pago_id"] is not None
            else obtener(enlace["user_id"], enlace["chat_id"])
        )
        if acceso:
            try:
                if enlace["pago_id"] is not None:
                    url_nuevo = await crear_enlace_pago(context, acceso["pago_id"])
                    destino = acceso["user_id"]
                elif acceso["estado"] == "activo" and parse(acceso["vence"]) > ahora():
                    url_nuevo = await crear_enlace_personal(
                        context, enlace["chat_id"], enlace["user_id"]
                    )
                    destino = enlace["user_id"]
                else:
                    url_nuevo = None
                    destino = None
                if url_nuevo and destino is not None:
                    await avisar_usuario(
                        context,
                        destino,
                        "El enlace anterior fue usado por otra cuenta, que ya fue expulsada. "
                        f"Este es tu nuevo enlace personal (un solo uso, vence en "
                        f"{texto_vigencia()}):\n{url_nuevo}",
                        [[["Entrar al grupo", f"url:{url_nuevo}"]]],
                    )
            except TelegramError as e:
                log.error(
                    "No pude reenviar un enlace de reemplazo para %s: %s",
                    identificador,
                    e,
                )
                await avisar_admins(
                    context,
                    f"No pude reenviar el enlace {identificador}. "
                    "El usuario puede pedir otro con /enlace.",
                )
            except Exception:
                log.exception(
                    "Error reenviando el enlace de reemplazo %s", identificador
                )
                await avisar_admins(
                    context,
                    f"No pude reenviar el enlace {identificador}. "
                    "El usuario puede pedir otro con /enlace.",
                )
        return True

    if enlace and enlace["pago_id"] is None:
        membresia = obtener(user.id, cm.chat.id)
        if (
            not membresia
            or membresia["estado"] != "activo"
            or parse(membresia["vence"]) <= ahora()
        ):
            removido = await sacar_del_canal(context, cm.chat.id, user.id)
            await finalizar_enlace_personal(context, enlace, "rechazado")
            await avisar_admins(
                context,
                f"Enlace personal sin membresía vigente usado por {user.full_name} "
                f"({user.id}) en #{canal['alias']}."
                + ("" if removido else " No pude expulsarlo; requiere revisión manual."),
            )
            return True
        await finalizar_enlace_personal(context, enlace, "usado", user.id)
        log.info(
            "Enlace personal %s usado por %s (%s) en %s",
            identificador,
            user.full_name,
            user.id,
            canal["alias"],
        )
        return True

    if enlace and enlace["estado_acceso"] != "pendiente":
        return False

    accesos = run(
        "SELECT * FROM accesos_pago WHERE user_id = ? AND chat_id = ? "
        "AND estado = 'pendiente' ORDER BY creada, pago_id",
        (user.id, cm.chat.id),
        "all",
    )
    if not accesos:
        return False
    if enlace and enlace["pago_id"] not in {a["pago_id"] for a in accesos}:
        return False

    segundos = sum(int(a["segundos"]) for a in accesos)
    try:
        vence = registrar_td(
            user.id, cm.chat.id, user.full_name, timedelta(seconds=segundos)
        )
    except Exception:
        log.exception("No pude activar el acceso aprobado para %s (%s)", user.full_name, user.id)
        removido = await sacar_del_canal(context, cm.chat.id, user.id)
        await avisar_admins(
            context,
            f"Error al activar el acceso aprobado de {user.full_name} ({user.id}) "
            f"en #{canal['alias']}."
            + ("" if removido else " No pude expulsarlo; requiere revisión manual."),
        )
        return True

    for acceso in accesos:
        run(
            "UPDATE accesos_pago SET estado = 'activado', activada = ? "
            "WHERE pago_id = ? AND estado = 'pendiente'",
            (iso(ahora()), acceso["pago_id"]),
        )
    enlace_usado = identificador if enlace and enlace["pago_id"] in {
        a["pago_id"] for a in accesos
    } else None
    await revocar_enlaces_acceso_pago(context, accesos, enlace_usado, user.id)

    pagos = ", ".join(str(a["pago_id"]) for a in accesos)
    log.info(
        "Acceso de pago(s) %s activado para %s (%s) en %s",
        pagos,
        user.full_name,
        user.id,
        canal["alias"],
    )
    await avisar_admins(
        context,
        f"Acceso de pago(s) {pagos} activado en #{canal['alias']}: "
        f"{user.full_name} ({user.id}). Vence {fecha_local(vence)}.",
    )
    await avisar_usuario(
        context,
        user.id,
        f"✅ Ya estás dentro de <b>{html.escape(canal['titulo'] or canal['alias'])}</b>. "
        f"Tu membresía vence el {fecha_local(vence)}.",
        [[["Menú principal", "m"]]],
    )
    return True


# ---------- Entrada de nuevos miembros ----------
async def nuevo_miembro(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cm = update.chat_member
    if cm is None:
        return
    canal = canal_activo(cm.chat.id)
    if not canal:
        return
    chat_id = cm.chat.id
    antes = cm.old_chat_member.status
    despues = cm.new_chat_member.status
    user = cm.new_chat_member.user
    if user.is_bot or user.id in ADMIN_IDS:
        return
    if not (antes in ("left", "kicked") and despues == "member"):
        return
    if await procesar_entrada_acceso(context, cm, canal, user):
        return

    nombre = user.full_name
    fila = obtener(user.id, chat_id)
    donde = f"#{canal['alias']}"

    # Ya estaba expulsado por vencimiento: no se regalan 30 días al volver a entrar
    if fila and fila["estado"] == "expulsado":
        log.info("Reingreso sin renovar: %s (%s) en %s", nombre, user.id, donde)
        await sacar_del_canal(context, chat_id, user.id)
        await avisar_usuario(
            context,
            user.id,
            f"Tu membresía de {html.escape(canal['titulo'] or canal['alias'])} venció. "
            + como_renovar(user.id),
            [[["Renovar", "g"]]],
        )
        await avisar_admins(
            context,
            f"Reingreso sin renovar en {donde}, expulsado de nuevo: {nombre} ({user.id}).",
        )
        return

    # Ya tiene membresía vigente
    if fila and fila["estado"] == "activo" and parse(fila["vence"]) > ahora():
        log.info("Usuario %s ya estaba registrado en %s", user.id, donde)
        return

    if not AUTO_REGISTRO:
        await avisar_admins(
            context, f"Entró sin membresía registrada a {donde}: {nombre} ({user.id})."
        )
        return

    vence = registrar(user.id, chat_id, nombre, DIAS_MEMBRESIA, sumar=False)
    log.info("Nuevo miembro: %s (%s) en %s", nombre, user.id, donde)
    await avisar_admins(
        context,
        f"Nuevo miembro registrado en {donde}: {nombre} ({user.id}). "
        f"Vence {fecha_local(vence)}.",
    )


# ---------- Temporizador: recordatorios y expulsión ----------
async def revisar(context: ContextTypes.DEFAULT_TYPE):
    run(
        "UPDATE enlaces_acceso SET estado = 'expirado', invite_link = NULL "
        "WHERE estado = 'pendiente' AND vence <= ?",
        (iso(ahora()),),
    )
    filas = run(
        SQL_MEMB.replace("LEFT JOIN", "JOIN")
        + "WHERE m.estado = 'activo' AND c.activo = 1",
        (),
        "all",
    )
    ahora_ = ahora()

    for f in filas:
        uid = f["user_id"]
        chat_id = f["chat_id"]
        canal = etiqueta(f)
        nombre = f["nombre"] or uid
        restante = (parse(f["vence"]) - ahora_).total_seconds()

        # Vencido: expulsar
        if restante <= 0:
            if await sacar_del_canal(context, chat_id, uid):
                run(
                    "UPDATE membresias SET estado = 'expulsado', expulsado_en = ? "
                    "WHERE user_id = ? AND chat_id = ?",
                    (iso(ahora()), uid, chat_id),
                )
                log.info("EXPULSIÓN EXITOSA: %s (%s) de %s", nombre, uid, canal)
                await avisar_usuario(
                    context,
                    uid,
                    f"Tu membresía de {html.escape(canal)} venció y saliste del grupo. "
                    + como_renovar(uid),
                    [[["Renovar", "g"]]],
                )
                await avisar_admins(
                    context, f"Expulsado por vencimiento de {canal}: {nombre} ({uid})."
                )
            continue

        # Recordatorios (cada uno se envía una sola vez)
        enviados = {x for x in f["recordatorios"].split(",") if x}
        # Duración total de esta membresía: no avisar "vence en 5 días" si dura menos
        total = None
        if f.get("ultimo_pago"):
            total = (parse(f["vence"]) - parse(f["ultimo_pago"])).total_seconds()
        alcanzados = [
            d
            for d in REMINDER_DAYS
            if restante <= d * 86400
            and str(d) not in enviados
            and (total is None or d * 86400 < total)
        ]
        if not alcanzados:
            continue
        enviados.update(str(d) for d in alcanzados)
        run(
            "UPDATE membresias SET recordatorios = ? WHERE user_id = ? AND chat_id = ?",
            (",".join(sorted(enviados)), uid, chat_id),
        )
        faltan = tiempo_restante(f["vence"])
        log.info("ACCIÓN: recordatorio a %s (%s) de %s, quedan %s", nombre, uid, canal, faltan)
        await avisar_usuario(
            context,
            uid,
            f"⏰ Tu membresía de {html.escape(canal)} vence en {faltan} "
            f"({fecha_local(f['vence'])}). " + como_renovar(uid),
            [[["Renovar", "g"]]],
        )


async def error_handler(update, context: ContextTypes.DEFAULT_TYPE):
    log.error("Error: %s", context.error)


def main():
    init_db()
    init_pagos()
    builder = Application.builder().token(TOKEN).post_init(post_init)
    if TELEGRAM_API_PROXY:
        builder = builder.base_url(TELEGRAM_API_PROXY + "/bot")
        log.info("Usando proxy para la API de Telegram")
    app = builder.build()

    for nombre, fn in [
        ("start", start), ("miid", miid), ("tiempo", tiempo), ("ayuda", ayuda),
        ("canales", canales), ("addcanal", addcanal), ("quitarcanal", quitarcanal),
        ("agregar", agregar), ("pago", pago), ("estado", estado), ("lista", lista),
        ("usuarios", usuarios), ("vencer", vencer), ("quitar", quitar),
        ("llave", llave), ("llaves", llaves), ("revocar", revocar),
        ("canjear", canjear), ("enlace", enlace), ("importar", importar),
    ]:
        app.add_handler(CommandHandler(nombre, fn))
    app.add_handler(CallbackQueryHandler(llave_boton, pattern=r"^llave:"))
    app.add_handler(CallbackQueryHandler(enlace_boton, pattern=r"^enl:"))
    app.add_handler(CallbackQueryHandler(acceso_pendiente_boton, pattern=r"^acc:\d+$"))
    app.add_handler(CallbackQueryHandler(importar_boton, pattern=r"^imp:"))
    app.add_handler(
        MessageHandler(filters.Document.ALL & filters.CaptionRegex(r"^/importar"), importar)
    )
    app.add_handler(CallbackQueryHandler(pago_canal_boton, pattern=r"^pagocanal_-?\d+$"))
    app.add_handler(
        CallbackQueryHandler(
            decidir_pago, pattern=r"^((aprobar|rechazar|volver)_\d+|motivo_\d+_(\d+|otro))$"
        )
    )
    app.add_handler(CommandHandler("cancelar", cancelar))
    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE & filters.User(list(ADMIN_IDS)),
            motivo_escrito,
        )
    )
    app.add_handler(MessageHandler(filters.PHOTO & filters.ChatType.PRIVATE, recibir_comprobante))
    app.add_handler(ChatMemberHandler(nuevo_miembro, ChatMemberHandler.CHAT_MEMBER))
    app.add_handler(ChatMemberHandler(canal_cambio, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_error_handler(error_handler)

    app.job_queue.run_repeating(revisar, interval=REVISION_SEGUNDOS, first=10)
    app.job_queue.run_repeating(revisar_pagos_atencion, interval=REVISION_PAGOS, first=15)

    log.info("Bot en marcha...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
