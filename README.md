# Sneaker Point

Tienda minorista de tenis con catálogo público. Los compradores crean una cuenta para comprar y los proveedores proponen productos desde un portal separado. La gestión operativa del catálogo, proveedores y ventas se realiza fuera de esta aplicación.

La tienda ofrece búsqueda en el encabezado, guía de tallas, controles de accesibilidad y favoritos guardados en el almacenamiento local del navegador. Los favoritos no se sincronizan entre dispositivos ni cuentas.

## Accesos

- Compradores: catálogo público en `/`, registro/login, carrito, checkout e historial de pedidos.
- Proveedores: información y solicitud de cuenta en `/proveedores`; su acceso se habilita mediante la gestión externa antes de usar `/proveedor/login`. Los productos enviados quedan privados hasta que se publican desde esa gestión.

El checkout admite efectivo al recibir, transferencia y pagos con Mercado Pago. Los pagos externos se abren en una pestaña nueva y el inventario se reserva al crear el pedido; los pagos rechazados liberan la reserva. El catálogo ofrece tallas adultas e infantiles según el estilo o la descripción del modelo. Los datos de tarjeta se capturan directamente en Mercado Pago; la tienda no los almacena.

## Base de datos

Selecciona el motor mediante `DB_ENGINE`. Para PostgreSQL ejecuta [schema.sql](schema.sql); para SQL Server crea primero la base y ejecuta [schema_sqlserver.sql](schema_sqlserver.sql). Ambos esquemas crean las tablas de clientes, productos, proveedores, propuestas, pedidos, ventas y códigos OTP, y agregan el estilo del producto para organizar el catálogo por categoría. Para una base PostgreSQL existente, vuelve a ejecutar `schema.sql`; para una base SQL Server existente, ejecuta `schema_sqlserver.sql`.

Con PostgreSQL y `psql` configurado:

```powershell
psql "$env:DATABASE_URL" -f schema.sql
```

El esquema de PostgreSQL actualiza la restricción de `pedidos.metodo_pago` para permitir Mercado Pago también en bases existentes. En SQL Server, la restricción equivalente permite Mercado Pago al crear la tabla; si la tabla ya existía, actualiza su restricción `CHECK` antes de probar el checkout.

El inicio de sesión conserva la verificación de correo OTP mediante Resend. Las sesiones autenticadas de clientes y proveedores expiran después de 10 minutos sin solicitudes autenticadas; cada solicitud reinicia el contador y, al expirar una sesión de cliente, el carrito se conserva. Para confirmar compras se usa TOTP con una app autenticadora compatible (Google Authenticator o Microsoft Authenticator): el secreto se cifra en la base con `SECRET_KEY`, y el backend acepta una ventana de ±1 período de 30 segundos. Ejecuta el esquema de base de datos para agregar `totp_secret` y `totp_enabled` a clientes. Mantén `SECRET_KEY` estable entre reinicios para poder descifrar los secretos vinculados. Las cuentas antiguas que guardaban SHA-256 se migran al formato seguro de Werkzeug al iniciar sesión. Las cuentas nuevas usan Werkzeug desde el inicio. Las solicitudes de proveedor comienzan deshabilitadas y se habilitan mediante la gestión externa.

## Ejecución local

1. Instala dependencias: `pip install -r requirements.txt`.
2. Copia `.env.example` a `.env`, selecciona `DB_ENGINE=sqlserver` o `DB_ENGINE=postgres` y configura `SECRET_KEY` y las credenciales del motor. SQL Server requiere el controlador ODBC indicado por `DB_DRIVER`.
3. Ejecuta el script de esquema correspondiente en la base seleccionada.
4. Inicia con `python index.py` y abre `http://localhost:5030`.

No subas `.env` a Git. En producción usa secretos privados y configura `APP_ENV=production`, `OTP_DELIVERY_MODE=provider`, `RESEND_API_KEY` y `RESEND_FROM_EMAIL`. Ya no se requieren variables de Twilio. Resend requiere un dominio remitente verificado para envíos normales; `onboarding@resend.dev` es solo para pruebas.

## Despliegue en Vercel con Supabase

### Supabase

1. Crea un proyecto PostgreSQL y elige una región cercana a la región de Functions de Vercel.
2. En **SQL Editor**, ejecuta primero `schema.sql` y después `supabase_security.sql`.
3. En **Connect**, selecciona **Transaction pooler** y copia el URI. Usa el host, usuario y puerto que muestra Supabase; para este modo el puerto suele ser `6543`. Si la contraseña contiene caracteres reservados, codifícala para URL antes de insertarla en el URI.
4. El esquema crea las tablas, pero no carga productos. Importa el catálogo existente o agrega productos en la herramienta de gestión externa.

La tienda se conecta desde Flask con `DATABASE_URL`; no necesita la URL ni una clave pública de Supabase en el navegador. `supabase_security.sql` activa RLS y bloquea el acceso directo de `anon` y `authenticated`. La conexión de Flask debe usar el usuario privilegiado del URI de Supabase. Si la aplicación de gestión externa usa la Data API de Supabase, configura políticas RLS específicas para ella; nunca pongas una clave `service_role` en código del navegador.

### Vercel

1. Confirma los cambios y súbelos a la rama Git que usarás para producción. En Vercel importa ese repositorio y deja **Root Directory** en la raíz de Sneaker Point. Vercel detecta Flask desde `index.py`; no hace falta crear un wrapper dentro de `api/`.
2. En **Settings → Environment Variables**, agrega las variables de producción indicadas abajo y vuelve a desplegar después de guardarlas. Para Preview, usa otra base de datos de pruebas o desactiva esos despliegues para no escribir datos de prueba en producción.
3. Cuando el dominio de Vercel esté disponible, agrega `MERCADOPAGO_BASE_URL` con su origen HTTPS exacto, sin `/` al final. Para un dominio propio, agrégalo primero en Vercel y usa ese dominio aquí.
4. En la configuración de notificaciones Webhook de Mercado Pago, registra `https://TU-DOMINIO/pago/mercadopago/webhook` y activa eventos de pagos. Copia el secreto de firma del webhook a `MERCADOPAGO_WEBHOOK_SECRET`.
5. En Resend, verifica el dominio remitente y los registros DNS requeridos; configura ese remitente en `RESEND_FROM_EMAIL`.
6. La carpeta `public/static/` contiene los recursos estáticos que Vercel sirve por CDN. Los archivos `vercel.json` y `.vercelignore` preparan el runtime, el bundle y la exclusión de secretos.

Variables requeridas para producción:

- `APP_ENV=production`
- `OTP_DELIVERY_MODE=provider`
- `SECRET_KEY`: valor aleatorio y estable; cambiarlo invalida sesiones y secretos TOTP existentes.
- `OTP_HMAC_SECRET`: secreto aleatorio independiente y estable.
- `DB_ENGINE=postgres`
- `DATABASE_URL`: URI del **Transaction pooler** de Supabase.
- `DB_SSLMODE=require`
- `RESEND_API_KEY` y `RESEND_FROM_EMAIL`: clave de Resend y remitente verificado.
- `MERCADOPAGO_ACCESS_TOKEN`, `MERCADOPAGO_WEBHOOK_SECRET` y `MERCADOPAGO_BASE_URL` para habilitar checkout, confirmación y retorno de Mercado Pago.

Genera `SECRET_KEY` y `OTP_HMAC_SECRET` por separado con `python -c "import secrets; print(secrets.token_urlsafe(48))"` y guárdalos directamente en las variables de Vercel, nunca en Git. `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER` y `DB_PASS` no hacen falta cuando se define `DATABASE_URL`.

La app actual guarda las imágenes como URLs y usa una imagen remota de respaldo; no integra Cloudinary. Para producción con ventas reales, revisa el plan de Vercel: Hobby está limitado a uso personal/no comercial. Los proyectos Supabase Free con poca actividad pueden pausarse automáticamente, así que no garantizan disponibilidad continua.

## Railway

1. Sube el proyecto a un repositorio Git, sin `.env`.
2. Crea un servicio desde el repositorio en Railway y añade PostgreSQL.
3. Configura `DB_ENGINE=postgres`, `DATABASE_URL`, `DB_SSLMODE=require` y `SECRET_KEY` en variables del servicio.
4. Ejecuta `schema.sql` en la base alojada.
5. Railway usa [Procfile](Procfile) para iniciar Gunicorn. Genera el dominio público desde la configuración del servicio.
6. Gestiona las cuentas de proveedor y publica los modelos del catálogo mediante la aplicación de gestión externa.

## Render

1. Despliega el repositorio sin subir el archivo `.env`; configura en **Environment** las variables de base de datos y una `SECRET_KEY` aleatoria, privada y estable. No la cambies entre despliegues ni workers, porque se invalidan las sesiones de usuario.
2. Configura `MERCADOPAGO_ACCESS_TOKEN` con el token de acceso de la aplicación de Mercado Pago. `MERCADOPAGO_PUBLIC_KEY` y `MERCADOPAGO_WEBHOOK_SECRET` solo se necesitan para las funciones que los usan.
3. Define `MERCADOPAGO_BASE_URL` como el dominio HTTPS público del servicio, por ejemplo `https://sneakerpoint-o.onrender.com`, para configurar las URL de retorno del pago.
4. Usa `gunicorn --workers 2 --bind 0.0.0.0:$PORT index:app` como comando de inicio y verifica los logs del servicio después del despliegue.

Para pruebas, usa el Access Token que empieza con `TEST-`, la URL sandbox que devuelve Mercado Pago y un usuario comprador de prueba. Para cobrar de verdad, usa credenciales de producción (`APP_USR-`) y una cuenta real; no mezcles cuentas de prueba con credenciales de producción.

Las imágenes deben usar URLs públicas. La foto de portada y la imagen genérica de tenis son recursos remotos de demostración.
