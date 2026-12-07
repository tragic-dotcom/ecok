import os
import uuid
import base64
from io import BytesIO
from datetime import datetime, timedelta
from functools import wraps

from flask import (
    Flask, render_template, request, redirect, url_for, session, flash
)
from pymongo import MongoClient, ASCENDING, DESCENDING
from pymongo.errors import DuplicateKeyError, PyMongoError
from werkzeug.security import generate_password_hash, check_password_hash
from bson.objectid import ObjectId
from dotenv import load_dotenv
from werkzeug.middleware.proxy_fix import ProxyFix
import qrcode

load_dotenv()

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.getenv("COOKIE_SECURE", "false").lower() == "true",
)

DATABASE_MODE = os.getenv("DATABASE_MODE", "auto").strip().lower()
MONGO_URI = os.getenv("MONGO_URI", "").strip()
DB_NAME = os.getenv("MONGO_DB", "biblioteca_db").strip() or "biblioteca_db"
IS_LOCAL = DATABASE_MODE == "local" or (DATABASE_MODE == "auto" and not MONGO_URI)
if DATABASE_MODE not in ("auto", "local", "mongo"):
    raise RuntimeError("DATABASE_MODE debe ser auto, local o mongo.")

# LOCAL: SQLite persistente, sin Atlas. RENDER: MongoDB Atlas.
if IS_LOCAL:
    from local_store import LocalMongoClient
    client = LocalMongoClient()
    app.config["SESSION_COOKIE_SECURE"] = False
    app.logger.warning("Biblioteca en modo LOCAL SQLite; MONGO_URI no es necesaria.")
else:
    if not MONGO_URI:
        raise RuntimeError("Falta MONGO_URI. Configúrala en el entorno de Render o cambia DATABASE_MODE=local.")
    client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=12000)

db = client[DB_NAME]
app.secret_key = os.getenv("SECRET_KEY", "").strip()
if not app.secret_key:
    if not IS_LOCAL:
        raise RuntimeError("Falta SECRET_KEY en producción. Configúrala en las variables de Render.")
    instance_dir = os.path.join(app.root_path, "instance")
    os.makedirs(instance_dir, exist_ok=True)
    key_file = os.path.join(instance_dir, "local_secret_key.txt")
    try:
        with open(key_file, "r", encoding="utf-8") as handle:
            app.secret_key = handle.read().strip()
    except FileNotFoundError:
        app.secret_key = ""
    if not app.secret_key:
        app.secret_key = uuid.uuid4().hex + uuid.uuid4().hex
        with open(key_file, "w", encoding="utf-8") as handle:
            handle.write(app.secret_key)

MINUTOS_EXPIRACION = 5

def ahora():
    return datetime.utcnow()

def init_db():
    db.usuarios.create_index([("email", ASCENDING)], unique=True)
    db.usuarios.create_index([("matricula", ASCENDING)], unique=True)
    db.usuarios.create_index([("username", ASCENDING)], unique=True, sparse=True)
    db.libros.create_index([("titulo", ASCENDING)])
    db.apartados.create_index([("codigo_confirmacion", ASCENDING)])
    db.apartados.create_index([("usuario_id", ASCENDING)])
    db.prestamos.create_index([("usuario_id", ASCENDING)])
    db.prestamos.create_index([("codigo_prestamo", ASCENDING)], unique=True)
    db.cupones.create_index([("codigo", ASCENDING)], unique=True)
    db.canjes_cupones.create_index([("cupon_id", ASCENDING), ("usuario_id", ASCENDING)], unique=True)

    # Catálogo inicial: se inserta una sola vez cuando la colección está vacía.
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
        ahora_seed = ahora()
        for libro in libros_demo:
            libro.update({"ejemplares_disponibles": libro["ejemplares_total"], "activo": True, "creado_en": ahora_seed, "es_demo": True})
        try:
            db.libros.insert_many(libros_demo, ordered=True)
        except DuplicateKeyError:
            app.logger.warning("El catálogo inicial ya había sido creado en otra instancia.")

    # Cuenta administradora inicial local; en producción la contraseña debe venir de Render.
    admin_username = os.getenv("ADMIN_USERNAME", "brocoly").strip().lower() or "brocoly"
    admin_password = os.getenv("ADMIN_PASSWORD", "").strip()
    if IS_LOCAL and not admin_password:
        admin_password = "4"  # cuenta de demostración local; no se usa en producción.
    admin_email = os.getenv("ADMIN_EMAIL", "brocoly@biblioteca.local").strip().lower()
    if admin_password and not db.usuarios.find_one({"$or": [{"username": admin_username}, {"email": admin_email}]}):
        db.usuarios.insert_one({
            "nombre": "Brocoly", "username": admin_username, "email": admin_email,
            "password_hash": generate_password_hash(admin_password), "rol": "admin",
            "matricula": "BIB-ADMIN", "carrera": "Administración", "creado_en": ahora(),
            "cupones_devolucion": 0,
        })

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
    limite = ahora() - timedelta(minutes=MINUTOS_EXPIRACION)
    expirados = db.apartados.find(
        {"estado": "pendiente", "creado_en": {"$lt": limite}}
    )
    for ap in expirados:
        db.apartados.update_one(
            {"_id": ap["_id"]}, {"$set": {"estado": "expirado"}}
        )
        db.libros.update_one(
            {"_id": ap["libro_id"]}, {"$inc": {"ejemplares_disponibles": 1}}
        )


def url_cupon_publica(codigo):
    ruta = url_for("cupon_publico", codigo=codigo)
    base = os.getenv("APP_BASE_URL", "").strip().rstrip("/")
    return base + ruta if base else url_for("cupon_publico", codigo=codigo, _external=True)


def qr_data_uri(texto):
    imagen = qrcode.make(texto)
    buffer = BytesIO()
    imagen.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def cupones_usuario(usuario_id):
    usuario = db.usuarios.find_one({"_id": ObjectId(str(usuario_id))})
    return int((usuario or {}).get("cupones_devolucion", 0) or 0)


def canjear_cupon(codigo, usuario_id):
    """Consume un cupo de campaña y añade créditos acumulables al usuario."""
    cupon = db.cupones.find_one({"codigo": codigo.upper(), "activo": True})
    if not cupon:
        return False, "Este cupón no existe o ya fue desactivado."
    if cupon.get("vence_en") and cupon["vence_en"] < ahora():
        return False, "Este cupón ya venció."
    uid = ObjectId(str(usuario_id))
    if db.canjes_cupones.find_one({"cupon_id": cupon["_id"], "usuario_id": uid}):
        return False, "Tu cuenta ya canjeó este QR. Los QR distintos sí pueden acumularse."

    cantidad = max(1, int(cupon.get("cupones_por_canje", 1)))
    try:
        with client.start_session() as mongo_session:
            with mongo_session.start_transaction():
                actualizado = db.cupones.update_one(
                    {"_id": cupon["_id"], "activo": True, "canjeos": {"$lt": int(cupon.get("max_canjeos", 1))}},
                    {"$inc": {"canjeos": 1}}, session=mongo_session
                )
                if actualizado.modified_count != 1:
                    raise ValueError("Este QR ya agotó todos sus usos.")
                db.canjes_cupones.insert_one({
                    "cupon_id": cupon["_id"], "codigo": codigo.upper(),
                    "usuario_id": uid, "cupones_otorgados": cantidad,
                    "nombre_cupon": cupon.get("nombre", "Devolución gratis"),
                    "canjeado_en": ahora(),
                }, session=mongo_session)
                db.usuarios.update_one(
                    {"_id": uid}, {"$inc": {"cupones_devolucion": cantidad}}, session=mongo_session
                )
        return True, f"¡Cupón agregado! Recibiste {cantidad} crédito(s) de devolución gratis."
    except DuplicateKeyError:
        return False, "Tu cuenta ya canjeó este QR. Los QR distintos sí pueden acumularse."
    except ValueError as error:
        return False, str(error)


def registrar_devolucion(prestamo, usar_cupon=False):
    """Registra una devolución una sola vez y consume un crédito opcionalmente."""
    cupo_aplicado = False
    with client.start_session() as mongo_session:
        with mongo_session.start_transaction():
            actualizado = db.prestamos.update_one(
                {"_id": prestamo["_id"], "estado": "activo"},
                {"$set": {"estado": "devuelto", "fecha_devolucion": ahora(), "cupon_devolucion_usado": False}},
                session=mongo_session,
            )
            if actualizado.modified_count != 1:
                raise ValueError("Este préstamo ya fue devuelto o cambió de estado.")
            if usar_cupon:
                consumo = db.usuarios.update_one(
                    {"_id": prestamo["usuario_id"], "cupones_devolucion": {"$gt": 0}},
                    {"$inc": {"cupones_devolucion": -1}}, session=mongo_session
                )
                if consumo.modified_count == 1:
                    db.prestamos.update_one(
                        {"_id": prestamo["_id"]},
                        {"$set": {"cupon_devolucion_usado": True, "beneficio_devolucion": "Devolución gratuita por QR"}},
                        session=mongo_session,
                    )
                    cupo_aplicado = True
            db.libros.update_one(
                {"_id": prestamo["libro_id"]}, {"$inc": {"ejemplares_disponibles": 1}}, session=mongo_session
            )
            db.apartados.update_one(
                {"codigo_prestamo": prestamo["codigo_prestamo"]},
                {"$set": {"estado": "devuelto"}}, session=mongo_session
            )
    return cupo_aplicado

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
            "username": email,
            "email": email,
            "password_hash": generate_password_hash(request.form["password"]),
            "rol": "lector",
            "matricula": matricula,
            "carrera": request.form.get("carrera", "").strip(),
            "creado_en": ahora(),
            "cupones_devolucion": 0,
        }
        db.usuarios.insert_one(usuario)
        flash("Registro exitoso. Ya puedes iniciar sesión.", "success")
        return redirect(url_for("login"))
    return render_template("registro.html")

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        identidad = request.form["email"].strip().lower()
        password = request.form["password"]
        usuario = db.usuarios.find_one({"$or": [{"email": identidad}, {"username": identidad}]})
        if usuario and check_password_hash(usuario["password_hash"], password):
            session["usuario_id"] = str(usuario["_id"])
            session["rol"] = usuario["rol"]
            session["nombre"] = usuario["nombre"]
            flash(f"Bienvenido, {usuario['nombre']}.", "success")
            destino = request.args.get("next", "")
            if destino.startswith("/") and not destino.startswith("//") and "\\" not in destino:
                return redirect(destino)
            return redirect(url_for("index"))
        flash("Usuario/correo o contraseña incorrectos.", "danger")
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
    liberar_expirados()
    libros = list(
        db.libros.find(
            {"activo": True, "ejemplares_disponibles": {"$gt": 0}}
        ).sort("titulo", ASCENDING)
    )
    return render_template("index.html", libros=libros)

@app.route("/libro/<libro_id>")
def libro_detalle(libro_id):
    libro = db.libros.find_one({"_id": ObjectId(libro_id), "activo": True})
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
    liberar_expirados()
    libro = db.libros.find_one({"_id": ObjectId(libro_id), "activo": True})
    if not libro:
        flash("Libro no encontrado.", "danger")
        return redirect(url_for("index"))

    actualizado = db.libros.find_one_and_update(
        {"_id": libro["_id"], "ejemplares_disponibles": {"$gt": 0}},
        {"$inc": {"ejemplares_disponibles": -1}},
        return_document=True,
    )
    if not actualizado:
        flash("No hay ejemplares disponibles.", "warning")
        return redirect(url_for("index"))

    codigo = uuid.uuid4().hex[:6].upper()
    db.apartados.insert_one({
        "usuario_id": ObjectId(session["usuario_id"]),
        "libro_id": libro["_id"],
        "libro_titulo": libro["titulo"],
        "estado": "pendiente",
        "codigo_confirmacion": codigo,
        "creado_en": ahora(),
        "confirmado_en": None,
    })
    return redirect(url_for("confirmar", codigo=codigo))

@app.route("/confirmar/<codigo>")
@login_required
def confirmar(codigo):
    ap = db.apartados.find_one({
        "codigo_confirmacion": codigo,
        "usuario_id": ObjectId(session["usuario_id"]),
    })
    if not ap:
        flash("Código inválido.", "danger")
        return redirect(url_for("mis_apartados"))

    restante = MINUTOS_EXPIRACION - int(
        (ahora() - ap["creado_en"]).total_seconds() // 60
    )
    return render_template("confirmar.html", apartado=ap, restante=max(restante, 0))

@app.route("/confirmar/<codigo>/ok", methods=["POST"])
@login_required
def confirmar_ok(codigo):
    ap = db.apartados.find_one({
        "codigo_confirmacion": codigo,
        "usuario_id": ObjectId(session["usuario_id"]),
    })
    if not ap or ap["estado"] != "pendiente":
        flash("El apartado ya no está pendiente.", "danger")
        return redirect(url_for("mis_apartados"))

    limite = ahora() - timedelta(minutes=MINUTOS_EXPIRACION)
    if ap["creado_en"] < limite:
        liberar_expirados()
        flash("El código expiró. Vuelve a apartar el libro.", "warning")
        return redirect(url_for("index"))

    codigo_prestamo = "PR-" + uuid.uuid4().hex[:6].upper()
    usuario = db.usuarios.find_one({"_id": ap["usuario_id"]})

    db.apartados.update_one(
        {"_id": ap["_id"]},
        {"$set": {"estado": "confirmado", "confirmado_en": ahora(), "codigo_prestamo": codigo_prestamo}},
    )

    db.prestamos.insert_one({
        "usuario_id": usuario["_id"],
        "usuario_nombre": usuario["nombre"],
        "matricula": usuario["matricula"],
        "libro_id": ap["libro_id"],
        "libro_titulo": ap["libro_titulo"],
        "codigo_prestamo": codigo_prestamo,
        "fecha_prestamo": ahora(),
        "fecha_devolucion": None,
        "estado": "activo",
    })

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
    
    # Generar URL absoluta de Render para el QR
    url_publica = url_for("comprobante_publico", codigo=codigo, _external=True)
    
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
    ap = db.apartados.find_one({
        "_id": ObjectId(apartado_id),
        "usuario_id": ObjectId(session["usuario_id"]),
    })
    if ap and ap["estado"] in ("pendiente", "confirmado"):
        db.apartados.update_one(
            {"_id": ap["_id"]}, {"$set": {"estado": "cancelado"}}
        )
        db.libros.update_one(
            {"_id": ap["libro_id"]}, {"$inc": {"ejemplares_disponibles": 1}}
        )
        flash("Apartado cancelado.", "info")
    return redirect(url_for("mis_apartados"))

@app.route("/mis-apartados")
@login_required
def mis_apartados():
    liberar_expirados()
    apartados = list(
        db.apartados.find(
            {"usuario_id": ObjectId(session["usuario_id"])}
        ).sort("creado_en", -1)
    )
    return render_template("mis_apartados.html", apartados=apartados)

# ------------------------------------------------------------------
# Perfil y credencial
# ------------------------------------------------------------------
@app.route("/perfil")
@login_required
def perfil():
    usuario = db.usuarios.find_one({"_id": ObjectId(session["usuario_id"])})
    usuario["cupones_devolucion"] = int(usuario.get("cupones_devolucion", 0) or 0)
    cupones = list(db.canjes_cupones.find({"usuario_id": usuario["_id"]}).sort("canjeado_en", -1).limit(30))
    return render_template("perfil.html", usuario=usuario, cupones=cupones)

# ------------------------------------------------------------------
# Panel de administración
# ------------------------------------------------------------------
@app.route("/admin")
@admin_required
def admin_panel():
    liberar_expirados()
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
        cupon["qr_image"] = qr_data_uri(cupon["url_publica"])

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
        codigo_prestamo = raw_input.split("/comprobante/")[-1].strip().upper()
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
        app.logger.exception("No se pudo guardar la devolución del préstamo.")
        flash("No se pudo registrar la devolución. Revisa la base de datos e inténtalo de nuevo.", "danger")
        return redirect(url_for("admin_panel"))

    mensaje_cupon = " Cupón de devolución gratis aplicado." if cupo_aplicado else ""
    if quiso_cupon and not cupo_aplicado:
        flash("La devolución se registró, pero el usuario no tenía cupones disponibles.", "warning")
    else:
        flash(f"Devolución exitosa: {prestamo['libro_titulo']} devuelto por {prestamo['usuario_nombre']}.{mensaje_cupon}", "success")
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
    if estado not in ("confirmado", "cancelado", "expirado"):
        return redirect(url_for("admin_panel"))
    ap = db.apartados.find_one({"_id": ObjectId(apartado_id)})
    if ap and ap["estado"] == "pendiente" and estado != "confirmado":
        db.libros.update_one(
            {"_id": ap["libro_id"]}, {"$inc": {"ejemplares_disponibles": 1}}
        )
    db.apartados.update_one(
        {"_id": ObjectId(apartado_id)}, {"$set": {"estado": estado}}
    )
    flash("Estado actualizado.", "success")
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

    disponible = db.libros.find_one_and_update(
        {"_id": libro["_id"], "activo": True, "ejemplares_disponibles": {"$gt": 0}},
        {"$inc": {"ejemplares_disponibles": -1}},
        return_document=True,
    )
    if not disponible:
        flash("No hay ejemplares disponibles de ese libro.", "warning")
        return redirect(url_for("admin_panel"))

    db.prestamos.insert_one({
        "usuario_id": usuario["_id"],
        "usuario_nombre": usuario["nombre"],
        "matricula": matricula,
        "libro_id": libro["_id"],
        "libro_titulo": libro["titulo"],
        "codigo_prestamo": "PR-" + uuid.uuid4().hex[:6].upper(),
        "fecha_prestamo": ahora(),
        "fecha_devolucion": None,
        "estado": "activo",
    })
    flash(f"Préstamo registrado para {usuario['nombre']}.", "success")
    return redirect(url_for("admin_panel"))

@app.route("/admin/prestamo/<prestamo_id>/devolver", methods=["POST"])
@admin_required
def admin_devolver(prestamo_id):
    prestamo = db.prestamos.find_one({"_id": ObjectId(prestamo_id), "estado": "activo"})
    if not prestamo:
        flash("El préstamo no existe o ya fue devuelto.", "warning")
        return redirect(url_for("admin_panel"))
    quiso_cupon = request.form.get("usar_cupon") == "1"
    try:
        cupo_aplicado = registrar_devolucion(prestamo, quiso_cupon)
        if quiso_cupon and not cupo_aplicado:
            flash("La devolución se registró, pero el usuario no tenía cupones disponibles.", "warning")
        else:
            flash("Devolución registrada." + (" Cupón gratis aplicado." if cupo_aplicado else ""), "success")
    except ValueError as error:
        flash(str(error), "warning")
    except Exception:
        app.logger.exception("No se pudo registrar la devolución manual.")
        flash("No se pudo registrar la devolución. Inténtalo de nuevo.", "danger")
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
    db.usuarios.delete_one({"_id": ObjectId(usuario_id)})
    flash("Usuario eliminado.", "success")
    return redirect(url_for("admin_usuarios"))

# ------------------------------------------------------------------
# Cupones QR acumulables para devoluciones gratuitas
# ------------------------------------------------------------------
@app.route("/cupon/<codigo>", methods=["GET", "POST"])
@login_required
def cupon_publico(codigo):
    codigo = codigo.strip().upper()
    cupon = db.cupones.find_one({"codigo": codigo})
    if not cupon:
        flash("Cupón no encontrado.", "danger")
        return redirect(url_for("index"))
    ya_canjeado = bool(db.canjes_cupones.find_one({"cupon_id": cupon["_id"], "usuario_id": ObjectId(session["usuario_id"])}))
    agotado = int(cupon.get("canjeos", 0)) >= int(cupon.get("max_canjeos", 1))
    vencido = bool(cupon.get("vence_en") and cupon["vence_en"] < ahora())
    if request.method == "POST":
        ok, mensaje = canjear_cupon(codigo, session["usuario_id"])
        flash(mensaje, "success" if ok else "warning")
        return redirect(url_for("perfil") if ok else url_for("cupon_publico", codigo=codigo))
    saldo = cupones_usuario(session["usuario_id"])
    return render_template("cupon.html", cupon=cupon, ya_canjeado=ya_canjeado, agotado=agotado, vencido=vencido, saldo=saldo)


@app.route("/mis-cupones")
@login_required
def mis_cupones():
    usuario = db.usuarios.find_one({"_id": ObjectId(session["usuario_id"])})
    canjes = list(db.canjes_cupones.find({"usuario_id": ObjectId(session["usuario_id"])}).sort("canjeado_en", -1))
    return render_template("mis_cupones.html", usuario=usuario, canjes=canjes, saldo=int((usuario or {}).get("cupones_devolucion", 0) or 0))


@app.route("/admin/cupon/nuevo", methods=["POST"])
@admin_required
def admin_cupon_nuevo():
    nombre = request.form.get("nombre", "").strip()[:80]
    descripcion = request.form.get("descripcion", "").strip()[:240]
    try:
        max_canjeos = int(request.form.get("max_canjeos", "1"))
        cupones_por_canje = int(request.form.get("cupones_por_canje", "1"))
    except ValueError:
        flash("Los cupos y cupones por canje deben ser números enteros.", "danger")
        return redirect(url_for("admin_panel"))
    if not nombre or not 1 <= max_canjeos <= 10000 or not 1 <= cupones_por_canje <= 50:
        flash("Revisa el nombre, el cupo (1–10,000) y los cupones por escaneo (1–50).", "danger")
        return redirect(url_for("admin_panel"))
    codigo = uuid.uuid4().hex[:10].upper()
    db.cupones.insert_one({
        "codigo": codigo, "nombre": nombre,
        "descripcion": descripcion or "Una devolución gratis por cupón.",
        "tipo": "devolucion_gratis", "max_canjeos": max_canjeos,
        "cupones_por_canje": cupones_por_canje, "canjeos": 0,
        "activo": True, "creado_en": ahora(), "vence_en": None,
    })
    flash(f"Cupón QR creado. Código: {codigo}. Cada canje entrega {cupones_por_canje} cupón(es) y lo pueden usar {max_canjeos} persona(s).", "success")
    return redirect(url_for("admin_panel"))


@app.route("/admin/cupon/<cupon_id>/estado", methods=["POST"])
@admin_required
def admin_cupon_estado(cupon_id):
    cupon = db.cupones.find_one({"_id": ObjectId(cupon_id)})
    if cupon:
        db.cupones.update_one({"_id": cupon["_id"]}, {"$set": {"activo": not bool(cupon.get("activo", True))}})
        flash("Estado del QR actualizado.", "success")
    return redirect(url_for("admin_panel"))


@app.route("/health")
def health():
    try:
        if IS_LOCAL:
            db.libros.count_documents({})
        else:
            client.admin.command("ping")
        return {"ok": True, "database": "sqlite" if IS_LOCAL else "mongodb", "db": DB_NAME}, 200
    except Exception:
        app.logger.exception("Health check falló.")
        return {"ok": False, "database": "sqlite" if IS_LOCAL else "mongodb"}, 503


# ------------------------------------------------------------------
# Arranque
# ------------------------------------------------------------------
with app.app_context():
    try:
        init_db()
    except PyMongoError as error:
        app.logger.exception("No se pudo inicializar MongoDB Atlas. Revisa MONGO_URI y Network Access.")
        raise RuntimeError("No se pudo inicializar MongoDB. Verifica MONGO_URI y el acceso de red de Atlas.") from error

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")), debug=os.getenv("FLASK_DEBUG", "true").lower() == "true")