import os
import uuid
from datetime import datetime, timedelta, timezone
from functools import wraps

from flask import (
    Flask, render_template, request, redirect, url_for, session, flash
)
from pymongo import MongoClient, ASCENDING
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.middleware.proxy_fix import ProxyFix
from bson.objectid import ObjectId
from dotenv import load_dotenv

load_dotenv()

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "biblioteca-local-dev-key-change-before-deploy")
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "false").lower() == "true",
    PERMANENT_SESSION_LIFETIME=timedelta(days=7),
)

MONGO_URI = os.environ.get("MONGO_URI", "").strip()
MONGO_DB = os.environ.get("MONGO_DB", "biblioteca_db").strip() or "biblioteca_db"
APP_BASE_URL = os.environ.get("APP_BASE_URL", "").strip().rstrip("/")
ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "brocoly").strip().lower()
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "4")

if not MONGO_URI:
    raise RuntimeError("Falta MONGO_URI. Copia .env.example a .env y configura MongoDB Atlas.")

client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=10000, tz_aware=True)
db = client.get_database(MONGO_DB)

MINUTOS_EXPIRACION = 5

def ahora():
    return datetime.now(timezone.utc)


def fecha_iso_utc(valor):
    if valor.tzinfo is None:
        valor = valor.replace(tzinfo=timezone.utc)
    return valor.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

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

def login_required(f):
    @wraps(f)
    def wrapper(*a, **kw):
        if not session.get("usuario_id"):
            flash("Inicia sesión para continuar.", "warning")
            return redirect(url_for("login"))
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
            "creado_en": ahora(),
        }
        db.usuarios.insert_one(usuario)
        flash("Registro exitoso. Ya puedes iniciar sesión.", "success")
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

    return render_template(
        "admin.html",
        total_libros=total_libros,
        disponibles=disponibles,
        pendientes=pendientes,
        prestamos_activos=prestamos_activos,
        libros=libros,
        apartados=apartados,
        prestamos=prestamos,
    )

@app.route("/admin/devolucion_qr", methods=["POST"])
@admin_required
def admin_devolucion_qr():
    raw_input = request.form.get("codigo_qr", "").strip()
    
    if "/comprobante/" in raw_input:
        codigo_prestamo = raw_input.split("/comprobante/")[-1].strip().upper()
    else:
        codigo_prestamo = raw_input.upper()

    prestamo = db.prestamos.find_one({"codigo_prestamo": codigo_prestamo, "estado": "activo"})
    
    if not prestamo:
        flash("No se encontró un préstamo activo con ese código.", "danger")
        return redirect(url_for("admin_panel"))

    with client.start_session() as mongo_session:
        with mongo_session.start_transaction():
            cambio = db.prestamos.update_one(
                {"_id": prestamo["_id"], "estado": "activo"},
                {"$set": {"estado": "devuelto", "fecha_devolucion": ahora()}},
                session=mongo_session,
            )
            if cambio.modified_count == 1:
                db.libros.update_one(
                    {"_id": prestamo["libro_id"]}, {"$inc": {"ejemplares_disponibles": 1}},
                    session=mongo_session,
                )
                db.apartados.update_one(
                    {"codigo_prestamo": codigo_prestamo}, {"$set": {"estado": "devuelto"}},
                    session=mongo_session,
                )

    if cambio.modified_count == 1:
        flash(f"Devolución exitosa: {prestamo['libro_titulo']} devuelto por {prestamo['usuario_nombre']}.", "success")
    else:
        flash("Este préstamo ya fue devuelto.", "warning")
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
    prestamo = db.prestamos.find_one({"_id": ObjectId(prestamo_id)})
    if prestamo:
        with client.start_session() as mongo_session:
            with mongo_session.start_transaction():
                cambio = db.prestamos.update_one(
                    {"_id": prestamo["_id"], "estado": "activo"},
                    {"$set": {"estado": "devuelto", "fecha_devolucion": ahora()}},
                    session=mongo_session,
                )
                if cambio.modified_count == 1:
                    db.libros.update_one(
                        {"_id": prestamo["libro_id"]}, {"$inc": {"ejemplares_disponibles": 1}},
                        session=mongo_session,
                    )
                    db.apartados.update_one(
                        {"codigo_prestamo": prestamo.get("codigo_prestamo")}, {"$set": {"estado": "devuelto"}},
                        session=mongo_session,
                    )
        if cambio.modified_count == 1:
            flash("Devolución registrada.", "success")
        else:
            flash("Este préstamo ya fue devuelto.", "warning")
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

# ------------------------------------------------------------------
# Arranque
# ------------------------------------------------------------------
with app.app_context():
    init_db()
    asegurar_admin_inicial()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=os.environ.get("FLASK_DEBUG", "false").lower() == "true")