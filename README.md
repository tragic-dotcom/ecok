# Anderson Biblioteca · CBTIS 272

Un solo proyecto y el mismo diseño para dos entornos:

- **Local:** SQLite persistente; no requiere MongoDB Atlas ni `MONGO_URI`.
- **Render/GitHub:** MongoDB Atlas con `DATABASE_MODE=mongo` configurado por `render.yaml`.

## Ejecutar localmente (Windows)

Extrae el proyecto, abre la carpeta `Anderson` y haz doble clic en `INICIAR_LOCAL.bat`. También puedes ejecutar desde PowerShell sin activar scripts:

```powershell
py -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
$env:DATABASE_MODE="local"
.venv\Scripts\python.exe app.py
```

Abre `http://127.0.0.1:5000`.

Administrador local de demostración: **brocoly / 4**. Esta contraseña es solo para pruebas locales; en Render debes configurar `ADMIN_PASSWORD` con una contraseña segura.

La base SQLite se guarda en `instance/biblioteca.local.sqlite3`. La clave de sesión local se genera en `instance/local_secret_key.txt`. Ambos quedan excluidos de Git.

## Catálogo inicial

Al arrancar, si `biblioteca_db.libros` está vacía, se cargan ocho libros de muestra. El proceso no duplica libros si vuelves a iniciar la aplicación. Puedes añadir más desde Administración.

## Cupones QR acumulables

El administrador crea campañas de cupones desde el panel:

- **Personas que pueden canjearlo:** límite total de canjes del QR. `1` significa un solo uso global; un número mayor permite que ese número de usuarios lo canjee.
- **Cupones por escaneo:** créditos que recibe cada usuario al canjear el QR. Se puede configurar de 1 a 50.
- Cada cuenta puede canjear cada QR una sola vez.
- Canjear QR diferentes suma créditos en `usuarios.cupones_devolucion`.
- El administrador puede desactivar un QR.
- Al recibir la devolución de un préstamo, el administrador puede marcar `Aplicar cupón`; el sistema consume un crédito y registra la devolución gratuita en el préstamo.

Colecciones nuevas: `cupones` y `canjes_cupones`. Los índices únicos evitan que una misma cuenta canjee el mismo QR dos veces.

## Publicar el mismo proyecto en GitHub + Render

Sube la carpeta completa `Anderson` a tu repositorio. No subas `.env` ni `instance/`; el `.gitignore` los excluye. En Render crea un Blueprint desde `render.yaml`.

Build: `pip install -r requirements.txt`

Start: `gunicorn app:app --workers 2 --threads 4 --timeout 120`

Health check: `/health`

Variables que debes completar en Render:

- `MONGO_URI`: cadena de MongoDB Atlas.
- `ADMIN_PASSWORD`: contraseña segura para el administrador `brocoly`.
- `APP_BASE_URL`: URL pública de Render (opcional, recomendada para los QR).

Render genera `SECRET_KEY` y configura `DATABASE_MODE=mongo`, `MONGO_DB=biblioteca_db`, `COOKIE_SECURE=true` y `FLASK_DEBUG=false`.

En Atlas utiliza un usuario de base de datos con lectura/escritura y habilita el acceso de red necesario para Render. Atlas debe ser un clúster compatible con transacciones porque los canjes QR se registran de forma atómica.

`.env.example` es una plantilla y sí se sube a GitHub. El `.env` real nunca se sube.
