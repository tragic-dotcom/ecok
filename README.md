# Biblioteca CBTIS 272 · Anderson

**Un solo proyecto para probar en tu computadora y publicar en GitHub + Render.** Se conserva la interfaz original del archivo `Anderson-Biblioteca-ATLAS`: catálogo, corona de acceso administrador, login administrativo dedicado, bandeja desplegable, modo claro/oscuro, gestión de libros, apartados, préstamos, comprobantes QR y administración de usuarios.

## Qué conserva y qué agrega

- Catálogo, detalle, registro e inicio de sesión de lectores.
- Perfil y credencial QR.
- Apartados temporales de 5 minutos, contador, confirmación, cancelación y liberación por vencimiento.
- Préstamos, devoluciones y comprobantes públicos con QR.
- Acceso de administrador mediante la corona; panel de libros, préstamos y usuarios.
- Modo claro/oscuro y bandeja de apartados.
- Ocho libros de muestra que se insertan solo si la colección `libros` está vacía. No sustituyen un catálogo existente.
- Cupones QR de devolución gratuita creados únicamente desde el panel de administrador.
- Monedero de cupones acumulables en el perfil y página de historial.

## Ejecutar localmente en Windows / Visual Studio Code

1. Extrae el ZIP y abre la carpeta `Anderson-Biblioteca-UNIFICADO`.
2. Haz doble clic en `INICIAR_LOCAL.bat`. Crea el entorno virtual e instala las dependencias sin tener que activar `Activate.ps1`.
3. Abre `http://127.0.0.1:5000`.

También puedes ejecutarlo manualmente desde PowerShell, dentro de la carpeta del proyecto:

```powershell
py -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
$env:DATABASE_MODE="local"
.venv\Scripts\python.exe app.py
```

El modo local usa SQLite en `instance/biblioteca.local.sqlite3` y crea una clave de sesión persistente en `instance/local_secret_key.txt`. No requiere MongoDB Atlas ni `MONGO_URI`. La base local permanece entre reinicios; para reiniciar datos demo, detén Flask y elimina la carpeta `instance/`.

### Administrador local

- Usuario: `brocoly`
- Contraseña: `4`
- Acceso: botón de corona en la barra superior o `/admin/login`.

La contraseña es solo para pruebas locales. En Render establece una contraseña privada y más segura en `ADMIN_PASSWORD`.

## Libros de demostración

Si la colección `biblioteca_db.libros` no tiene documentos, se cargan ocho títulos: *El principito*, *Cien años de soledad*, *Don Quijote de la Mancha*, *La tregua*, *Coraline*, *Mujercitas*, *El diario de Ana Frank* y *Hábitos atómicos*. Se insertan una sola vez y después puedes agregarlos, activarlos o desactivarlos desde Administración.

## Cupones QR acumulables

Entra como administrador y baja hasta **Cupones QR · Devolución gratis**.

Al crear una campaña puedes decidir:

- **Personas / canjes máximos:** cuántas cuentas pueden canjear ese QR. Un límite `1` equivale a QR global de un solo uso; `10` permite hasta diez cuentas.
- **Cupones por escaneo:** cuántos créditos recibe cada cuenta que canjea ese QR, de 1 a 50.
- **Días de vigencia:** `0` significa que no vence; otro valor establece su caducidad.

Cada cuenta puede canjear cada QR una sola vez. Si la misma cuenta escanea dos o más QR distintos, los créditos se acumulan en `usuarios.cupones_devolucion`. El administrador puede cambiar el límite total y los créditos por canje mientras el cupón siga activo, además de desactivarlo o reactivarlo. Los canjes anteriores no se alteran al cambiar reglas.

Al registrar una devolución mediante QR o desde la tabla de préstamos, el administrador puede marcar **Aplicar cupón**. Se consume un crédito y el préstamo queda registrado con `cupon_devolucion_usado = true`. El usuario consulta el saldo y el historial en Perfil → Cupones.

El proyecto original no tiene un módulo de multas ni cargos monetarios; por eso el cupón se registra como beneficio de devolución gratis y se consume en el proceso de recepción del libro, no como un reembolso de dinero.

Colecciones añadidas: `cupones` y `canjes_cupones`. El índice único de `canjes_cupones` evita que una cuenta canjee el mismo QR dos veces.

## Un mismo código para local y Render

El modo se selecciona automáticamente con `DATABASE_MODE=auto`:

- Sin `MONGO_URI`: usa SQLite local.
- Con `MONGO_URI`: utiliza MongoDB.
- La configuración `render.yaml` fuerza `DATABASE_MODE=mongo` para producción.

` .env.example` muestra las variables y el formato de Atlas. Copia el archivo a `.env` solo si lo necesitas localmente. El `.env` real no se sube a GitHub; `.gitignore` excluye `.env`, SQLite, `instance/` y entornos virtuales.

## Publicar el mismo proyecto en GitHub + Render

1. Sube el contenido de esta carpeta al repositorio de GitHub. Incluye `render.yaml`, `.env.example`, `app.py`, `local_store.py`, `templates/` y `static/`.
2. En Render selecciona **New → Blueprint** y conecta el repositorio.
3. Render utiliza:
   - Build: `pip install -r requirements.txt`
   - Start: `gunicorn app:app --workers 2 --threads 4 --timeout 120`
   - Health check: `/health`
4. En Render → Environment completa:

| Variable | Valor |
|---|---|
| `DATABASE_MODE` | `mongo` (ya está en `render.yaml`) |
| `MONGO_URI` | URI real de MongoDB Atlas |
| `MONGO_DB` | `biblioteca_db` (ya configurado) |
| `SECRET_KEY` | Render la genera automáticamente |
| `ADMIN_USERNAME` | `brocoly` (ya configurado) |
| `ADMIN_PASSWORD` | Contraseña privada segura para el administrador |
| `APP_BASE_URL` | URL pública de Render; opcional si Render expone `RENDER_EXTERNAL_URL` |
| `COOKIE_SECURE` | `true` (ya configurado) |
| `FLASK_DEBUG` | `false` (ya configurado) |

5. En Atlas, utiliza un usuario de base de datos con permisos de lectura/escritura y habilita el acceso de red necesario para Render. Atlas debe permitir transacciones para los apartados y canjes QR.

Los datos de SQLite local no se sincronizan automáticamente con Atlas. Los libros demo se cargarán en Atlas solo si la colección `libros` está vacía al iniciar.

## Comandos para subir a un repositorio nuevo

```bash
git init
git branch -M main
git add .
git commit -m "Anderson Biblioteca: cupones QR acumulables y libros demo"
git remote add origin https://github.com/TU_USUARIO/TU_REPOSITORIO.git
git push -u origin main
```

No subas `.env`, `instance/`, claves locales, archivos SQLite ni el historial de otro proyecto. El archivo `.env.example` sí se puede subir porque contiene solo marcadores y campos vacíos.

## Instalar como aplicación en el celular o computadora (PWA)

Después de subir los cambios a GitHub y completar el despliegue de Render, abre la URL HTTPS pública del servicio. En la barra superior aparece el botón **Instalar**.

- **Android / Chrome:** pulsa **Instalar** y acepta el aviso. Si el navegador no muestra el aviso, abre el menú ⋮ y elige **Instalar aplicación** o **Añadir a pantalla principal**.
- **iPhone / Safari:** abre la URL en Safari, pulsa **Compartir** → **Añadir a pantalla de inicio** → **Añadir**.
- **Windows / macOS / Chrome o Edge:** pulsa **Instalar** en la barra superior de la página o usa el icono de instalación de la barra de direcciones.

La aplicación aparece con el icono de Biblioteca CBTIS 272 y abre en una ventana independiente, directamente en el catálogo. Si el usuario ya inició sesión en ese navegador, su sesión puede continuar mientras la cookie siga vigente; de lo contrario tendrá que iniciar sesión normalmente.

La PWA guarda archivos estáticos (estilos, scripts e iconos) para acelerar la apertura. Las cuentas, libros, apartados, préstamos y cupones siguen consultándose en el servidor, así que para esas funciones se requiere internet. No es un APK ni se publica automáticamente en Google Play o App Store; se instala desde la web segura de Render.
