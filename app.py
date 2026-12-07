import os
import uuid
import base64
from io import BytesIO
from datetime import datetime, timedelta, timezone
from functools import wraps

from flask import (
    Flask, render_template, request, redirect, url_for, session, flash,
    send_from_directory
)
from pymongo import MongoClient, ASCENDING
from pymongo.errors import DuplicateKeyError, PyMongoError
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.middleware.proxy_fix import ProxyFix
from bson.objectid import ObjectId
from dotenv import load_dotenv
import qrcode

load_dotenv()

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

DATABASE_MODE = os.getenv("DATABASE_MODE", "auto").strip().lower()
MONGO_URI = os.getenv("MONGO_URI", "").strip()
MONGO_DB = os.getenv("MONGO_DB", "biblioteca_db").strip() or "biblioteca_db"
IS_LOCAL = DATABASE_MODE == "local" or (DATABASE_MODE == "auto" and not MONGO_URI)
if DATABASE_MODE not in {"auto", "local", "mongo"}:
    raise RuntimeError("DATABASE_MODE debe ser auto, local o mongo.")
if DATABASE_MODE == "mongo" and not MONGO_URI:
    raise RuntimeError("Falta MONGO_URI. Configura la variable privada de MongoDB Atlas.")
if not IS_LOCAL and not MONGO_URI:
    raise RuntimeError("Falta MONGO_URI para el modo MongoDB.")

if IS_LOCAL:
    from local_store import LocalMongoClient
    client = LocalMongoClient()
    db = client.get_database(MONGO_DB)
else:
    client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=12000, tz_aware=True)
    db = client.get_database(MONGO_DB)

COOKIE_SECURE = os.getenv("COOKIE_SECURE", "false").lower() == "true" and not IS_LOCAL
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=COOKIE_SECURE,
    PERMANENT_SESSION_LIFETIME=timedelta(days=7),
)

secret_key = os.getenv("SECRET_KEY", "").strip()
if not secret_key:
    if not IS_LOCAL:
        raise RuntimeError("Falta SECRET_KEY en producción. Configúrala en Render.")
    instance_dir = os.path.join(app.root_path, "instance")
    os.makedirs(instance_dir, exist_ok=True)
    key_path = os.path.join(instance_dir, "local_secret_key.txt")
    try:
        with open(key_path, "r", encoding="utf-8") as key_file:
            secret_key = key_file.read().strip()
    except FileNotFoundError:
        secret_key = ""
    if not secret_key:
        secret_key = uuid.uuid4().hex + uuid.uuid4().hex
        with open(key_path, "w", encoding="utf-8") as key_file:
            key_file.write(secret_key)
app.secret_key = secret_key

APP_BASE_URL = (os.getenv("APP_BASE_URL") or os.getenv("RENDER_EXTERNAL_URL", "")).strip().rstrip("/")
ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "brocoly").strip().lower() or "brocoly"
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "4" if IS_LOCAL else "").strip()

MINUTOS_EXPIRACION = 5

def ahora():
    return datetime.now(timezone.utc)


def fecha_iso_utc(valor):
    if valor.tzinfo is None:
        valor = valor.replace(tzinfo=timezone.utc)
    return valor.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

def qr_data_uri(texto):
    imagen = qrcode.make(texto)
    buffer = BytesIO()
    imagen.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def url_cupon_publica(codigo):
    ruta = url_for("cupon_publico", codigo=codigo)
    return f"{APP_BASE_URL}{ruta}" if APP_BASE_URL else url_for("cupon_publico", codigo=codigo, _external=True)


def saldo_cupones(usuario_id):
    usuario = db.usuarios.find_one({"_id": ObjectId(str(usuario_id))})
    return int((usuario or {}).get("cupones_devolucion", 0) or 0)


def canjear_cupon(codigo, usuario_id):
    """Canje atómico: un QR por cuenta, con cupos y créditos acumulables."""
    codigo = codigo.strip().upper()
    uid = ObjectId(str(usuario_id))
    cupon = db.cupones.find_one({"codigo": codigo, "activo": True})
    if not cupon:
        return False, "Este cupón no existe o está desactivado."
    instante = ahora()
    vence = cupon.get("expira_en")
    if vence and vence <= instante:
        return False, "Este cupón ya venció."
    if db.canjes_cupones.find_one({"cupon_id": cupon["_id"], "usuario_id": uid}):
        return False, "Tu cuenta ya canjeó este QR. Los QR diferentes sí se acumulan."

    otorgados = max(1, int(cupon.get("cupones_por_canje", 1)))
    filtro_cupon = {
        "_id": cupon["_id"], "activo": True,
        "canjeos": {"$lt": int(cupon.get("max_canjeos", 1))},
        "$or": [{"expira_en": None}, {"expira_en": {"$gt": instante}}, {"expira_en": {"$exists": False}}],
    }
    try:
        with client.start_session() as mongo_session:
            with mongo_session.start_transaction():
                actualizado = db.cupones.update_one(filtro_cupon, {"$inc": {"canjeos": 1}}, session=mongo_session)
                if actualizado.modified_count != 1:
                    raise ValueError("Este QR agotó sus usos o ya venció.")
                db.canjes_cupones.insert_one({
                    "cupon_id": cupon["_id"], "codigo": codigo, "usuario_id": uid,
                    "nombre_cupon": cupon.get("nombre", "Devolución gratis"),
                    "cupones_otorgados": otorgados, "canjeado_en": ahora(),
                }, session=mongo_session)
                usuario_actualizado = db.usuarios.update_one(
                    {"_id": uid}, {"$inc": {"cupones_devolucion": otorgados}}, session=mongo_session
                )
                if usuario_actualizado.modified_count != 1:
                    raise ValueError("No se encontró tu cuenta para agregar el cupón.")
        return True, f"¡Cupón canjeado! Sumaste {otorgados} crédito(s) de devolución gratis."
    except DuplicateKeyError:
        return False, "Tu cuenta ya canjeó este QR. No se puede repetir."
    except ValueError as error:
        return False, str(error)


def registrar_devolucion(prestamo, usar_cupon=False):
    """Devuelve un préstamo una sola vez; descuenta un crédito si el admin lo aplica."""
    cupo_aplicado = False
    with client.start_session() as mongo_session:
        with mongo_session.start_transaction():
            cambio = db.prestamos.update_one(
                {"_id": prestamo["_id"], "estado": "activo"},
                {"$set": {"estado": "devuelto", "fecha_devolucion": ahora(), "cupon_devolucion_usado": False}},
                session=mongo_session,
            )
            if cambio.modified_count != 1:
                raise ValueError("Este préstamo ya fue devuelto o cambió de estado.")
            if usar_cupon:
                consumo = db.usuarios.update_one(
                    {"_id": prestamo["usuario_id"], "cupones_devolucion": {"$gt": 0}},
                    {"$inc": {"cupones_devolucion": -1}}, session=mongo_session,
                )
                if consumo.modified_count == 1:
                    db.prestamos.update_one(
                        {"_id": prestamo["_id"]},
                        {"$set": {"cupon_devolucion_usado": True, "beneficio_devolucion": "Devolución gratuita por cupón QR"}},
                        session=mongo_session,
                    )
                    cupo_aplicado = True
            db.libros.update_one(
                {"_id": prestamo["libro_id"]}, {"$inc": {"ejemplares_disponibles": 1}}, session=mongo_session
            )
            db.apartados.update_one(
                {"codigo_prestamo": prestamo.get("codigo_prestamo")}, {"$set": {"estado": "devuelto"}}, session=mongo_session
            )
    return cupo_aplicado

def init_db():
    db.usuarios.create_index([("email", ASCENDING)], unique=True)
    db.usuarios.create_index([("usuario_admin", ASCENDING)], unique=True, sparse=True)
    db.usuarios.create_index([("matricula", ASCENDING)], unique=True)
    db.libros.create_index([("titulo", ASCENDING)])
    db.apartados.create_index([("codigo_confirmacion", ASCENDING)])
    db.apartados.create_index([("usuario_id", ASCENDING)])
    db.apartados.create_index([("estado", ASCENDING), ("creado_en", ASCENDING)])
    db.prestamos.create_index([("usuario_id", ASCENDING)])
    db.prestamos.create_index([("codigo_prestamo", ASCENDING)], unique=True)
    db.cupones.create_index([("codigo", ASCENDING)], unique=True)
    db.canjes_cupones.create_index([("cupon_id", ASCENDING), ("usuario_id", ASCENDING)], unique=True)

    # Catálogo de muestra inicial: no se duplica si el equipo ya tiene libros propios.
    if db.libros.count_documents({}) == 0:
        libros_demo = [
            {"titulo": "El principito", "autor": "Antoine de Saint-Exupéry", "isbn": "9780156012195", "categoria": "Literatura", "portada_url": "https://covers.openlibrary.org/b/isbn/9780156012195-L.jpg", "ejemplares_total": 5},
            {"titulo": "Cien años de soledad", "autor": "Gabriel García Márquez", "isbn": "9780307474728", "categoria": "Literatura", "portada_url": "https://covers.openlibrary.org/b/isbn/9780307474728-L.jpg", "ejemplares_total": 4},
            {"titulo": "Don Quijote de la Mancha", "autor": "Miguel de Cervantes", "isbn": "9788420412146", "categoria": "Clásicos", "portada_url": "https://covers.openlibrary.org/b/isbn/9788420412146-L.jpg", "ejemplares_total": 3},
            {"titulo": "La tregua", "autor": "Mario Benedetti", "isbn": "9789974958082", "categoria": "Literatura", "portada_url": "https://covers.openlibrary.org/b/isbn/9789974958082-L.jpg", "ejemplares_total": 3},
            {"titulo": "Coraline", "autor": "Neil Gaiman", "isbn": "9788420464488", "categoria": "Fantasía", "portada_url": "https://covers.openlibrary.org/b/isbn/9788420464488-L.jpg", "ejemplares_total": 3},
            {"titulo": "Mujercitas", "autor": "Louisa May Alcott", "isbn": "9788491050197", "categoria": "Clásicos", "portada_url": "https://covers.openlibrary.org/b/isbn/9788491050197-L.jpg", "ejemplares_total": 2},
            {"titulo": "El diario de Ana Frank", "autor": "Anne Frank", "isbn": "9788497593069", "categoria": "Historia", "portada_url": "https://covers.openlibrary.org/b/isbn/9788497593069-L.jpg", "ejemplares_total": 3},
            {"titulo": "Hábitos atómicos", "autor": "James Clear", "isbn": "9786075690045", "categoria": "Desarrollo personal", "portada_url": "https://covers.openlibrary.org/b/isbn/9786075690045-L.jpg", "ejemplares_total": 2},
        ]
        momento = ahora()
        for libro in libros_demo:
            libro.update({"ejemplares_disponibles": libro["ejemplares_total"], "activo": True, "creado_en": momento, "es_demo": True})
        db.libros.insert_many(libros_demo, ordered=True)

def login_required(f):
    @wraps(f)
    def wrapper(*a, **kw):
        if not session.get("usuario_id"):
            flash("Inicia sesión para continuar.", "warning")
            return redirect(url_for("login", next=request.full_path))
        return f(*a, **kw)
    return wrapper

def admin_required(f):
    @wraps(f)
    def wrapper(*a, **kw):
        if session.get("rol") != "admin":
            flash("Acceso solo para administradores.", "danger")
            return redirect(url_for("index"))
        return f(*a, **kw)
    return wrapper

def liberar_expirados():
    """Expire pending holds once and restore exactly one reserved copy per hold."""
    instante = ahora()
    limite_legacy = instante - timedelta(minutes=MINUTOS_EXPIRACION)
    filtro_vencidos = {
        "estado": "pendiente",
        "$or": [
            {"expira_en": {"$lte": instante}},
            {"expira_en": {"$exists": False}, "creado_en": {"$lte": limite_legacy}},
        ],
    }
    expirados = list(db.apartados.find(filtro_vencidos))
    for ap in expirados:
        filtro_atomico = {
            "_id": ap["_id"],
            "estado": "pendiente",
            "$or": [
                {"expira_en": {"$lte": instante}},
                {"expira_en": {"$exists": False}, "creado_en": {"$lte": limite_legacy}},
            ],
        }
        try:
            with client.start_session() as mongo_session:
                with mongo_session.start_transaction():
                    cambio = db.apartados.update_one(
                        filtro_atomico,
                        {"$set": {"estado": "expirado", "expirado_en": ahora()}},
                        session=mongo_session,
                    )
                    if cambio.modified_count == 1:
                        db.libros.update_one(
                            {"_id": ap["libro_id"]}, {"$inc": {"ejemplares_disponibles": 1}},
                            session=mongo_session,
                        )
        except Exception:
            app.logger.exception("No se pudo liberar el apartado %s", ap.get("codigo_confirmacion"))


def asegurar_admin_inicial():
    """Create/update the configured administrator, without depending on signup."""
    if not ADMIN_PASSWORD:
        raise RuntimeError("Falta ADMIN_PASSWORD. Configura una contraseña privada para el administrador en Render.")
    correo_interno = f"{ADMIN_USERNAME}@biblioteca.local"
    admin = db.usuarios.find_one({"usuario_admin": ADMIN_USERNAME}) or db.usuarios.find_one({"email": correo_interno})
    datos_admin = {
        "nombre": "Administrador",
        "email": correo_interno,
        "password_hash": generate_password_hash(ADMIN_PASSWORD),
        "rol": "admin",
        "usuario_admin": ADMIN_USERNAME,
        "matricula": "BIB-ADMIN-" + ADMIN_USERNAME.upper(),
        "carrera": "Administración",
        "cupones_devolucion": int((admin or {}).get("cupones_devolucion", 0) or 0),
    }
    if admin:
        db.usuarios.update_one({"_id": admin["_id"]}, {"$set": datos_admin})
    else:
        datos_admin["creado_en"] = ahora()
        try:
            db.usuarios.insert_one(datos_admin)
        except Exception:
            # Another Gunicorn worker may have inserted it during startup.
            admin = db.usuarios.find_one({"usuario_admin": ADMIN_USERNAME})
            if not admin:
                raise
            db.usuarios.update_one({"_id": admin["_id"]}, {"$set": datos_admin})


@app.before_request
def procesar_vencimientos():
    if request.endpoint != "static":
        liberar_expirados()


@app.context_processor
def datos_de_navegacion():
    """Expose a compact, library-specific top tray on every page."""
    bandeja = []
    pendientes = 0
    if session.get("usuario_id"):
        try:
            uid = ObjectId(session["usuario_id"])
            bandeja = list(db.apartados.find({
                "usuario_id": uid,
                "estado": {"$in": ["pendiente", "confirmado"]},
            }).sort("creado_en", -1).limit(5))
            pendientes = db.apartados.count_documents({"usuario_id": uid, "estado": "pendiente"})
            instante = ahora()
            for apartado in bandeja:
                limite = apartado.get("expira_en") or (apartado.get("creado_en", instante) + timedelta(minutes=MINUTOS_EXPIRACION))
                apartado["segundos_restantes"] = max(0, int((limite - instante).total_seconds())) if apartado.get("estado") == "pendiente" else 0
                apartado["vence_iso"] = fecha_iso_utc(limite)
        except Exception:
            app.logger.exception("No se pudo cargar la bandeja superior del usuario.")
    return {
        "bandeja_apartados": bandeja,
        "bandeja_pendientes": pendientes,
        "csrf_admin_global": session.get("csrf_admin_global", ""),
    }

# ------------------------------------------------------------------
# Acceso dedicado al administrador
# ------------------------------------------------------------------
@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if session.get("rol") == "admin":
        return redirect(url_for("admin_panel"))
    error = None
    if request.method == "POST":
        usuario = request.form.get("usuario", "").strip().lower()
        password = request.form.get("password", "")
        admin = db.usuarios.find_one({"usuario_admin": ADMIN_USERNAME, "rol": "admin"})
        if admin and usuario == ADMIN_USERNAME and check_password_hash(admin["password_hash"], password):
            session.clear()
            session["usuario_id"] = str(admin["_id"])
            session["rol"] = "admin"
            session["nombre"] = admin["nombre"]
            session.permanent = True
            flash("Acceso administrativo correcto. Bienvenido al panel.", "success")
            return redirect(url_for("admin_panel"))
        error = "Usuario o contraseña de administrador incorrectos."
    return render_template("admin_login.html", error=error)


# ------------------------------------------------------------------
# Autenticación
# ------------------------------------------------------------------
@app.route("/registro", methods=["GET", "POST"])
def registro():
    if request.method == "POST":
        email = request.form["email"].strip().lower()
        if db.usuarios.find_one({"email": email}):
            flash("Ese correo ya está registrado.", "danger")
            return redirect(url_for("registro"))

        matricula = "BIB-" + uuid.uuid4().hex[:8].upper()
        usuario = {
            "nombre": request.form["nombre"].strip(),
            "email": email,
            "password_hash": generate_password_hash(request.form["password"]),
            "rol": "lector",
            "matricula": matricula,
            "carrera": request.form.get("carrera", "").strip(),
            "cupones_devolucion": 0,
            "creado_en": ahora(),
        }
        db.usuarios.insert_one(usuario)
        flash("Registro exitoso. Ya puedes iniciar sesión.", "success")
        destino = request.form.get("next", "") or request.args.get("next", "")
        if destino.startswith("/") and not destino.startswith("//") and "\\" not in destino:
            return redirect(url_for("login", next=destino))
        return redirect(url_for("login"))
    return render_template("registro.html")

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form["email"].strip().lower()
        password = request.form["password"]
        usuario = db.usuarios.find_one({"email": email})
        if usuario and check_password_hash(usuario["password_hash"], password):
            session["usuario_id"] = str(usuario["_id"])
            session["rol"] = usuario["rol"]
            session["nombre"] = usuario["nombre"]
            flash(f"Bienvenido, {usuario['nombre']}.", "success")
            destino = request.form.get("next", "") or request.args.get("next", "")
            if destino.startswith("/") and not destino.startswith("//") and "\\" not in destino:
                return redirect(destino)
            return redirect(url_for("index"))
        flash("Correo o contraseña incorrectos.", "danger")
    return render_template("login.html")

@app.route("/logout")
def logout():
    session.clear()
    flash("Sesión cerrada.", "info")
    return redirect(url_for("index"))

# ------------------------------------------------------------------
# Catálogo público
# ------------------------------------------------------------------
@app.route("/")
def index():
    libros = list(
        db.libros.find(
            {"activo": True, "ejemplares_disponibles": {"$gt": 0}}
        ).sort("titulo", ASCENDING)
    )
    return render_template("index.html", libros=libros)

@app.route("/libro/<libro_id>")
def libro_detalle(libro_id):
    try:
        oid = ObjectId(libro_id)
    except Exception:
        flash("Libro no encontrado.", "danger")
        return redirect(url_for("index"))
    libro = db.libros.find_one({"_id": oid, "activo": True})
    if not libro:
        flash("Libro no encontrado.", "danger")
        return redirect(url_for("index"))
    return render_template("libro_detalle.html", libro=libro)

# ------------------------------------------------------------------
# Apartados
# ------------------------------------------------------------------
@app.route("/apartar/<libro_id>", methods=["POST"])
@login_required
def apartar(libro_id):
    try:
        oid = ObjectId(libro_id)
    except Exception:
        flash("El identificador del libro no es válido.", "danger")
        return redirect(url_for("index"))

    libro = db.libros.find_one({"_id": oid, "activo": True})
    if not libro:
        flash("Libro no encontrado.", "danger")
        return redirect(url_for("index"))

    codigo = uuid.uuid4().hex[:10].upper()
    creado = ahora()
    try:
        with client.start_session() as mongo_session:
            with mongo_session.start_transaction():
                actualizado = db.libros.find_one_and_update(
                    {"_id": oid, "activo": True, "ejemplares_disponibles": {"$gt": 0}},
                    {"$inc": {"ejemplares_disponibles": -1}},
                    return_document=True,
                    session=mongo_session,
                )
                if not actualizado:
                    flash("No hay ejemplares disponibles. Otro usuario pudo apartar el último.", "warning")
                    return redirect(url_for("index"))

                db.apartados.insert_one({
                    "usuario_id": ObjectId(session["usuario_id"]),
                    "libro_id": actualizado["_id"],
                    "libro_titulo": actualizado["titulo"],
                    "estado": "pendiente",
                    "codigo_confirmacion": codigo,
                    "creado_en": creado,
                    "confirmado_en": None,
                    "expira_en": creado + timedelta(minutes=MINUTOS_EXPIRACION),
                }, session=mongo_session)
    except Exception:
        app.logger.exception("No se pudo crear el apartado.")
        flash("No se pudo completar el apartado. Inténtalo nuevamente.", "danger")
        return redirect(url_for("index"))

    return redirect(url_for("confirmar", codigo=codigo))

@app.route("/confirmar/<codigo>")
@login_required
def confirmar(codigo):
    ap = db.apartados.find_one({
        "codigo_confirmacion": codigo,
        "usuario_id": ObjectId(session["usuario_id"]),
        "estado": "pendiente",
    })
    if not ap:
        flash("El código no es válido o el apartado ya cambió de estado.", "danger")
        return redirect(url_for("mis_apartados"))

    limite_apartado = ap.get("expira_en") or (ap["creado_en"] + timedelta(minutes=MINUTOS_EXPIRACION))
    restante_segundos = max(0, int((limite_apartado - ahora()).total_seconds()))
    if restante_segundos <= 0:
        flash("El apartado venció y el ejemplar volvió a estar disponible.", "warning")
        return redirect(url_for("index"))
    return render_template("confirmar.html", apartado=ap, restante_segundos=restante_segundos)

@app.route("/confirmar/<codigo>/ok", methods=["POST"])
@login_required
def confirmar_ok(codigo):
    limite = ahora() - timedelta(minutes=MINUTOS_EXPIRACION)
    instante = ahora()
    filtro = {
        "codigo_confirmacion": codigo,
        "usuario_id": ObjectId(session["usuario_id"]),
        "estado": "pendiente",
        "$or": [
            {"expira_en": {"$gt": instante}},
            {"expira_en": {"$exists": False}, "creado_en": {"$gt": limite}},
        ],
    }
    ap = db.apartados.find_one(filtro)
    if not ap:
        flash("El apartado ya no está pendiente o el tiempo expiró.", "danger")
        return redirect(url_for("mis_apartados"))

    usuario = db.usuarios.find_one({"_id": ap["usuario_id"]})
    if not usuario:
        flash("No se encontró la cuenta asociada al apartado.", "danger")
        return redirect(url_for("mis_apartados"))

    codigo_prestamo = "PR-" + uuid.uuid4().hex[:10].upper()
    confirmado_en = ahora()
    try:
        with client.start_session() as mongo_session:
            with mongo_session.start_transaction():
                cambio = db.apartados.update_one(
                    filtro,
                    {"$set": {"estado": "confirmado", "confirmado_en": confirmado_en, "codigo_prestamo": codigo_prestamo}},
                    session=mongo_session,
                )
                if cambio.modified_count != 1:
                    raise RuntimeError("El apartado venció o ya fue confirmado por otra solicitud.")
                db.prestamos.insert_one({
                    "usuario_id": usuario["_id"],
                    "usuario_nombre": usuario["nombre"],
                    "matricula": usuario["matricula"],
                    "libro_id": ap["libro_id"],
                    "libro_titulo": ap["libro_titulo"],
                    "codigo_prestamo": codigo_prestamo,
                    "fecha_prestamo": confirmado_en,
                    "fecha_devolucion": None,
                    "estado": "activo",
                }, session=mongo_session)
    except Exception as exc:
        app.logger.warning("Confirmación no completada: %s", exc)
        flash("No se pudo confirmar: el tiempo venció o el apartado ya cambió de estado.", "warning")
        return redirect(url_for("mis_apartados"))

    flash("Apartado confirmado. Presenta el código QR para recoger tu libro.", "success")
    return redirect(url_for("ver_qr_prestamo", codigo=codigo_prestamo))

@app.route("/prestamo/qr/<codigo>")
@login_required
def ver_qr_prestamo(codigo):
    prestamo = db.prestamos.find_one({
        "codigo_prestamo": codigo,
        "usuario_id": ObjectId(session["usuario_id"])
    })
    if not prestamo:
        flash("Préstamo no encontrado.", "danger")
        return redirect(url_for("mis_apartados"))
    
    # Prefer the canonical HTTPS Render address for QR codes.
    ruta_comprobante = url_for("comprobante_publico", codigo=codigo)
    url_publica = f"{APP_BASE_URL}{ruta_comprobante}" if APP_BASE_URL else url_for("comprobante_publico", codigo=codigo, _external=True)
    
    return render_template("qr_prestamo.html", prestamo=prestamo, url_publica=url_publica)

# NUEVA RUTA PÚBLICA: El QR apunta aquí
@app.route("/comprobante/<codigo>")
def comprobante_publico(codigo):
    prestamo = db.prestamos.find_one({"codigo_prestamo": codigo})
    if not prestamo:
        flash("Comprobante no encontrado o inválido.", "danger")
        return redirect(url_for("index"))
    return render_template("comprobante.html", prestamo=prestamo)

@app.route("/cancelar/<apartado_id>", methods=["POST"])
@login_required
def cancelar(apartado_id):
    try:
        oid = ObjectId(apartado_id)
    except Exception:
        flash("Apartado no válido.", "danger")
        return redirect(url_for("mis_apartados"))
    filtro = {
        "_id": oid,
        "usuario_id": ObjectId(session["usuario_id"]),
        "estado": "pendiente",
    }
    with client.start_session() as mongo_session:
        with mongo_session.start_transaction():
            ap = db.apartados.find_one(filtro, session=mongo_session)
            cambio = db.apartados.update_one(
                filtro,
                {"$set": {"estado": "cancelado", "cancelado_en": ahora()}},
                session=mongo_session,
            )
            if cambio.modified_count == 1 and ap:
                db.libros.update_one(
                    {"_id": ap["libro_id"]}, {"$inc": {"ejemplares_disponibles": 1}},
                    session=mongo_session,
                )
    if cambio.modified_count == 1:
        flash("Apartado cancelado. El ejemplar volvió al catálogo.", "info")
    else:
        flash("Solo se pueden cancelar apartados que sigan pendientes. Los préstamos confirmados se devuelven en biblioteca.", "warning")
    return redirect(url_for("mis_apartados"))

@app.route("/mis-apartados")
@login_required
def mis_apartados():
    apartados = list(
        db.apartados.find(
            {"usuario_id": ObjectId(session["usuario_id"])}
        ).sort("creado_en", -1)
    )
    for apartado in apartados:
        limite = apartado.get("expira_en") or (apartado.get("creado_en", ahora()) + timedelta(minutes=MINUTOS_EXPIRACION))
        apartado["vence_iso"] = fecha_iso_utc(limite)
    return render_template("mis_apartados.html", apartados=apartados)

# ------------------------------------------------------------------
# Perfil y credencial
# ------------------------------------------------------------------
@app.route("/perfil")
@login_required
def perfil():
    usuario = db.usuarios.find_one({"_id": ObjectId(session["usuario_id"])})
    usuario["cupones_devolucion"] = int(usuario.get("cupones_devolucion", 0) or 0)
    return render_template("perfil.html", usuario=usuario)

# ------------------------------------------------------------------
# Panel de administración
# ------------------------------------------------------------------
@app.route("/admin")
@admin_required
def admin_panel():
    total_libros = db.libros.count_documents({"activo": True})
    disponibles = sum(
        l.get("ejemplares_disponibles", 0)
        for l in db.libros.find({"activo": True})
    )
    pendientes = db.apartados.count_documents({"estado": "pendiente"})
    prestamos_activos = db.prestamos.count_documents({"estado": "activo"})

    libros = list(db.libros.find().sort("titulo", ASCENDING))
    apartados = list(db.apartados.find().sort("creado_en", -1).limit(50))
    prestamos = list(db.prestamos.find().sort("fecha_prestamo", -1).limit(50))
    cupones = list(db.cupones.find().sort("creado_en", -1).limit(30))
    for cupon in cupones:
        cupon["url_publica"] = url_cupon_publica(cupon["codigo"])
        cupon["qr_data"] = qr_data_uri(cupon["url_publica"])

    return render_template(
        "admin.html",
        total_libros=total_libros,
        disponibles=disponibles,
        pendientes=pendientes,
        prestamos_activos=prestamos_activos,
        libros=libros,
        apartados=apartados,
        prestamos=prestamos,
        cupones=cupones,
    )

@app.route("/admin/devolucion_qr", methods=["POST"])
@admin_required
def admin_devolucion_qr():
    raw_input = request.form.get("codigo_qr", "").strip()
    if "/comprobante/" in raw_input:
        codigo_prestamo = raw_input.split("/comprobante/")[-1].strip().split("?")[0].upper()
    else:
        codigo_prestamo = raw_input.upper()

    prestamo = db.prestamos.find_one({"codigo_prestamo": codigo_prestamo, "estado": "activo"})
    if not prestamo:
        flash("No se encontró un préstamo activo con ese código.", "danger")
        return redirect(url_for("admin_panel"))

    quiso_cupon = request.form.get("usar_cupon") == "1"
    try:
        cupo_aplicado = registrar_devolucion(prestamo, quiso_cupon)
    except ValueError as error:
        flash(str(error), "warning")
        return redirect(url_for("admin_panel"))
    except Exception:
        app.logger.exception("No se pudo registrar la devolución mediante QR.")
        flash("No se pudo registrar la devolución. Revisa la base de datos e inténtalo de nuevo.", "danger")
        return redirect(url_for("admin_panel"))

    if quiso_cupon and not cupo_aplicado:
        flash("Devolución registrada; el usuario no tenía cupones disponibles.", "warning")
    else:
        extra = " Cupón QR aplicado: devolución gratis." if cupo_aplicado else ""
        flash(f"Devolución exitosa: {prestamo['libro_titulo']} devuelto por {prestamo['usuario_nombre']}.{extra}", "success")
    return redirect(url_for("admin_panel"))

@app.route("/admin/libro/nuevo", methods=["POST"])
@admin_required
def admin_libro_nuevo():
    total = int(request.form["ejemplares_total"])
    db.libros.insert_one({
        "titulo": request.form["titulo"].strip(),
        "autor": request.form["autor"].strip(),
        "isbn": request.form.get("isbn", "").strip(),
        "categoria": request.form.get("categoria", "").strip(),
        "portada_url": request.form.get("portada_url", "").strip(),
        "ejemplares_total": total,
        "ejemplares_disponibles": total,
        "activo": True,
        "creado_en": ahora(),
    })
    flash("Libro agregado.", "success")
    return redirect(url_for("admin_panel"))

@app.route("/admin/libro/<libro_id>/estado", methods=["POST"])
@admin_required
def admin_libro_estado(libro_id):
    libro = db.libros.find_one({"_id": ObjectId(libro_id)})
    if libro:
        db.libros.update_one(
            {"_id": libro["_id"]}, {"$set": {"activo": not libro["activo"]}}
        )
    return redirect(url_for("admin_panel"))

@app.route("/admin/apartado/<apartado_id>/<estado>", methods=["POST"])
@admin_required
def admin_apartado_estado(apartado_id, estado):
    if estado not in ("cancelado", "expirado"):
        flash("Un apartado se confirma desde el flujo del préstamo para conservar el comprobante.", "warning")
        return redirect(url_for("admin_panel"))
    try:
        oid = ObjectId(apartado_id)
    except Exception:
        return redirect(url_for("admin_panel"))
    with client.start_session() as mongo_session:
        with mongo_session.start_transaction():
            ap = db.apartados.find_one_and_update(
                {"_id": oid, "estado": "pendiente"},
                {"$set": {"estado": estado, f"{estado}_en": ahora()}},
                return_document=False,
                session=mongo_session,
            )
            if ap:
                db.libros.update_one(
                    {"_id": ap["libro_id"]}, {"$inc": {"ejemplares_disponibles": 1}},
                    session=mongo_session,
                )
    if ap:
        flash("Estado actualizado y ejemplar liberado.", "success")
    else:
        flash("El apartado ya cambió de estado.", "warning")
    return redirect(url_for("admin_panel"))

@app.route("/admin/prestamo", methods=["POST"])
@admin_required
def admin_prestamo():
    matricula = request.form["matricula"].strip().upper()
    usuario = db.usuarios.find_one({"matricula": matricula})
    if not usuario:
        flash("Matrícula no encontrada.", "danger")
        return redirect(url_for("admin_panel"))

    libro_id = request.form.get("libro_id", "")
    libro = db.libros.find_one({"_id": ObjectId(libro_id)}) if libro_id else None
    if not libro:
        flash("Selecciona un libro válido.", "danger")
        return redirect(url_for("admin_panel"))

    codigo_prestamo = "PR-" + uuid.uuid4().hex[:10].upper()
    try:
        with client.start_session() as mongo_session:
            with mongo_session.start_transaction():
                actualizado = db.libros.find_one_and_update(
                    {"_id": libro["_id"], "activo": True, "ejemplares_disponibles": {"$gt": 0}},
                    {"$inc": {"ejemplares_disponibles": -1}},
                    return_document=True,
                    session=mongo_session,
                )
                if not actualizado:
                    raise RuntimeError("No hay ejemplares disponibles.")
                db.prestamos.insert_one({
                    "usuario_id": usuario["_id"],
                    "usuario_nombre": usuario["nombre"],
                    "matricula": matricula,
                    "libro_id": libro["_id"],
                    "libro_titulo": libro["titulo"],
                    "codigo_prestamo": codigo_prestamo,
                    "fecha_prestamo": ahora(),
                    "fecha_devolucion": None,
                    "estado": "activo",
                }, session=mongo_session)
    except Exception:
        flash("No se pudo registrar el préstamo: revisa la disponibilidad del ejemplar.", "warning")
        return redirect(url_for("admin_panel"))
    flash(f"Préstamo registrado para {usuario['nombre']}.", "success")
    return redirect(url_for("admin_panel"))

@app.route("/admin/prestamo/<prestamo_id>/devolver", methods=["POST"])
@admin_required
def admin_devolver(prestamo_id):
    try:
        prestamo = db.prestamos.find_one({"_id": ObjectId(prestamo_id), "estado": "activo"})
    except Exception:
        prestamo = None
    if not prestamo:
        flash("El préstamo no existe o ya fue devuelto.", "warning")
        return redirect(url_for("admin_panel"))
    quiso_cupon = request.form.get("usar_cupon") == "1"
    try:
        cupo_aplicado = registrar_devolucion(prestamo, quiso_cupon)
        if quiso_cupon and not cupo_aplicado:
            flash("Devolución registrada; el usuario no tenía cupones disponibles.", "warning")
        else:
            flash("Devolución registrada." + (" Cupón QR aplicado: devolución gratis." if cupo_aplicado else ""), "success")
    except ValueError as error:
        flash(str(error), "warning")
    except Exception:
        app.logger.exception("No se pudo registrar la devolución manual.")
        flash("No se pudo registrar la devolución. Inténtalo de nuevo.", "danger")
    return redirect(url_for("admin_panel"))

@app.route("/cupon/<codigo>", methods=["GET", "POST"])
def cupon_publico(codigo):
    codigo = codigo.strip().upper()
    cupon = db.cupones.find_one({"codigo": codigo})
    if not cupon:
        flash("Cupón no encontrado.", "danger")
        return redirect(url_for("index"))
    usuario_id = session.get("usuario_id")
    ya_canjeado = bool(usuario_id and db.canjes_cupones.find_one({
        "cupon_id": cupon["_id"], "usuario_id": ObjectId(usuario_id)
    }))
    agotado = int(cupon.get("canjeos", 0)) >= int(cupon.get("max_canjeos", 1))
    vencido = bool(cupon.get("expira_en") and cupon["expira_en"] <= ahora())
    saldo = saldo_cupones(usuario_id) if usuario_id else 0
    if request.method == "POST":
        if not usuario_id:
            flash("Inicia sesión o crea una cuenta para guardar este cupón.", "warning")
            return redirect(url_for("login", next=url_for("cupon_publico", codigo=codigo)))
        correcto, mensaje = canjear_cupon(codigo, usuario_id)
        flash(mensaje, "success" if correcto else "warning")
        return redirect(url_for("mis_cupones" if correcto else "cupon_publico", **({} if correcto else {"codigo": codigo})))
    return render_template("cupon.html", cupon=cupon, ya_canjeado=ya_canjeado,
                           agotado=agotado, vencido=vencido, saldo=saldo, autenticado=bool(usuario_id))


@app.route("/mis-cupones")
@login_required
def mis_cupones():
    uid = ObjectId(session["usuario_id"])
    usuario = db.usuarios.find_one({"_id": uid})
    canjes = list(db.canjes_cupones.find({"usuario_id": uid}).sort("canjeado_en", -1).limit(100))
    saldo = int((usuario or {}).get("cupones_devolucion", 0) or 0)
    return render_template("mis_cupones.html", usuario=usuario, canjes=canjes, saldo=saldo)


@app.route("/admin/cupon/nuevo", methods=["POST"])
@admin_required
def admin_cupon_nuevo():
    nombre = request.form.get("nombre", "").strip()[:80]
    descripcion = request.form.get("descripcion", "").strip()[:240]
    try:
        max_canjeos = int(request.form.get("max_canjeos", "1"))
        creditos = int(request.form.get("cupones_por_canje", "1"))
        dias = int(request.form.get("dias_vigencia", "0"))
    except ValueError:
        flash("Los cupos, créditos y vigencia deben ser números enteros.", "danger")
        return redirect(url_for("admin_panel"))
    if not nombre or not 1 <= max_canjeos <= 10000 or not 1 <= creditos <= 50 or not 0 <= dias <= 3650:
        flash("Revisa los valores: 1–10,000 canjes, 1–50 créditos y 0–3,650 días.", "danger")
        return redirect(url_for("admin_panel"))
    codigo = uuid.uuid4().hex[:10].upper()
    db.cupones.insert_one({
        "codigo": codigo, "nombre": nombre,
        "descripcion": descripcion or "Cupón QR para una devolución gratis.",
        "max_canjeos": max_canjeos, "cupones_por_canje": creditos,
        "canjeos": 0, "activo": True, "creado_en": ahora(),
        "expira_en": ahora() + timedelta(days=dias) if dias else None,
    })
    flash(f"QR creado: {codigo}. Cada cuenta recibe {creditos} cupón(es); límite total: {max_canjeos} cuenta(s).", "success")
    return redirect(url_for("admin_panel"))


@app.route("/admin/cupon/<cupon_id>/editar", methods=["POST"])
@admin_required
def admin_cupon_editar(cupon_id):
    try:
        oid = ObjectId(cupon_id)
        max_canjeos = int(request.form.get("max_canjeos", "1"))
        creditos = int(request.form.get("cupones_por_canje", "1"))
    except Exception:
        flash("Datos del cupón no válidos.", "danger")
        return redirect(url_for("admin_panel"))
    cupon = db.cupones.find_one({"_id": oid})
    if not cupon or not 1 <= max_canjeos <= 10000 or not 1 <= creditos <= 50 or max_canjeos < int(cupon.get("canjeos", 0)):
        flash("El nuevo límite debe ser al menos igual a los canjes realizados. Créditos: 1–50.", "warning")
        return redirect(url_for("admin_panel"))
    db.cupones.update_one({"_id": oid}, {"$set": {"max_canjeos": max_canjeos, "cupones_por_canje": creditos}})
    flash("Reglas del cupón actualizadas. Los canjes anteriores no se modifican.", "success")
    return redirect(url_for("admin_panel"))


@app.route("/admin/cupon/<cupon_id>/estado", methods=["POST"])
@admin_required
def admin_cupon_estado(cupon_id):
    try:
        cupon = db.cupones.find_one({"_id": ObjectId(cupon_id)})
    except Exception:
        cupon = None
    if cupon:
        db.cupones.update_one({"_id": cupon["_id"]}, {"$set": {"activo": not bool(cupon.get("activo", True))}})
        flash("Estado del cupón actualizado.", "success")
    return redirect(url_for("admin_panel"))


@app.route("/admin/usuarios")
@admin_required
def admin_usuarios():
    usuarios = list(db.usuarios.find().sort("creado_en", -1))
    return render_template("admin_usuarios.html", usuarios=usuarios)

@app.route("/admin/usuario/<usuario_id>/rol", methods=["POST"])
@admin_required
def admin_cambiar_rol(usuario_id):
    usuario = db.usuarios.find_one({"_id": ObjectId(usuario_id)})
    if usuario and usuario.get("usuario_admin") == ADMIN_USERNAME:
        flash("La cuenta principal del administrador está protegida.", "warning")
        return redirect(url_for("admin_usuarios"))
    if usuario:
        nuevo = "admin" if usuario["rol"] == "lector" else "lector"
        db.usuarios.update_one(
            {"_id": usuario["_id"]}, {"$set": {"rol": nuevo}}
        )
        flash(f"Rol de {usuario['nombre']} cambiado a {nuevo}.", "success")
    return redirect(url_for("admin_usuarios"))

@app.route("/admin/usuario/<usuario_id>/eliminar", methods=["POST"])
@admin_required
def admin_eliminar_usuario(usuario_id):
    if str(usuario_id) == session.get("usuario_id"):
        flash("No puedes eliminar tu propia cuenta desde el panel.", "warning")
        return redirect(url_for("admin_usuarios"))
    objetivo = db.usuarios.find_one({"_id": ObjectId(usuario_id)})
    if objetivo and objetivo.get("usuario_admin") == ADMIN_USERNAME:
        flash("La cuenta principal del administrador está protegida.", "warning")
        return redirect(url_for("admin_usuarios"))
    db.usuarios.delete_one({"_id": ObjectId(usuario_id)})
    flash("Usuario eliminado.", "success")
    return redirect(url_for("admin_usuarios"))

@app.route("/sw.js")
def service_worker():
    """Serve the PWA worker at the root so it can control the full app scope."""
    response = send_from_directory(app.static_folder, "sw.js", mimetype="application/javascript", max_age=0)
    response.headers["Service-Worker-Allowed"] = "/"
    response.headers["Cache-Control"] = "no-cache"
    return response


@app.route("/health")
def health():
    try:
        if IS_LOCAL:
            db.usuarios.count_documents({})
            database = "sqlite"
        else:
            client.admin.command("ping")
            database = "mongodb"
        return {"ok": True, "database": database}, 200
    except Exception:
        app.logger.exception("Health check: base de datos no disponible.")
        return {"ok": False, "database": "sqlite" if IS_LOCAL else "mongodb"}, 503


# ------------------------------------------------------------------
# Arranque
# ------------------------------------------------------------------
with app.app_context():
    init_db()
    asegurar_admin_inicial()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=os.environ.get("FLASK_DEBUG", "false").lower() == "true")