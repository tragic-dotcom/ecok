# Biblioteca CBTIS 272 · Anderson

Aplicación Flask para catálogo de libros, apartados temporales, préstamos, credenciales QR y administración de usuarios.

## Qué conserva y qué se añadió

Se conserva el tema del proyecto: **biblioteca**. Se mantienen catálogo, detalle de libros, registro e inicio de sesión de lectores, perfil con credencial QR, apartados, confirmación, cancelación, vencimiento, comprobante público, préstamos y devoluciones, alta/activación de libros y administración de usuarios.

Mejoras de esta versión:

- Botón de corona en la barra superior para entrar directamente al administrador.
- Cuenta administrativa creada automáticamente a partir de las variables `ADMIN_USERNAME` y `ADMIN_PASSWORD`.
- Bandeja superior de biblioteca que baja desde la parte superior y vuelve a subir. Muestra apartados pendientes, contador de 5 minutos, préstamos confirmados y enlaces a comprobantes.
- Modo claro/oscuro disponible desde cualquier pantalla; la preferencia se guarda en el navegador.
- Rediseño visual orientado a biblioteca, portadas, catálogo y panel administrativo.
- Contador con segundos calculados a partir de la hora registrada por el servidor.
- Vencimientos liberan inventario mediante una transición condicional en MongoDB; el ejemplar se repone una sola vez.
- Apartar y confirmar usan transacciones de MongoDB para mantener sincronizados `libros`, `apartados` y `prestamos`.
- El QR usa la URL pública configurada en `APP_BASE_URL` para que abra el comprobante en Render.

## Cuenta de administrador

- Usuario: `brocoly`
- Contraseña inicial solicitada: `4`
- Acceso: botón con corona o `/admin/login`

La cuenta se crea/actualiza al iniciar el servidor según `ADMIN_USERNAME` y `ADMIN_PASSWORD`. La contraseña `4` es débil; cámbiala por una contraseña larga antes de publicar el sitio para usuarios reales.

## Ejecutar localmente en Windows / Visual Studio Code

1. Extrae la carpeta del proyecto y ábrela en VS Code.
2. Crea el entorno virtual e instala dependencias:

```powershell
py -m venv .venv
.venv\Scripts\Activate.ps1
py -m pip install -r requirements.txt
```

3. Copia `.env.example` a `.env` y completa una conexión real de MongoDB Atlas:

```powershell
Copy-Item .env.example .env
notepad .env
```

4. Genera una clave para `SECRET_KEY`:

```powershell
py -c "import secrets; print(secrets.token_urlsafe(48))"
```

5. Ejecuta:

```powershell
py app.py
```

6. Abre `http://127.0.0.1:5000`. Esta carpeta es la versión **Atlas/producción** y requiere una URI real de MongoDB Atlas. Para pruebas sin conexión usa el ZIP separado `Anderson-Biblioteca-LOCAL-Visual-Studio.zip`.

## Variables de Render

Crea un Web Service desde el repositorio de GitHub, selecciona Python y configura:

| Campo | Valor |
|---|---|
| Build Command | `pip install -r requirements.txt` |
| Start Command | `gunicorn app:app --workers 2 --threads 4 --timeout 120` |
| Health Check Path | `/` |

En **Render → Environment**, agrega estas variables:

| Key | Value |
|---|---|
| `DATABASE_MODE` | `mongo` |
| `MONGO_URI` | Cadena de conexión de tu clúster MongoDB Atlas |
| `MONGO_DB` | `biblioteca_db` |
| `SECRET_KEY` | Genera un valor aleatorio largo; `render.yaml` también puede generarlo automáticamente |
| `ADMIN_USERNAME` | `brocoly` |
| `ADMIN_PASSWORD` | `4` (cambiar por una más segura antes de hacer público el sitio) |
| `APP_BASE_URL` | `https://TU-SERVICIO.onrender.com` |
| `COOKIE_SECURE` | `true` |
| `FLASK_DEBUG` | `false` |

`render.yaml` ya incluye build/start command y las variables. Las variables marcadas `sync: false` se deben completar manualmente en el panel de Render. No se incluye tu URI real de Atlas dentro del repositorio.

## MongoDB Atlas

La aplicación utiliza la base `biblioteca_db` y estas colecciones:

- `usuarios`
- `libros`
- `apartados`
- `prestamos`

En Atlas crea un usuario de base de datos con permisos de lectura/escritura sobre esa base y agrega en Network Access el acceso de red necesario para Render. Copia la URI desde **Connect → Drivers** y colócala como `MONGO_URI` en Render, nunca en un archivo versionado.

## Flujo de apartado temporal

1. Un lector inicia sesión y elige un libro disponible.
2. Flask y MongoDB verifican disponibilidad; el ejemplar se descuenta de `ejemplares_disponibles` y se crea el apartado pendiente con su hora de creación y vencimiento de cinco minutos.
3. El lector puede confirmar antes de vencer; la operación cambia el apartado a confirmado y crea el préstamo dentro de una transacción.
4. Si cancela o vence, se cambia el estado y se devuelve el ejemplar al inventario una sola vez.
5. El préstamo confirmado genera un código y QR que abre `/comprobante/<codigo>` en la URL pública.
6. El personal puede registrar la devolución escaneando el código o desde el panel; una devolución repetida no agrega existencias dos veces.

## Seguridad y GitHub

- No subas `.env`, `.git`, claves, contraseñas ni URI de Atlas.
- El `.gitignore` excluye `.env`, entornos virtuales y archivos locales.
- El ZIP de entrega no contiene el `.env` que venía dentro del archivo enviado ni el historial `.git` original.
- El QR público del préstamo muestra los datos del comprobante que usa la aplicación; no coloques contraseñas, URI ni secretos en él.

## Importante antes de subir a GitHub

El ZIP original que se recibió incluía un `.env` y ese archivo aparecía seguido por Git. Esta versión de entrega **no incluye** `.env` ni `.git`. Si la versión anterior ya se subió a GitHub, elimina el archivo del seguimiento y cambia las credenciales de Atlas y la `SECRET_KEY` porque el historial anterior pudo conservarlas:

```powershell
git rm --cached .env
git add .gitignore
git commit -m "Retira variables privadas del repositorio"
git push
```

Después actualiza `MONGO_URI` en Render con la nueva contraseña de tu usuario de Atlas. No basta con borrar el archivo si la contraseña antigua ya estuvo en un commit.
