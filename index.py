
from functools import wraps
from decimal import Decimal, InvalidOperation
import base64
import hashlib
import hmac
import io
import json
import logging
import math
import os
import random
import re
import secrets
import unicodedata
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import mercadopago
import psycopg2
import pyotp
import qrcode
from cryptography.fernet import Fernet, InvalidToken
from dotenv import load_dotenv
from flask import (
    Flask,
    Response,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from PIL import Image, ImageChops, ImageDraw, ImageFilter
from psycopg2.extras import RealDictCursor
from werkzeug.security import check_password_hash, generate_password_hash

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
load_dotenv()

app = Flask(__name__, static_folder="public/static", static_url_path="/static")
app.secret_key = os.getenv("SECRET_KEY") or os.urandom(32)
SESSION_IDLE_TIMEOUT = timedelta(minutes=1)


@app.before_request
def enforce_authenticated_session_timeout():
    if request.endpoint == "static" or not session.get("loggedin"):
        return None

    now = datetime.now(timezone.utc).timestamp()
    last_activity = session.get("_last_activity")
    if last_activity is None:
        session["_last_activity"] = now
        return None

    expired = (
        not isinstance(last_activity, (int, float))
        or not math.isfinite(last_activity)
        or (now >= last_activity and now - last_activity >= SESSION_IDLE_TIMEOUT.total_seconds())
    )
    if expired:
        role = session.get("role")
        cart = session.get("cart") if role == "customer" else None
        session.clear()
        if cart:
            session["pending_items"] = cart

        message = "Tu sesión expiró por inactividad. Inicia sesión de nuevo."
        if request.accept_mimetypes.best == "application/json":
            return jsonify({"error": message}), 401

        flash(message, "warning")
        login_endpoint = {
            "customer": "login",
            "provider": "provider_login",
        }.get(role, "login")
        return redirect(url_for(login_endpoint))

    session["_last_activity"] = now
    return None


@app.context_processor
def inject_session_idle_timeout():
    return {"session_idle_timeout_ms": int(SESSION_IDLE_TIMEOUT.total_seconds() * 1000)}


DB_HOST = os.getenv("DB_HOST")
DB_PORT = os.getenv("DB_PORT")
DB_NAME = os.getenv("DB_NAME")
DB_USER = os.getenv("DB_USER")
DB_PASS = os.getenv("DB_PASS")


DB_ENGINE = os.getenv("DB_ENGINE", "postgres").strip().lower()
DB_DRIVER = os.getenv("DB_DRIVER", "ODBC Driver 17 for SQL Server")
PRODUCT_STYLES = ("Deportivo", "Casual", "Moda", "Infantil", "Otro")
if DB_ENGINE not in {"postgres", "sqlserver"}:
    raise ValueError("DB_ENGINE debe ser 'postgres' o 'sqlserver'.")

MP_ACCESS_TOKEN = os.getenv("MERCADOPAGO_ACCESS_TOKEN", "").strip()
MP_PUBLIC_KEY = os.getenv("MERCADOPAGO_PUBLIC_KEY", "")
MP_WEBHOOK_SECRET = os.getenv("MERCADOPAGO_WEBHOOK_SECRET", "")
MP_BASE_URL = os.getenv("MERCADOPAGO_BASE_URL", "").strip().rstrip("/")
if MP_BASE_URL:
    parsed_mp_base_url = urlsplit(MP_BASE_URL)
    if parsed_mp_base_url.scheme != "https" or not parsed_mp_base_url.netloc:
        raise ValueError("MERCADOPAGO_BASE_URL debe ser una URL pública HTTPS.")

mp_sdk = mercadopago.SDK(MP_ACCESS_TOKEN) if MP_ACCESS_TOKEN else None
APP_ENV = os.getenv("APP_ENV", "production").strip().lower()
OTP_DELIVERY_MODE = os.getenv("OTP_DELIVERY_MODE", "provider").strip().lower()
if OTP_DELIVERY_MODE not in {"provider", "console"}:
    raise ValueError("OTP_DELIVERY_MODE debe ser 'provider' o 'console'.")
if OTP_DELIVERY_MODE == "console" and APP_ENV != "development":
    raise ValueError("OTP_DELIVERY_MODE=console solo se permite con APP_ENV=development.")
logging.info("OTP delivery mode configured: %s", OTP_DELIVERY_MODE)


def _generate_otp():
    return f"{secrets.randbelow(1000000):06d}"


def _otp_hash(code):
    secret = (os.getenv("OTP_HMAC_SECRET") or app.secret_key).encode("utf-8")
    return hmac.new(secret, str(code).encode("utf-8"), hashlib.sha256).hexdigest()


def _totp_cipher():
    secret_key = app.secret_key
    if isinstance(secret_key, str):
        secret_key = secret_key.encode("utf-8")
    key = base64.urlsafe_b64encode(hashlib.sha256(secret_key).digest())
    return Fernet(key)


def _encrypt_totp_secret(secret):
    return _totp_cipher().encrypt(secret.encode("utf-8")).decode("ascii")


def _decrypt_totp_secret(encrypted_secret):
    try:
        return _totp_cipher().decrypt(encrypted_secret.encode("ascii")).decode("utf-8")
    except InvalidToken as error:
        logging.exception("Could not decrypt a customer TOTP secret")
        raise RuntimeError(
            "No se pudo leer el secreto TOTP. Verifica que SECRET_KEY sea estable."
        ) from error


def _verify_totp(secret, code):
    if not re.fullmatch(r"\d{6}", str(code or "")):
        return False
    return pyotp.TOTP(secret).verify(str(code), valid_window=1)


def _totp_setup_for_customer(user_id, email):
    customer = _db_query(
        "SELECT totp_secret, totp_enabled FROM clientes WHERE id_clientes=%s",
        (user_id,),
        fetch_one=True,
    )
    if not customer:
        return None
    if customer["totp_enabled"]:
        return {"enabled": True}

    encrypted_secret = customer["totp_secret"]
    if not encrypted_secret:
        secret = pyotp.random_base32()
        _db_query(
            """UPDATE clientes SET totp_secret=%s
               WHERE id_clientes=%s AND totp_secret IS NULL AND totp_enabled=FALSE""",
            (_encrypt_totp_secret(secret), user_id),
            commit=True,
        )
        customer = _db_query(
            "SELECT totp_secret, totp_enabled FROM clientes WHERE id_clientes=%s",
            (user_id,),
            fetch_one=True,
        )
        if not customer or not customer["totp_secret"]:
            raise RuntimeError("No se pudo guardar el secreto de la app autenticadora.")
        if customer["totp_enabled"]:
            return {"enabled": True}
        encrypted_secret = customer["totp_secret"]

    secret = _decrypt_totp_secret(encrypted_secret)
    provisioning_uri = pyotp.TOTP(secret).provisioning_uri(
        name=email,
        issuer_name="Sneaker Point",
    )
    image = qrcode.make(provisioning_uri)
    image_buffer = io.BytesIO()
    image.save(image_buffer, format="PNG")
    qr_data_url = "data:image/png;base64," + base64.b64encode(
        image_buffer.getvalue()
    ).decode("ascii")
    return {
        "enabled": False,
        "qr_data_url": qr_data_url,
        "manual_secret": secret,
    }


def _is_missing_totp_schema_column(error):
    message = str(error).lower()
    has_totp_column = "totp_secret" in message or "totp_enabled" in message
    missing_column_markers = ("does not exist", "invalid column", "unknown column")
    return has_totp_column and any(marker in message for marker in missing_column_markers)


def _create_otp_record(user_id, otp_type, code_hash):
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=5)
    conn = None
    cur = None
    try:
        conn = get_conn()
        cur = _cursor(conn)
        _execute(
            cur,
            "UPDATE codigos_otp SET usado=TRUE WHERE usuario_id=%s AND tipo=%s AND usado=FALSE",
            (user_id, otp_type),
        )
        _execute(
            cur,
            """INSERT INTO codigos_otp (usuario_id, codigo_hash, tipo, expira_en, usado, intentos)
               VALUES (%s, %s, %s, %s, FALSE, 0) RETURNING id""",
            (user_id, code_hash, otp_type, expires_at),
        )
        otp_id = _fetchone(cur)["id"]
        conn.commit()
        return otp_id, expires_at
    except Exception:
        if conn:
            conn.rollback()
        logging.exception("Could not create OTP record")
        raise
    finally:
        if cur:
            cur.close()
        if conn:
            conn.close()


def _create_otp(user_id, otp_type):
    code = _generate_otp()
    _, expires_at = _create_otp_record(user_id, otp_type, _otp_hash(code))
    return code, expires_at


def _send_email_otp(email, code):
    if OTP_DELIVERY_MODE == "console":
        logging.warning("[OTP DEV] LOGIN_EMAIL: %s", code)
        return
    api_key = os.getenv("RESEND_API_KEY", "").strip()
    from_email = os.getenv("RESEND_FROM_EMAIL", "").strip()
    if not api_key:
        raise RuntimeError("RESEND_API_KEY no está configurado.")
    if not from_email:
        raise RuntimeError("RESEND_FROM_EMAIL no está configurado.")
    try:
        import resend
        resend.api_key = api_key
        response = resend.Emails.send({
            "from": from_email,
            "to": [email],
            "subject": "Tu código de acceso - Sneaker Point",
            "html": f"<p>Tu código de verificación es <strong>{code}</strong>.</p><p>Caduca en 5 minutos.</p>",
        })
        email_id = (
            response.get("id")
            if isinstance(response, dict)
            else getattr(response, "id", None)
        )
        if email_id:
            logging.info("Resend accepted login OTP email id=%s", email_id)
        else:
            logging.info("Resend accepted login OTP request")
        return response
    except Exception as error:
        logging.exception("Resend OTP delivery failed")
        raise RuntimeError("No se pudo enviar el código por correo.") from error


def _latest_otp(user_id, otp_type):
    otp = _db_query(
        """SELECT id, codigo_hash, expira_en, usado, intentos
           FROM codigos_otp
           WHERE usuario_id=%s AND tipo=%s
           ORDER BY expira_en DESC, id DESC""",
        (user_id, otp_type),
        fetch_one=True,
    )
    return otp


def _otp_record_status(otp):
    if not otp:
        return "Solicita un código nuevo.", 400
    if otp["usado"]:
        return "Este código ya fue utilizado.", 400
    if int(otp["intentos"]) >= 3:
        return "Superaste el máximo de 3 intentos.", 429

    expires_at = otp["expira_en"]
    if isinstance(expires_at, str):
        expires_at = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if datetime.now(timezone.utc) >= expires_at:
        return "El código expiró. Solicita uno nuevo.", 400
    return None, 200


def _record_otp_attempt(otp, attempts=None):
    if attempts is not None:
        _db_query(
            "UPDATE codigos_otp SET intentos=%s WHERE id=%s",
            (attempts, otp["id"]),
            commit=True,
        )
        return attempts
    _db_query(
        "UPDATE codigos_otp SET intentos=intentos+1 WHERE id=%s AND intentos<3",
        (otp["id"],),
        commit=True,
    )
    updated = _db_query(
        "SELECT intentos FROM codigos_otp WHERE id=%s",
        (otp["id"],),
        fetch_one=True,
    )
    return int(updated["intentos"])


def _mark_otp_used(otp_id):
    _db_query(
        "UPDATE codigos_otp SET usado=TRUE WHERE id=%s",
        (otp_id,),
        commit=True,
    )


def _consume_otp(user_id, otp_type, code):
    if not re.fullmatch(r"\d{6}", str(code or "")):
        return False, "El código debe tener 6 dígitos.", 400
    otp = _latest_otp(user_id, otp_type)
    message, status = _otp_record_status(otp)
    if message:
        return False, message, status
    if not otp["codigo_hash"]:
        return False, "Este código no puede verificarse. Solicita uno nuevo.", 400

    if not hmac.compare_digest(str(otp["codigo_hash"]), _otp_hash(code)):
        attempts = _record_otp_attempt(otp)
        if attempts >= 3:
            return False, "Código incorrecto. Superaste el máximo de 3 intentos.", 429
        return False, f"Código incorrecto. Te quedan {3 - attempts} intento(s).", 400

    _mark_otp_used(otp["id"])
    return True, "Código verificado.", 200


def get_conn():
    if DB_ENGINE == "sqlserver":
        try:
            import pyodbc
        except ImportError as error:
            raise RuntimeError("DB_ENGINE=sqlserver requiere instalar pyodbc desde requirements.txt.") from error

        server = DB_HOST or "localhost"
        if DB_PORT:
            server = f"{server},{DB_PORT}"

        def odbc_value(value):
            return "{" + str(value or "").replace("}", "}}") + "}"

        connection_string = (
            f"DRIVER={odbc_value(DB_DRIVER)};"
            f"SERVER={odbc_value(server)};"
            f"DATABASE={odbc_value(DB_NAME)};"
            f"UID={odbc_value(DB_USER)};"
            f"PWD={odbc_value(DB_PASS)};"
            f"TrustServerCertificate={os.getenv('DB_TRUST_SERVER_CERTIFICATE', 'yes')};"
        )
        return pyodbc.connect(connection_string)
    database_url = os.getenv("DATABASE_URL")
    if database_url:
        return psycopg2.connect(database_url, sslmode=os.getenv("DB_SSLMODE", "require"))
    return psycopg2.connect(
        host=DB_HOST,
        port=DB_PORT,
        database=DB_NAME,
        user=DB_USER,
        password=DB_PASS,
    )


def _sqlserver_sql(sql):
    sql = re.sub(r"\b([A-Za-z_][\w.]*)\s+ILIKE\s+(%s)", r"LOWER(\1) LIKE LOWER(\2)", sql, flags=re.IGNORECASE)
    sql = re.sub(
        r"STRING_AGG\s*\(\s*(?:DISTINCT\s+)?([^,]+),\s*('[^']*')\s+ORDER BY\s+([^)]+)\)",
        r"STRING_AGG(\1, \2) WITHIN GROUP (ORDER BY \3)",
        sql,
        flags=re.IGNORECASE,
    )

    returning = re.search(
        r"\bINSERT\s+INTO\s+([\w.]+)\s*(\([^)]*\))\s*VALUES\s*(\([^)]*\))\s*RETURNING\s+(\w+)",
        sql,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if returning:
        sql = (
            f"INSERT INTO {returning.group(1)} {returning.group(2)} "
            f"OUTPUT INSERTED.{returning.group(4)} VALUES {returning.group(3)}"
        )

    if re.search(r"\bFOR\s+UPDATE\b", sql, flags=re.IGNORECASE):
        for table in ("productos", "productos_proveedor", "pedidos"):
            sql = re.sub(
                rf"\b(FROM|JOIN)\s+{table}\b(?!\s+WITH\b)(?=\s+(?:WHERE|FOR\s+UPDATE))",
                rf"\1 {table} WITH (UPDLOCK, ROWLOCK)",
                sql,
                flags=re.IGNORECASE,
            )
    sql = re.sub(r"\s+FOR\s+UPDATE\b", "", sql, flags=re.IGNORECASE)
    sql = re.sub(r"\bTRUE\b", "1", sql, flags=re.IGNORECASE)
    sql = re.sub(r"\bFALSE\b", "0", sql, flags=re.IGNORECASE)

    limit = re.search(r"\bLIMIT\s+(\d+)\s*$", sql, flags=re.IGNORECASE)
    if limit:
        if not re.search(r"\bORDER\s+BY\b", sql, flags=re.IGNORECASE):
            raise ValueError("Las consultas SQL Server con LIMIT requieren ORDER BY.")
        sql = sql[:limit.start()].rstrip() + f" OFFSET 0 ROWS FETCH NEXT {limit.group(1)} ROWS ONLY"

    if re.search(r"UPDATE\s+productos\s+\w+\s+SET\s+stock\s*=", sql, flags=re.IGNORECASE):
        sql = re.sub(r"UPDATE\s+productos\s+\w+\s+SET\s+", "UPDATE p SET ", sql, count=1, flags=re.IGNORECASE)
        sql = re.sub(r"\bFROM\s*\(", "FROM productos AS p JOIN (", sql, count=1, flags=re.IGNORECASE)
        sql = re.sub(r"\)\s+lines\s+WHERE\s+p\.id_producto\s*=\s*lines\.id_producto", ") AS lines ON p.id_producto = lines.id_producto", sql, flags=re.IGNORECASE)
    return sql


def _execute(cur, sql, params=None):
    if DB_ENGINE == "sqlserver":
        sql = _sqlserver_sql(sql).replace("%s", "?")
    return cur.execute(sql, params or ())


def _row_as_dict(cur, row):
    if row is None or hasattr(row, "keys"):
        return row
    return dict(zip((column[0] for column in cur.description), row))


def _fetchone(cur):
    return _row_as_dict(cur, cur.fetchone())


def _fetchall(cur):
    return [_row_as_dict(cur, row) for row in cur.fetchall()]


def _cursor(conn):
    if DB_ENGINE == "postgres":
        return conn.cursor(cursor_factory=RealDictCursor)
    return conn.cursor()


def _database_error_types():
    if DB_ENGINE == "sqlserver":
        try:
            import pyodbc
        except ImportError:
            return ()
        return (pyodbc.Error,)
    return (psycopg2.Error,)


def _is_integrity_error(error):
    if DB_ENGINE == "sqlserver":
        try:
            import pyodbc
        except ImportError:
            return False
        return isinstance(error, pyodbc.IntegrityError)
    return isinstance(error, psycopg2.IntegrityError)


def _db_query(sql, params=None, fetch_one=False, fetch_all=False, commit=False):
    conn = None
    cur = None
    try:
        conn = get_conn()
        cur = _cursor(conn)
        _execute(cur, sql, params)
        if commit:
            conn.commit()
        elif fetch_one:
            return _fetchone(cur)
        elif fetch_all:
            return _fetchall(cur)
        return None
    except _database_error_types():
        if conn:
            conn.rollback()
        logging.exception("Database operation failed")
        raise
    finally:
        if cur:
            cur.close()
        if conn:
            conn.close()


def role_required(role, login_endpoint):
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if not session.get("loggedin") or session.get("role") != role:
                if request.accept_mimetypes.best == "application/json":
                    return jsonify({"error": "Tu sesión expiró. Inicia sesión y vuelve a intentar el pago."}), 401
                flash("Inicia sesión para acceder a esta sección.", "warning")
                return redirect(url_for(login_endpoint, next=request.path))
            if role == "provider":
                try:
                    account = _db_query(
                        "SELECT activo FROM proveedores WHERE id_proveedor=%s",
                        (session.get("id_proveedor"),), fetch_one=True,
                    )
                except Exception:
                    account = None
                if not account or not account["activo"]:
                    session.clear()
                    if request.accept_mimetypes.best == "application/json":
                        return jsonify({"error": "El acceso de proveedor no está activo."}), 403
                    flash("El acceso de proveedor no está activo.", "warning")
                    return redirect(url_for("provider_login"))
            return view(*args, **kwargs)
        return wrapped
    return decorator


customer_required = role_required("customer", "login")
provider_required = role_required("provider", "provider_login")


def password_matches(stored_hash, password):
    if not stored_hash:
        return False, False
    if stored_hash.startswith(("pbkdf2:", "scrypt:")):
        try:
            return check_password_hash(stored_hash, password), False
        except (TypeError, ValueError):
            return False, False
    legacy_hash = hashlib.sha256(password.encode()).hexdigest()
    return hmac.compare_digest(stored_hash, legacy_hash), True


def is_valid_password(password):
    return (
        8 <= len(password) <= 20
        and any(character.isupper() for character in password)
        and any(character.islower() for character in password)
        and any(character.isdigit() for character in password)
        and any(not character.isalnum() and not character.isspace() for character in password)
    )


def _normalize_mx_phone(phone):
    value = str(phone or "").strip()
    if not value or not re.fullmatch(r"[+0-9\s().-]+", value):
        return None
    digits = re.sub(r"[^0-9]", "", value)
    if value.startswith("+"):
        if not digits.startswith("52"):
            return None
        digits = digits[2:]
    elif len(digits) == 12 and digits.startswith("52"):
        digits = digits[2:]
    if len(digits) != 10:
        return None
    return f"+52{digits}"


def _save_normalized_customer_phone(user_id, phone):
    normalized = _normalize_mx_phone(phone)
    if normalized and normalized != str(phone or "").strip():
        _db_query(
            "UPDATE clientes SET telefono=%s WHERE id_clientes=%s",
            (normalized, user_id),
            commit=True,
        )
    return normalized


def safe_next(default_endpoint):
    next_path = request.form.get("next") or request.args.get("next")
    parsed = urlsplit(next_path or "")
    if next_path and next_path.startswith("/") and not next_path.startswith("//") and not parsed.netloc and "\\" not in next_path:
        return next_path
    return url_for(default_endpoint)


def _reconcile_mp_cart():
    pending_orders = session.get("mp_pending_order_carts", {})
    if not pending_orders:
        return

    cart = dict(session.get("cart", {}))
    remaining_orders = dict(pending_orders)
    for order_id, purchased_items in pending_orders.items():
        order = _db_query(
            "SELECT estado FROM pedidos WHERE id_pedido = %s AND id_clientes = %s",
            (int(order_id), session["id_cliente"]),
            fetch_one=True,
        )
        if not order or order["estado"] == "cancelado":
            remaining_orders.pop(order_id, None)
            continue
        if order["estado"] != "pagado":
            continue

        for cart_key, purchased_quantity in purchased_items.items():
            remaining_quantity = int(cart.get(cart_key, 0)) - int(purchased_quantity)
            if remaining_quantity > 0:
                cart[cart_key] = remaining_quantity
            else:
                cart.pop(cart_key, None)
        remaining_orders.pop(order_id, None)

    if cart != session.get("cart", {}):
        if cart:
            session["cart"] = cart
        else:
            session.pop("cart", None)
        session.modified = True
    if remaining_orders != pending_orders:
        if remaining_orders:
            session["mp_pending_order_carts"] = remaining_orders
        else:
            session.pop("mp_pending_order_carts", None)
        session.modified = True


def _remove_mp_order_from_cart(order_id):
    pending_orders = dict(session.get("mp_pending_order_carts", {}))
    purchased_items = pending_orders.pop(str(order_id), None)
    if purchased_items is None:
        session.pop("cart", None)
    else:
        cart = dict(session.get("cart", {}))
        for cart_key, purchased_quantity in purchased_items.items():
            remaining_quantity = int(cart.get(cart_key, 0)) - int(purchased_quantity)
            if remaining_quantity > 0:
                cart[cart_key] = remaining_quantity
            else:
                cart.pop(cart_key, None)
        if cart:
            session["cart"] = cart
        else:
            session.pop("cart", None)

    if pending_orders:
        session["mp_pending_order_carts"] = pending_orders
    else:
        session.pop("mp_pending_order_carts", None)
    session.modified = True


def _cart_details(cart_name="cart"):
    if cart_name == "cart" and session.get("role") == "customer":
        _reconcile_mp_cart()
    cart = session.get(cart_name, {})
    if not cart:
        return [], 0
    product_ids = []
    for key in cart:
        try:
            product_ids.append(int(key.split("_", 1)[0]))
        except (TypeError, ValueError):
            continue
    if not product_ids:
        session["cart"] = {}
        return [], 0
    marks = ", ".join(["%s"] * len(set(product_ids)))
    products = _db_query(
        f"SELECT * FROM productos WHERE id_producto IN ({marks}) AND activo = TRUE",
        tuple(sorted(set(product_ids))),
        fetch_all=True,
    )
    by_id = {product["id_producto"]: product for product in products}
    items = []
    total = 0
    for key, quantity in cart.items():
        try:
            product_id_text, size = key.split("_", 1)
            product = by_id.get(int(product_id_text))
            quantity = int(quantity)
        except (TypeError, ValueError):
            continue
        if product and quantity > 0:
            subtotal = product["precio"] * quantity
            items.append({"producto": product, "cantidad": quantity, "talla_seleccionada": size, "subtotal": subtotal, "cart_key": key})
            total += subtotal
    return items, total


def _cart_api_payload(items, total):
    return {
        "items": [{
            "cart_key": item["cart_key"],
            "name": item["producto"]["nombre"],
            "brand": item["producto"].get("marca") or "",
            "image": item["producto"].get("imagen_url") or "",
            "size": item["talla_seleccionada"],
            "price": float(item["producto"]["precio"]),
            "quantity": item["cantidad"],
            "stock": item["producto"]["stock"],
            "subtotal": float(item["subtotal"]),
        } for item in items],
        "count": sum(item["cantidad"] for item in items),
        "total": float(total),
    }


def _is_child_shoe(product):
    text = " ".join(
        str(product.get(field) or "")
        for field in ("nombre", "descripcion", "estilo")
    )
    normalized = "".join(
        character
        for character in unicodedata.normalize("NFD", text.lower())
        if not unicodedata.combining(character)
    )
    return any(term in normalized for term in ("infantil", "nino", "nina", "kids", "junior", "juvenil", "child"))


def _shoe_size_options(child_sized):
    half_sizes = range(47, 23, -1) if child_sized else range(60, 47, -1)
    return [
        f"{size // 2}{'.5' if size % 2 else ''}"
        for size in half_sizes
    ]


def _locked_cart_items(cur):
    cart_lines = []
    product_totals = {}
    for key, raw_quantity in session.get("cart", {}).items():
        try:
            product_id_text, size = key.split("_", 1)
            product_id = int(product_id_text)
            quantity = int(raw_quantity)
        except (AttributeError, TypeError, ValueError):
            raise ValueError("El carrito contiene un artículo inválido.")
        if product_id < 1 or quantity < 1:
            raise ValueError("El carrito contiene una cantidad inválida.")
        cart_lines.append((product_id, size, quantity))
        product_totals[product_id] = product_totals.get(product_id, 0) + quantity

    products = {}
    for product_id, requested_quantity in sorted(product_totals.items()):
        _execute(
            cur,
            "SELECT id_producto, nombre, descripcion, estilo, precio, stock FROM productos WHERE id_producto = %s AND activo = TRUE FOR UPDATE",
            (product_id,),
        )
        product = _fetchone(cur)
        if not product or product["stock"] < requested_quantity:
            raise ValueError(
                f"No hay stock suficiente para {product['nombre'] if product else 'uno de los modelos'}."
            )
        products[product_id] = product

    locked_items = []
    for product_id, size, quantity in cart_lines:
        product = products[product_id]
        if size not in _shoe_size_options(_is_child_shoe(product)):
            raise ValueError(f"La talla seleccionada no es válida para {product['nombre']}.")
        locked_items.append((product, quantity, size))
    return locked_items


def _restore_order_stock(cur, order_id):
    _execute(
        cur,
        """SELECT id_producto, SUM(cantidad) AS cantidad FROM ventas
           WHERE id_pedido=%s GROUP BY id_producto""",
        (order_id,),
    )
    for item in _fetchall(cur):
        _execute(
            cur,
            "UPDATE productos SET stock = stock + %s WHERE id_producto = %s",
            (item["cantidad"], item["id_producto"]),
        )


@app.route("/health")
def health():
    return {"status": "ok"}, 200


@app.route("/")
@app.route("/index")
def index():
    query = request.args.get("q", "").strip()
    try:
        if query:
            term = f"%{query}%"
            search_style_clause = " OR estilo ILIKE %s" if _chatbot_has_style_column() else ""
            search_parameters = (term, term, term, term) if search_style_clause else (term, term, term)
            productos = _db_query(
                "SELECT * FROM productos WHERE activo = TRUE "
                "AND (marca ILIKE %s OR nombre ILIKE %s OR descripcion ILIKE %s"
                + search_style_clause
                + ") ORDER BY nombre",
                search_parameters, fetch_all=True,
            )
        else:
            productos = _db_query("SELECT * FROM productos WHERE activo = TRUE ORDER BY nombre", fetch_all=True)
    except Exception:
        productos = []
        flash("El catálogo no está disponible por el momento.", "warning")
    pending_favorites = []
    if session.get("loggedin") and session.get("role") == "customer":
        pending_favorites = session.pop("pending_favorites", [])
    return render_template(
        "index.html",
        productos=productos,
        search_query=query,
        pending_favorites=pending_favorites,
        size_guide_adult=_CHATBOT_ADULT_SIZE_GUIDE,
        size_guide_children=_CHATBOT_CHILD_SIZE_GUIDE,
    )


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        lock_remaining = _customer_login_lock_remaining()
        if lock_remaining > 0:
            message = (
                "Demasiados intentos. Podrás volver a iniciar sesión cuando termine "
                "el bloqueo."
            )
            if request.accept_mimetypes.best == "application/json":
                return jsonify({
                    "error": message,
                    "retryAfter": math.ceil(lock_remaining),
                }), 429
            flash(message, "error")
            return _render_customer_login(status_code=429)

        pending_captcha = session.get("pending_login_captcha")
        if isinstance(pending_captcha, dict):
            now = datetime.now(timezone.utc).timestamp()
            created_at = pending_captcha.get("created_at")
            pending_is_fresh = (
                isinstance(created_at, (int, float))
                and 0 <= now - created_at < LOGIN_PUZZLE_LIFETIME.total_seconds()
            )
            if not pending_is_fresh:
                session.pop("pending_login_captcha", None)
                session.pop("customer_login_puzzle", None)
                message = "La verificación expiró. Inicia sesión de nuevo."
                if request.accept_mimetypes.best == "application/json":
                    return jsonify({"error": message}), 400
                flash(message, "error")
                return redirect(url_for("login"))

            puzzle = _load_login_puzzle("customer_login_puzzle")
            position = request.form.get("captcha_position", "")
            try:
                submitted_position = int(position)
                created_at = puzzle.get("created_at") if isinstance(puzzle, dict) else None
                puzzle_is_fresh = (
                    isinstance(created_at, (int, float))
                    and 0 <= now - created_at < LOGIN_PUZZLE_LIFETIME.total_seconds()
                )
                captcha_valid = (
                    isinstance(puzzle, dict)
                    and request.form.get("puzzle_id") == puzzle.get("id")
                    and puzzle_is_fresh
                    and abs(submitted_position - puzzle.get("target", -1000)) <= 5
                )
            except (TypeError, ValueError):
                captcha_valid = False

            if not captcha_valid:
                _new_customer_login_puzzle()
                message = "El CAPTCHA no coincide. Intenta resolver el nuevo reto."
                if request.accept_mimetypes.best == "application/json":
                    return jsonify({
                        "error": message,
                        "requiresCaptcha": True,
                    }), 400
                flash(message, "error")
                return _render_customer_login(status_code=400)

            session.pop("customer_login_puzzle", None)
            try:
                code, _ = _create_otp(pending_captcha["id_cliente"], "LOGIN_EMAIL")
                _send_email_otp(pending_captcha["correo"], code)
            except Exception as error:
                logging.exception("Could not start login OTP")
                message = str(error)
                _new_customer_login_puzzle()
                if request.accept_mimetypes.best == "application/json":
                    return jsonify({
                        "error": message,
                        "requiresCaptcha": True,
                    }), 503
                flash(message, "error")
                return _render_customer_login(status_code=503)

            session["pending_login"] = {
                "id_cliente": pending_captcha["id_cliente"],
                "nombre": pending_captcha["nombre"],
                "next": pending_captcha["next"],
            }
            session.pop("pending_login_captcha", None)
            if request.accept_mimetypes.best == "application/json":
                return jsonify({"requiresOtp": True, "destination": "email"}), 200
            return redirect(url_for("login", otp=1))

        email = request.form.get("correo", "").strip().lower()
        password = request.form.get("contraseña", "")
        session.pop("pending_login", None)
        try:
            customer = _db_query(
                "SELECT id_clientes, nombre, correo, contraseña FROM clientes WHERE LOWER(correo) = %s",
                (email,), fetch_one=True,
            )
        except Exception as error:
            logging.exception("Could not look up customer during login")
            message = "No fue posible verificar tus credenciales. Intenta de nuevo."
            if request.accept_mimetypes.best == "application/json":
                return jsonify({"error": message}), 503
            flash(message, "error")
            return _render_customer_login(status_code=503)
        valid, legacy = password_matches(customer["contraseña"], password) if customer else (False, False)
        if customer and valid:
            session.pop("customer_login_failures", None)
            session.pop("customer_login_blocked_until", None)
            session.pop("customer_login_puzzle", None)
            if legacy:
                _db_query("UPDATE clientes SET contraseña = %s WHERE id_clientes = %s", (generate_password_hash(password), customer["id_clientes"]), commit=True)
            _new_customer_login_puzzle()
            session["pending_login_captcha"] = {
                "id_cliente": customer["id_clientes"],
                "nombre": customer["nombre"],
                "correo": customer["correo"],
                "next": safe_next("index"),
                "created_at": datetime.now(timezone.utc).timestamp(),
            }
            if request.accept_mimetypes.best == "application/json":
                return jsonify({"requiresCaptcha": True}), 200
            flash("Resuelve el CAPTCHA para recibir tu código de verificación.", "info")
            return redirect(url_for("login", captcha=1))

        attempts = session.get("customer_login_failures", 0)
        if type(attempts) is not int or attempts < 0:
            attempts = 0
        attempts += 1
        session["customer_login_failures"] = attempts
        if attempts >= CUSTOMER_LOGIN_MAX_FAILURES:
            session["customer_login_blocked_until"] = (
                datetime.now(timezone.utc).timestamp()
                + CUSTOMER_LOGIN_LOCK_DURATION.total_seconds()
            )
            message = "Demasiados intentos. El inicio de sesión se bloqueó durante 3 minutos."
            if request.accept_mimetypes.best == "application/json":
                return jsonify({
                    "error": message,
                    "retryAfter": int(CUSTOMER_LOGIN_LOCK_DURATION.total_seconds()),
                }), 429
            flash(message, "error")
            return _render_customer_login(status_code=429)

        if request.accept_mimetypes.best == "application/json":
            return jsonify({
                "error": "Correo o contraseña incorrectos.",
                "attemptsRemaining": CUSTOMER_LOGIN_MAX_FAILURES - attempts,
            }), 401
        flash("Correo o contraseña incorrectos.", "error")
    elif request.args.get("otp") != "1" and request.args.get("captcha") != "1":
        session.pop("pending_login", None)
        session.pop("pending_login_captcha", None)
        session.pop("customer_login_puzzle", None)
    elif request.args.get("captcha") == "1":
        pending_captcha = session.get("pending_login_captcha")
        created_at = pending_captcha.get("created_at") if isinstance(pending_captcha, dict) else None
        if (
            not isinstance(created_at, (int, float))
            or not 0 <= datetime.now(timezone.utc).timestamp() - created_at
            < LOGIN_PUZZLE_LIFETIME.total_seconds()
        ):
            session.pop("pending_login_captcha", None)
            session.pop("customer_login_puzzle", None)
            flash("La verificación expiró. Inicia sesión de nuevo.", "error")
            return redirect(url_for("login"))
    return _render_customer_login()


@app.route("/login/verificar-otp", methods=["POST"])
def login_verificar_otp():
    pending = session.get("pending_login")
    if not pending:
        return jsonify({"error": "Inicia sesión primero."}), 401
    code = request.form.get("codigo") or (request.get_json(silent=True) or {}).get("codigo")
    valid, message, status = _consume_otp(pending["id_cliente"], "LOGIN_EMAIL", code)
    if not valid:
        return jsonify({"error": message}), status

    pending_items = session.pop("pending_items", {})
    pending_favorites = session.pop("pending_favorites", [])
    session.clear()
    session.update({
        "loggedin": True,
        "role": "customer",
        "id_cliente": pending["id_cliente"],
        "nombre_cliente": pending["nombre"],
    })
    session["_last_activity"] = datetime.now(timezone.utc).timestamp()
    if pending_items:
        session["cart"] = pending_items
    if pending_favorites:
        session["pending_favorites"] = pending_favorites
    destination = pending.get("next") or url_for("index")
    if request.accept_mimetypes.best == "application/json":
        return jsonify({"authenticated": True, "redirect": destination}), 200
    flash("Verificación completada. Ya puedes continuar.", "success")
    return redirect(destination)


@app.route("/login/reenviar-otp", methods=["POST"])
def login_reenviar_otp():
    pending = session.get("pending_login")
    if not pending:
        return jsonify({"error": "Inicia sesión primero."}), 401
    customer = _db_query(
        "SELECT correo FROM clientes WHERE id_clientes=%s",
        (pending["id_cliente"],), fetch_one=True,
    )
    if not customer:
        return jsonify({"error": "Usuario no encontrado."}), 404
    try:
        code, _ = _create_otp(pending["id_cliente"], "LOGIN_EMAIL")
        _send_email_otp(customer["correo"], code)
    except Exception as error:
        return jsonify({"error": str(error)}), 503
    return jsonify({"sent": True, "message": "Se envió un código nuevo."}), 200


@app.route("/registro", methods=["GET", "POST"])
def registro():
    if request.method == "POST":
        nombre = request.form.get("nombre", "").strip()
        apellido = request.form.get("apellido", "").strip()
        correo = request.form.get("correo", "").strip().lower()
        telefono = _normalize_mx_phone(request.form.get("telefono", ""))
        password = request.form.get("contraseña", "")

        if not all([nombre, apellido, correo, telefono, password]):
            if not telefono:
                flash("Ingresa los 10 dígitos de tu teléfono mexicano; se guardará con +52.", "error")
            else:
                flash("Completa todos los campos.", "error")
            return render_template("registro.html")
        if not is_valid_password(password):
            flash("La contraseña debe tener entre 8 y 20 caracteres e incluir mayúscula, minúscula, número y símbolo.", "error")
            return render_template("registro.html")

        try:
            password_hash = generate_password_hash(password)

            _db_query(
                """
                INSERT INTO clientes
                (nombre, apellido, correo, contraseña, telefono)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (nombre, apellido, correo, password_hash, telefono),
                commit=True,
            )

            flash("Cuenta creada. Inicia sesión para comprar.", "success")
            return redirect(url_for("login"))

        except Exception as e:
            if _is_integrity_error(e):
                logging.exception("ERROR DE INTEGRIDAD AL REGISTRAR USUARIO")
                flash("Ese correo ya tiene una cuenta.", "error")
                return render_template("registro.html")
            logging.exception("ERROR AL REGISTRAR USUARIO")
            flash("No fue posible crear la cuenta. Intenta de nuevo.", "error")

    return render_template("registro.html")


LOGIN_PUZZLE_WIDTH = 320
LOGIN_PUZZLE_HEIGHT = 140
LOGIN_PUZZLE_PIECE_SIZE = 52
LOGIN_PUZZLE_START_X = 10
LOGIN_PUZZLE_TOP = 43
LOGIN_PUZZLE_MAX_OFFSET = (
    LOGIN_PUZZLE_WIDTH - LOGIN_PUZZLE_START_X - LOGIN_PUZZLE_PIECE_SIZE
)
LOGIN_PUZZLE_MIN_OFFSET = 38
LOGIN_PUZZLE_LIFETIME = timedelta(minutes=5)
CUSTOMER_LOGIN_MAX_FAILURES = 3
CUSTOMER_LOGIN_LOCK_DURATION = timedelta(minutes=3)


def _new_login_puzzle(session_key):
    puzzle = {
        "id": secrets.token_urlsafe(16),
        "seed": secrets.randbits(32),
        "target": secrets.randbelow(
            LOGIN_PUZZLE_MAX_OFFSET - LOGIN_PUZZLE_MIN_OFFSET + 1
        ) + LOGIN_PUZZLE_MIN_OFFSET,
        "created_at": datetime.now(timezone.utc).timestamp(),
    }
    encrypted_payload = _totp_cipher().encrypt(json.dumps(puzzle).encode("utf-8"))
    session[session_key] = {
        "id": puzzle["id"],
        "payload": encrypted_payload.decode("ascii"),
    }
    return puzzle


def _new_customer_login_puzzle():
    return _new_login_puzzle("customer_login_puzzle")


def _load_login_puzzle(session_key):
    stored = session.get(session_key)
    if not isinstance(stored, dict):
        return None
    try:
        payload = _totp_cipher().decrypt(stored["payload"].encode("ascii"))
        puzzle = json.loads(payload.decode("utf-8"))
    except (InvalidToken, KeyError, TypeError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(puzzle, dict) or puzzle.get("id") != stored.get("id"):
        return None
    return puzzle


def _load_customer_login_puzzle():
    return _load_login_puzzle("customer_login_puzzle")


def _customer_login_lock_remaining():
    blocked_until = session.get("customer_login_blocked_until")
    if blocked_until is None:
        return 0
    if (
        type(blocked_until) not in (int, float)
        or not math.isfinite(blocked_until)
    ):
        session.pop("customer_login_blocked_until", None)
        session.pop("customer_login_failures", None)
        return 0

    remaining = blocked_until - datetime.now(timezone.utc).timestamp()
    if remaining <= 0:
        session.pop("customer_login_blocked_until", None)
        session.pop("customer_login_failures", None)
        return 0
    return remaining


def _render_customer_login(status_code=200):
    captcha_stage = isinstance(session.get("pending_login_captcha"), dict)
    puzzle = _load_customer_login_puzzle() if captcha_stage else None
    if captcha_stage and not isinstance(puzzle, dict):
        puzzle = _new_customer_login_puzzle()
    response = render_template(
        "login.html",
        captcha_stage=captcha_stage,
        puzzle_id=puzzle.get("id", "") if captcha_stage else "",
        login_lock_remaining=_customer_login_lock_remaining(),
    )
    return response, status_code


def _render_login_puzzle_image(puzzle, image_type):
    if not isinstance(puzzle, dict):
        return Response(status=404)

    image = Image.new("RGBA", (LOGIN_PUZZLE_WIDTH, LOGIN_PUZZLE_HEIGHT))
    draw = ImageDraw.Draw(image)
    for y in range(LOGIN_PUZZLE_HEIGHT):
        draw.line(
            (0, y, LOGIN_PUZZLE_WIDTH, y),
            fill=(28 + y // 5, 65 + y // 4, 105 + y // 3, 255),
        )

    pattern = random.Random(puzzle["seed"])
    for _ in range(32):
        x = pattern.randrange(LOGIN_PUZZLE_WIDTH)
        y = pattern.randrange(LOGIN_PUZZLE_HEIGHT)
        radius = pattern.randrange(8, 28)
        color = (
            pattern.randrange(80, 240),
            pattern.randrange(100, 240),
            pattern.randrange(120, 255),
            pattern.randrange(65, 155),
        )
        if pattern.randrange(2):
            draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill=color)
        else:
            draw.line((x, y, x + radius * 2, y + radius), fill=color, width=3)

    for x in range(12, LOGIN_PUZZLE_WIDTH, 24):
        for y in range(12, LOGIN_PUZZLE_HEIGHT, 24):
            draw.ellipse((x - 1, y - 1, x + 1, y + 1), fill=(255, 255, 255, 100))

    piece_mask = Image.new("L", (LOGIN_PUZZLE_PIECE_SIZE, LOGIN_PUZZLE_PIECE_SIZE))
    mask_draw = ImageDraw.Draw(piece_mask)
    mask_draw.rectangle((0, 10, 41, 51), fill=255)
    mask_draw.ellipse((9, 0, 33, 24), fill=255)
    mask_draw.ellipse((30, 20, 51, 41), fill=255)

    target_x = LOGIN_PUZZLE_START_X + puzzle["target"]
    if image_type == "piece":
        piece = image.crop((
            target_x,
            LOGIN_PUZZLE_TOP,
            target_x + LOGIN_PUZZLE_PIECE_SIZE,
            LOGIN_PUZZLE_TOP + LOGIN_PUZZLE_PIECE_SIZE,
        ))
        piece.putalpha(piece_mask)
        result = piece
    elif image_type == "background":
        hole = Image.new("RGBA", (LOGIN_PUZZLE_WIDTH, LOGIN_PUZZLE_HEIGHT), (10, 24, 40, 0))
        hole_mask = Image.new("L", hole.size)
        hole_mask.paste(
            piece_mask,
            (target_x, LOGIN_PUZZLE_TOP),
        )
        hole.putalpha(hole_mask.point(lambda alpha: alpha * 3 // 4))
        image = Image.alpha_composite(image, hole)

        expanded_mask = piece_mask.filter(ImageFilter.MaxFilter(5))
        outline_mask = ImageChops.subtract(expanded_mask, piece_mask)
        outline = Image.new("RGBA", piece_mask.size, (255, 255, 255, 220))
        outline.putalpha(outline_mask)
        image.alpha_composite(outline, (target_x, LOGIN_PUZZLE_TOP))
        result = image
    else:
        return Response(status=404)

    buffer = io.BytesIO()
    result.save(buffer, format="PNG")
    return Response(
        buffer.getvalue(),
        mimetype="image/png",
        headers={"Cache-Control": "no-store"},
    )


@app.route("/login/puzzle/<image_type>.png", methods=["GET"])
def customer_login_puzzle_image(image_type):
    return _render_login_puzzle_image(_load_customer_login_puzzle(), image_type)


@app.route("/proveedores")
def provider_landing():
    return render_template("proveedores.html")


@app.route("/proveedor/login", methods=["GET", "POST"])
def provider_login():
    if request.method == "POST":
        email = request.form.get("correo", "").strip().lower()
        password = request.form.get("contraseña", "")
        try:
            provider = _db_query(
                "SELECT id_proveedor, razon_social, password_hash, activo FROM proveedores WHERE LOWER(correo) = %s",
                (email,), fetch_one=True,
            )
        except Exception:
            provider = None
        valid, legacy = password_matches(provider["password_hash"], password) if provider else (False, False)
        if provider and valid and provider["activo"]:
            if legacy:
                _db_query("UPDATE proveedores SET password_hash = %s WHERE id_proveedor = %s", (generate_password_hash(password), provider["id_proveedor"]), commit=True)
            session.clear()
            session.update({"loggedin": True, "role": "provider", "id_proveedor": provider["id_proveedor"], "nombre_proveedor": provider["razon_social"]})
            session["_last_activity"] = datetime.now(timezone.utc).timestamp()
            return redirect(safe_next("provider_dashboard"))
        flash("Credenciales incorrectas o cuenta pendiente de autorización.", "error")
    return render_template("provider_login.html")


@app.route("/proveedor/registro", methods=["GET", "POST"])
def provider_register():
    if request.method == "POST":
        name = request.form.get("razon_social", "").strip()
        contact = request.form.get("contacto", "").strip()
        email = request.form.get("correo", "").strip().lower()
        phone = request.form.get("telefono", "").strip()
        location = request.form.get("localidad", "").strip()
        password = request.form.get("contraseña", "")
        if not all([name, contact, email, phone, password]):
            flash("Completa los datos requeridos.", "error")
            return render_template("provider_register.html")
        if not is_valid_password(password):
            flash("La contraseña debe tener entre 8 y 20 caracteres e incluir mayúscula, minúscula, número y símbolo.", "error")
            return render_template("provider_register.html")
        try:
            _db_query(
                """INSERT INTO proveedores (razon_social, contacto, correo, telefono, localidad, password_hash, activo)
                   VALUES (%s, %s, %s, %s, %s, %s, FALSE)""",
                (name, contact, email, phone, location, generate_password_hash(password)), commit=True,
            )
            flash("Solicitud recibida. Administración revisará y habilitará tu cuenta.", "success")
            return redirect(url_for("provider_login"))
        except Exception as error:
            if _is_integrity_error(error):
                flash("Ese correo ya está registrado como proveedor.", "error")
            else:
                logging.exception("Could not submit provider registration")
                flash("No se pudo enviar tu solicitud.", "error")
    return render_template("provider_register.html")


@app.route("/logout")
def logout():
    session.clear()
    flash("Sesión cerrada.", "info")
    return redirect(url_for("index"))


@app.route("/search")
def search_products():
    return redirect(url_for("index", q=request.args.get("q", "")))


@app.route("/add_favorite", methods=["POST"])
def add_favorite():
    try:
        product_id = int(request.form.get("id_producto", ""))
        product = _db_query(
            "SELECT id_producto FROM productos WHERE id_producto = %s AND activo = TRUE",
            (product_id,),
            fetch_one=True,
        )
    except (TypeError, ValueError):
        flash("No se pudo identificar este modelo.", "error")
        return redirect(url_for("index"))
    except Exception:
        logging.exception("Could not verify product for favorites")
        flash("No se pudo guardar este modelo en favoritos.", "error")
        return redirect(url_for("index"))
    if not product:
        flash("Este modelo ya no está disponible.", "error")
        return redirect(url_for("index"))

    pending_favorites = session.get("pending_favorites", [])
    if not isinstance(pending_favorites, list):
        pending_favorites = []
    pending_favorites = list(dict.fromkeys(
        str(favorite_id)
        for favorite_id in pending_favorites
        if str(favorite_id).isdigit()
    ))
    favorite_id = str(product_id)
    if favorite_id not in pending_favorites:
        pending_favorites.append(favorite_id)
    session["pending_favorites"] = pending_favorites

    if not session.get("loggedin") or session.get("role") != "customer":
        flash("Inicia sesión para guardar este modelo en favoritos.", "warning")
        return redirect(url_for("login", next=url_for("index")))
    return redirect(url_for("index"))


@app.route("/favoritos")
@customer_required
def favoritos():
    catalog_available = True
    try:
        productos = _db_query(
            "SELECT * FROM productos WHERE activo = TRUE ORDER BY nombre",
            fetch_all=True,
        )
    except Exception:
        logging.exception("Could not load products for favorites")
        productos = []
        catalog_available = False
        flash("No se pudo cargar el catálogo de favoritos.", "warning")
    return render_template("favoritos.html", productos=productos, catalog_available=catalog_available)


_CHATBOT_STOP_WORDS = {
    "a", "al", "algo", "algun", "alguna", "algunas", "algunos", "algun", "ayuda",
    "busca", "busco", "buscar", "buscando", "catalogo", "consulta", "consultar",
    "con", "de", "del", "disponible", "disponibles", "disponibilidad", "donde", "el", "ella", "ellos",
    "en", "es", "ese", "esa", "estos", "estas", "favor", "hay", "hola", "buenas",
    "buenos", "dias", "tardes", "noches", "la", "las", "lo",
    "los", "mas", "me", "mi", "mis", "modelo", "modelos", "mostrar", "muestra",
    "necesito", "para", "por", "precio", "precios", "puedes", "que", "quiero", "recomienda", "recomendar",
    "barato", "baratos", "barata", "baratas", "economico", "economicos", "economica", "economicas",
    "caro", "caros", "cara", "caras", "color", "colores", "talla", "tallas", "cuanto", "cuesta",
    "menos", "menor", "hasta", "maximo",
    "stock", "existencia", "existencias", "cantidad", "cantidades", "inventario",
    "saber", "tenis", "tienen", "tienes", "un", "una", "unas", "unos", "ver", "y",
    "cuestan", "costar", "costaria", "costarian", "serian", "salen", "sale",
    "marca", "marcas", "cual", "cuales", "son", "estan", "están", "tipo", "tipos",
    "estilo", "estilos", "tenis", "calzado", "zapatos", "producto", "productos",
    "existe", "existen", "tendencia", "tendencias", "moda", "casual", "casuales",
    "deportivo", "deportivos", "deportiva", "deportivas", "infantil", "infantiles",
}
_CHATBOT_COLOR_SEARCH_ROOTS = {
    "azul": "azul", "azules": "azul",
    "blanco": "blanc", "blanca": "blanc", "blancos": "blanc", "blancas": "blanc",
    "negro": "negr", "negra": "negr", "negros": "negr", "negras": "negr",
    "rojo": "roj", "roja": "roj", "rojos": "roj", "rojas": "roj",
    "verde": "verd", "verdes": "verd",
    "gris": "gris", "grises": "gris",
    "amarillo": "amarill", "amarilla": "amarill", "amarillos": "amarill", "amarillas": "amarill",
    "naranja": "naranj", "naranjas": "naranj",
    "rosa": "ros", "rosas": "ros",
    "morado": "morad", "morada": "morad", "morados": "morad", "moradas": "morad",
    "cafe": "caf", "cafes": "caf",
    "marron": "marron", "marrones": "marron",
    "beige": "beig", "beiges": "beig",
    "violeta": "violet", "violetas": "violet",
    "lila": "lil", "lilas": "lil",
    "turquesa": "turques", "turquesas": "turques",
    "dorado": "dorad", "dorada": "dorad", "dorados": "dorad", "doradas": "dorad",
    "plateado": "platead", "plateada": "platead", "plateados": "platead", "plateadas": "platead",
}
_CHATBOT_ADULT_SIZE_GUIDE = (
    ("24", "38", "6", "7.5", "23.5–24"),
    ("24.5", "39", "6.5", "8", "24–24.5"),
    ("25", "40", "7", "8.5", "24.5–25"),
    ("25.5", "40.5", "7.5", "9", "25–25.5"),
    ("26", "41", "8", "9.5", "25.5–26"),
    ("26.5", "42", "8.5", "10", "26–26.5"),
    ("27", "42.5", "9", "10.5", "26.5–27"),
    ("27.5", "43", "9.5", "11", "27–27.5"),
    ("28", "44", "10", "11.5", "27.5–28"),
    ("28.5", "44.5", "10.5", "12", "28–28.5"),
    ("29", "45", "11", "12.5", "28.5–29"),
    ("29.5", "45.5", "11.5", "13", "29–29.5"),
    ("30", "46", "12", "13.5", "29.5–30"),
)
_CHATBOT_CHILD_SIZE_GUIDE = tuple(
    (f"{size / 2:g}", f"{size / 2:g}–{(size + 1) / 2:g}")
    for size in range(24, 48)
)
_CHATBOT_FAQ = {
    "hours": (
        "Nuestro horario de atención es de lunes a viernes, de 9:00 a 18:00, y sábados de 10:00 a 14:00 "
        "(hora del centro de México). Los domingos no hay atención. Puedes escribirnos en cualquier "
        "momento a sneakerpoint@gmail.com y te responderemos dentro del horario de atención."
    ),
    "shipping": (
        "¡Sí, hacemos envíos a todo México! El envío estándar cuesta $99 MXN y es gratis en compras "
        "mayores a $1,500 MXN. El tiempo estimado de entrega es de 3 a 7 días hábiles, según tu ubicación. "
        "Te compartiremos los datos de seguimiento cuando tu pedido salga."
    ),
    "returns": (
        "Aceptamos solicitudes de cambios y devoluciones dentro de los 30 días naturales posteriores a la entrega. "
        "El calzado debe estar sin uso y en su caja original. La solicitud requiere revisión; una vez aprobado "
        "el reembolso, puede tardar de 5 a 10 días hábiles en reflejarse, según tu método de pago. "
        "Escríbenos a sneakerpoint@gmail.com o llama al 55 6127 2829 para iniciar la solicitud."
    ),
    "payment": (
        "En el checkout puedes elegir transferencia bancaria, efectivo al recibir o Mercado Pago. "
        "La opción disponible y las instrucciones se muestran al finalizar tu compra."
    ),
    "contact": "Puedes contactarnos por correo en sneakerpoint@gmail.com o llamar al 55 6127 2829.",
    "location": (
        "Nuestra tienda está ubicada en Av. Telecomunicaciones S/N, Col. Chinampac de Juárez, "
        "C.P. 09208, Iztapalapa, CDMX."
    ),
    "social": (
        "Facebook, Instagram y X aparecen como próximamente; no hay enlaces oficiales de redes sociales "
        "publicados todavía. Puedes contactarnos por correo en sneakerpoint@gmail.com."
    ),
    "login": (
        "Para comprar, crea una cuenta desde “Regístrate” o inicia sesión. Después agrega los productos al "
        "carrito, completa tus datos de entrega y elige un método de pago disponible."
    ),
    "technical": (
        "Si una página no carga, prueba actualizarla o volver a iniciar sesión. Si el problema continúa, "
        "escríbenos a sneakerpoint@gmail.com o llama al 55 6127 2829."
    ),
    "promotions": "No hay promociones o descuentos vigentes publicados en la información disponible.",
}


def _chatbot_normalize(value):
    normalized = unicodedata.normalize("NFD", value.lower())
    return "".join(character for character in normalized if unicodedata.category(character) != "Mn")


def _chatbot_tokens(value):
    return [
        _CHATBOT_COLOR_SEARCH_ROOTS.get(token, token)
        for token in re.findall(r"[a-z0-9]+", _chatbot_normalize(value))
        if len(token) > 1 and token not in _CHATBOT_STOP_WORDS
    ]


def _chatbot_classify_intents(message):
    normalized = _chatbot_normalize(message)
    intents = []
    patterns = (
        ("social", r"\b(facebook|face|fb|instagram|insta|redes sociales|redes|seguirlos|pagina oficial|canales oficiales|twitter)\b"),
        ("hours", r"\b(horario|horarios|abren|abierto|atienden|cierran|domingo|domingos)\b"),
        ("shipping", r"\b(envio|envios|entrega|entregas|paquete|paqueteria|rastreo|rastrear|seguimiento|tarda|tardar|tardara|llegar|llegue|yegar)\b"),
        ("returns", r"\b(devolucion|devolver|devoluciones|cambio|cambiar|reembolso|garantia|no me queda|no le queda)\b"),
        ("size", r"\b(guia de tallas?|medir|equivalencia|equivalencias|que talla soy|saber que talla|talla corresponde|medida del pie|largo del pie|pie mide|mido \d|mx\s*\d{2}|\d{1,3}(?:[.,]\d{1,2})?\s*(?:cm|centimetros?)|\d{1,3}(?:[.,]\d{1,2})?\s*pulgadas?|talla\s*\d{1,2}(?:[.,]5)?\s*mx)\b"),
        ("payment", r"\b(pago|pagos|pagar|metodos de pago|transferencia|efectivo|mercado pago|tarjeta|aceptan .{0,25} pagar)\b"),
        ("location", r"\b(ubicacion|direccion|donde se encuentran|donde estan|sucursal|tienda fisica)\b"),
        ("contact", r"\b(contacto|contactar|contactarlos?|telefono|correo|email|escribirles|llamarles)\b"),
        ("account", r"\b(registro|registrarme|registrar|cuenta|iniciar sesion|login|acceso|contrasena)\b"),
        ("technical", r"\b(no carga|no funciona|error|problema tecnico|falla|no puedo entrar|no me deja|no abre)\b"),
        ("promotions", r"\b(promocion|promociones|descuento|descuentos|oferta|ofertas)\b"),
        ("social", r"\b(que redes|cuales redes|red social|pagina de facebook|pagina oficial)\b"),
        ("purchase", r"\b(como (?:puedo )?comprar|como hago una compra)\b"),
        ("purchase", r"\b(como (?:puedo )?)?(?:agregar|agrego|anadir|anado|poner).{0,35}\bcarrito\b"),
        ("favorites_help", r"\b(como (?:puedo )?)?(?:agregar|agrego|anadir|anado|guardar|guardo|poner).{0,40}\bfavoritos?\b"),
        ("favorites", r"\b(favoritos?|guardados?|guardadas?)\b"),
        ("clarification", r"\b(no entendi|no entiendo|respuesta anterior|que quisiste decir|no comprendi)\b"),
    )
    for intent, pattern in patterns:
        if re.search(pattern, normalized) and intent not in intents:
            intents.append(intent)

    if re.search(
        r"\b(?:mi carrito|carrito de compras|que hay en (?:(?:mi|el) )?carrito|"
        r"que (?:tenis|productos?) tengo en (?:(?:mi|el) )?carrito|"
        r"cuantos? (?:tenis|productos?|pares|articulos?) tengo en (?:(?:mi|el) )?carrito|"
        r"ver (?:(?:mi|el) )?carrito|contenido del carrito|mi compra)\b",
        normalized,
    ) and "purchase" not in intents:
        intents.append("cart")
    if (
        re.search(
            r"\b(mis pedidos|mis compras|mi pedido|estado del pedido|seguimiento de mi pedido|"
            r"rastrear mi pedido|cuantas? compras he hecho|cuantos? pedidos he hecho|"
            r"historial de compras|historial de pedidos|cuantas? compras tengo)\b",
            normalized,
        )
        and not re.search(r"\b(cuanto tarda|cuando llega|fecha de entrega)\b", normalized)
    ):
        intents.append("orders")

    has_product_terms = bool(re.search(
        r"\b(tenis|zapatos|calzado|producto|productos|modelo|modelos|catalogo|marca|marcas|"
        r"color|colores|stock|existencia|existencias|disponible|disponibles|disponibilidad|"
        r"nike|adidas|puma|reebok|converse|vans|new balance|jordan|asics|under armour)\b",
        normalized,
    )) or bool(re.search(
        r"\b(?:" + "|".join(_CHATBOT_COLOR_SEARCH_ROOTS) + r")\b", normalized
    ))
    size_is_product_filter = bool(
        re.search(r"\btalla\s*\d", normalized)
        and not re.search(r"\b(guia|equivalencia|medida|pie|pulgadas?)\b", normalized)
    )
    if (has_product_terms or size_is_product_filter) and not any(
        intent in intents for intent in ("cart", "orders", "purchase", "favorites")
    ) and not (
        "size" in intents
        and not re.search(
            r"\b(tenis|zapatos|calzado|producto|productos|modelo|modelos|catalogo|marca|marcas|"
            r"color|nike|adidas|puma|reebok|converse|vans|new balance|jordan|asics|under armour)\b",
            normalized,
        )
    ):
        intents.append("catalog")

    if re.search(r"^\s*(hola|ola|buenas(?:\s+(?:tardes|noches))?|buenos dias)\b", normalized):
        intents.append("greeting")
    if re.search(r"\b(gracias|muchas gracias|te agradezco)\b", normalized):
        intents.append("thanks")
    if re.search(r"\b(adios|hasta luego|nos vemos|bye)\b", normalized):
        intents.append("farewell")
    return intents


def _chatbot_follow_up_faq_intent(message, intents, history):
    faq_intents = {
        "account", "contact", "hours", "location", "payment", "promotions",
        "purchase", "returns", "shipping", "size", "social", "technical",
    }
    if not history or faq_intents.intersection(intents) or "catalog" in intents:
        return None
    normalized = _chatbot_normalize(message)
    if len(normalized.split()) > 8 or not re.search(
        r"\b(y|tambien|eso|ese|esa|entonces|cuanto|cuesta|costo|coste|tarda|"
        r"cuando|como|cual|cuales|si|mas|me puedes|podrias|puedo)\b",
        normalized,
    ):
        return None
    previous_intents = _chatbot_classify_intents(history[-1])
    return next((intent for intent in previous_intents if intent in faq_intents), None)


def _chatbot_previous_catalog_terms(history):
    context_breakers = {
        "account", "cart", "contact", "hours", "location", "orders", "payment",
        "returns", "shipping", "size", "social", "technical",
    }
    for previous_message in reversed(history[-8:]):
        previous_intents = _chatbot_classify_intents(previous_message)
        if context_breakers.intersection(previous_intents):
            return []
        previous_tokens = [token for token in _chatbot_tokens(previous_message) if not token.isdigit()]
        if previous_tokens:
            return previous_tokens
    return []


def _chatbot_has_size_context(history):
    for previous_message in reversed(history[-4:]):
        intents = _chatbot_classify_intents(previous_message)
        if "size" in intents:
            return True
        if any(
            intent in intents
            for intent in ("cart", "catalog", "favorites", "favorites_help", "orders", "purchase",
                           "shipping", "returns", "social", "payment", "hours")
        ):
            return False
    return False


def _chatbot_has_style_column():
    if DB_ENGINE == "sqlserver":
        result = _db_query(
            "SELECT CASE WHEN COL_LENGTH('dbo.productos', 'estilo') IS NULL THEN 0 ELSE 1 END AS available",
            fetch_one=True,
        )
    else:
        result = _db_query(
            """SELECT EXISTS (
                   SELECT 1 FROM information_schema.columns
                   WHERE table_schema = current_schema()
                     AND table_name = 'productos' AND column_name = 'estilo'
               ) AS available""",
            fetch_one=True,
        )
    return bool(result["available"])


def _chatbot_catalog(message, history):
    normalized = _chatbot_normalize(message)
    price_match = re.search(
        r"(?:menos de|menor(?:es)?(?: a| que)?|hasta|maximo(?: de)?)\s*\$?\s*([\d,]+(?:\.\d{1,2})?)",
        normalized,
    )
    max_price = Decimal(price_match.group(1).replace(",", "")) if price_match else None
    size_match = re.search(r"\btalla\s*(?:numero\s*)?(\d{1,2}(?:[.,]\d{1,2})?)\b", normalized)
    requested_size = size_match.group(1).replace(",", ".") if size_match else None
    asking_sizes = bool(re.search(r"\btallas?\b", normalized)) and requested_size is None

    category_patterns = (
        ("Infantil", r"\b(infantil(?:es)?|ninos?|ninas?|kids|junior|juvenil)\b",
         ("infantil", "infantiles", "niño", "niños", "nino", "ninos", "niña", "niñas", "nina", "ninas", "kids", "junior", "juvenil")),
        ("Deportivo", r"\b(deportivo|deportivos|deportiva|deportivas|deporte)\b",
         ("deportivo", "deportiva", "deporte")),
        ("Casual", r"\b(casual|casuales)\b", ("casual", "casuales")),
        ("Moda", r"\b(moda|tendencia|tendencias|de moda)\b", ("moda", "tendencia", "tendencias")),
    )
    matched_category = next(
        ((style, search_terms) for style, pattern, search_terms in category_patterns
         if re.search(pattern, normalized)),
        None,
    )
    category, category_search_terms = matched_category or (None, ())
    style_available = _chatbot_has_style_column() if category else False
    tokens = [
        token for token in _chatbot_tokens(message)
        if not token.isdigit() and token not in {"estilo", "estilos", "categoria", "categorias"}
    ]
    follow_up = bool(re.search(
        r"\b(y|tambien|otra|otro|otras|otros|mas|cuanto|cuesta|precio|disponible|talla|color|"
        r"cuestan|sale|salen|barato|baratos|barata|baratas|economico|economicos|cara|caro|caros|premium|"
        r"menos|menor|hasta|maximo)\b",
        normalized,
    ))
    if follow_up and history and category is None:
        previous_tokens = _chatbot_previous_catalog_terms(history)
        tokens = list(dict.fromkeys(previous_tokens + tokens))
    tokens = tokens[:5]

    clauses = ["activo = TRUE"]
    parameters = []
    if category:
        if style_available:
            clauses.append("estilo ILIKE %s")
            parameters.append(f"%{category}%")
        else:
            category_clauses = []
            for term in category_search_terms:
                category_clauses.append("(nombre ILIKE %s OR descripcion ILIKE %s)")
                parameters.extend([f"%{term}%", f"%{term}%"])
            clauses.append("(" + " OR ".join(category_clauses) + ")")
    for token in tokens:
        clauses.append(
            "(nombre ILIKE %s OR marca ILIKE %s OR color ILIKE %s OR descripcion ILIKE %s)"
        )
        pattern = f"%{token}%"
        parameters.extend([pattern] * 4)
    if requested_size is not None:
        size_value = Decimal(requested_size)
        normalized_size = format(size_value.normalize(), "f")
        size_values = [normalized_size]
        if size_value == size_value.to_integral_value():
            size_values.append(f"{normalized_size}.0")
        clauses.append("LTRIM(RTRIM(talla)) IN (" + ", ".join(["%s"] * len(size_values)) + ")")
        parameters.extend(size_values)
    if max_price is not None:
        clauses.append("precio <= %s")
        parameters.append(max_price)

    if asking_sizes:
        if not tokens:
            return "Dime la marca o el modelo para consultar las tallas y existencias actuales."
        sizes = _db_query(
            """SELECT nombre, marca, talla, stock FROM productos
               WHERE """ + " AND ".join(clauses) + " ORDER BY nombre, talla LIMIT 20",
            tuple(parameters), fetch_all=True,
        )
        if not sizes:
            return "No encontré tallas registradas para ese modelo en el catálogo activo."
        lines = []
        for product in sizes:
            stock = f"{product['stock']} pares" if product["stock"] else "agotada"
            lines.append(
                f"• {product['nombre']} ({product['marca']}) — "
                f"talla {product['talla']}: {stock}."
            )
        return "Tallas y existencias actuales del catálogo:\n" + "\n".join(lines)

    ordering = "precio ASC" if any(word in normalized for word in ("barato", "baratos", "economico", "economicos")) else "precio DESC" if any(
        word in normalized for word in ("caro", "caros", "premium")
    ) else "nombre"

    query = (
        "SELECT id_producto, nombre, marca, precio, stock, color, talla "
        f"FROM productos WHERE {' AND '.join(clauses)} ORDER BY {ordering} LIMIT 5"
    )
    products = _db_query(query, tuple(parameters), fetch_all=True)
    if not products:
        if category == "Moda":
            if not style_available:
                return (
                    "El catálogo no tiene una categoría registrada para validar qué modelos son de moda, "
                    "y no puedo confirmar tendencias sin esa información. Dime una marca, color o talla y "
                    "consultaré los modelos activos disponibles."
                )
            return (
                "No hay productos etiquetados como “Moda” en el catálogo actual, así que no puedo confirmar "
                "qué modelos están en tendencia. Si quieres, dime una marca, color o talla y consultaré los "
                "modelos activos disponibles."
            )
        if tokens or max_price is not None or requested_size is not None:
            return "No encontré modelos activos que coincidan con esa búsqueda. Puedes probar con otra marca, color o modelo."
        if category:
            if not style_available:
                return (
                    f"No encontré productos con la categoría “{category}” indicada en su nombre o descripción. "
                    "Puedo filtrar por una marca, talla o color que aparezca en el catálogo."
                )
            return f"No encontré productos activos etiquetados como “{category}” en el catálogo."
        return "Dime qué marca, modelo o estilo buscas y consultaré el catálogo disponible."

    lines = []
    for product in products:
        stock = f"{product['stock']} pares disponibles" if product["stock"] else "agotado por el momento"
        details = [product["marca"]]
        if product.get("color"):
            details.append(product["color"])
        if product.get("talla"):
            details.append(f"talla {product['talla']}")
        lines.append(
            f"• {product['nombre']} ({' · '.join(details)}) — "
            f"${product['precio']:,.2f} MXN; {stock}."
        )
    answer = "Estos son algunos modelos del catálogo:\n" + "\n".join(lines)
    if len(products) == 5:
        answer += "\nPuedes afinar la búsqueda por marca, modelo o color."
    return answer


def _chatbot_price_recommendation():
    economical = _chatbot_catalog("tenis baratos", [])
    premium = _chatbot_catalog("tenis caros", [])
    return (
        "Con gusto. Para orientarte según tu presupuesto, te comparto algunas opciones "
        "de precio más accesible y otras de precio premium, con su precio y existencias actuales:\n\n"
        f"Opciones de precio más accesible:\n{economical}\n\n"
        f"Opciones de precio premium:\n{premium}"
    )


def _chatbot_size_response(message):
    normalized = _chatbot_normalize(message)
    child_guide = bool(re.search(r"\b(ninos?|ninas?|infantil(?:es)?|kids|junior)\b", normalized))
    inch_match = re.search(r"\b(\d{1,3}(?:[.,]\d{1,2})?)\s*pulgadas?\b", normalized)
    if inch_match:
        inches = Decimal(inch_match.group(1).replace(",", "."))
        centimeters = inches * Decimal("2.54")
        return (
            f"{inches:g} pulgadas equivalen a {centimeters:.2f} cm. Esa conversión por sí sola no determina "
            "una talla de calzado; dime si quieres consultar la guía para adulto o infantil."
        )

    if child_guide:
        child_size_match = re.search(r"\b(?:mx\s*)?(\d{1,2}(?:[.,]5)?)\b", normalized)
        if child_size_match:
            requested_size = child_size_match.group(1).replace(",", ".")
            child_row = next(
                (row for row in _CHATBOT_CHILD_SIZE_GUIDE if row[0] == requested_size),
                None,
            )
            if child_row:
                return (
                    f"En la guía infantil de la tienda, MX {child_row[0]} corresponde aproximadamente "
                    f"a un largo de pie de {child_row[1]} cm. La equivalencia puede variar por marca y modelo."
                )
        rows = "\n".join(
            f"• MX infantil {size}: {length} cm"
            for size, length in _CHATBOT_CHILD_SIZE_GUIDE
        )
        return (
            "La guía infantil publicada incluye estas equivalencias aproximadas (no una conversión US/EU "
            f"específica):\n{rows}\nMide ambos pies de pie y usa el más largo."
        )

    measurement_match = re.search(r"\b(\d{1,2}(?:[.,]\d{1,2})?)\s*(?:cm|centimetros?)\b", normalized)
    if not measurement_match:
        measurement_match = re.search(r"\bmi\s+(?:pie\s+)?mide\s+(\d{1,2}(?:[.,]\d{1,2})?)\b", normalized)
    if not measurement_match:
        measurement_match = re.fullmatch(r"\s*(\d{1,2}(?:[.,]\d{1,2})?)\s*", normalized)
    if measurement_match:
        measurement = float(measurement_match.group(1).replace(",", "."))
        guide_rows = _CHATBOT_ADULT_SIZE_GUIDE
        if measurement < 23.5:
            guide_rows = _CHATBOT_CHILD_SIZE_GUIDE
        matches = []
        for row in guide_rows:
            lower, upper = (float(value.replace(",", ".")) for value in row[-1].split("–"))
            if lower <= measurement <= upper:
                matches.append(row)
        if not matches:
            return "Esa medida está fuera de los rangos de la guía publicada. Consulta con la tienda para confirmar la talla adecuada."
        if guide_rows is _CHATBOT_CHILD_SIZE_GUIDE:
            sizes = ", ".join(f"MX infantil {row[0]}" for row in matches)
        else:
            sizes = "; ".join(
                f"MX {row[0]} (EU {row[1]}, US hombre {row[2]}, US mujer {row[3]})"
                for row in matches
            )
        unit_note = (
            " Interpreto la medida indicada sin unidad como centímetros; confirma si usaste otra unidad."
            if not re.search(r"\b(cm|centimetros?)\b", normalized)
            else ""
        )
        return (
            f"Para un pie de {measurement:g} cm, la guía publicada muestra {sizes}. "
            "Es una equivalencia orientativa; no garantiza el ajuste de cada marca o modelo."
            f"{unit_note}"
        )

    conversion_match = re.search(
        r"\bmx\s*(\d{2}(?:[.,]5)?)\b|\btalla\s*(\d{2}(?:[.,]5)?)\s*mx\b",
        normalized,
    )
    if conversion_match:
        requested_size = next(
            (value for value in conversion_match.groups() if value is not None),
            "",
        ).replace(",", ".")
        row = next((row for row in _CHATBOT_ADULT_SIZE_GUIDE if row[0] == requested_size), None)
        if row:
            return (
                f"En la guía, MX {row[0]} equivale aproximadamente a EU {row[1]}, "
                f"US hombre {row[2]} o US mujer {row[3]}; el largo de pie indicado es {row[4]} cm."
            )

    return (
        "La guía de la tienda recomienda medir ambos pies de pie, del talón a la punta del dedo más largo, "
        "y usar la medida del pie mayor. Las equivalencias son aproximadas y pueden variar por marca y modelo. "
        "Dime la longitud en centímetros o la talla MX que quieres convertir."
    )


def _chatbot_faq_response(intent, message):
    normalized = _chatbot_normalize(message)
    if intent == "hours":
        return _CHATBOT_FAQ["hours"]
    if intent == "shipping":
        if any(word in normalized for word in ("rastrear", "rastreo", "seguimiento")):
            return _CHATBOT_FAQ["shipping"] + " El número de seguimiento se comparte cuando el pedido sale."
        return _CHATBOT_FAQ["shipping"]
    if intent == "returns":
        return _CHATBOT_FAQ["returns"]
    if intent == "payment":
        return _CHATBOT_FAQ["payment"]
    if intent == "social":
        return _CHATBOT_FAQ["social"]
    if intent == "location":
        return _CHATBOT_FAQ["location"]
    if intent == "contact":
        return _CHATBOT_FAQ["contact"]
    if intent == "account":
        return _CHATBOT_FAQ["login"]
    if intent == "technical":
        return _CHATBOT_FAQ["technical"]
    if intent == "size":
        return _chatbot_size_response(message)
    if intent == "promotions":
        return _CHATBOT_FAQ["promotions"]
    if intent == "purchase":
        return (
            "Elige un modelo y su talla y agrégalo al carrito. Si aún no has iniciado sesión, "
            "el carrito temporal se conserva y se te pedirá iniciar sesión para continuar. Después "
            "completa tus datos de entrega y selecciona uno de los métodos de pago disponibles en el checkout."
        )
    if intent == "favorites_help":
        return (
            "Puedes guardar o quitar un modelo con el botón de corazón de su tarjeta. Los favoritos se "
            "guardan en el almacenamiento local de este navegador; la página Mis favoritos requiere iniciar sesión."
        )
    return ""


def _chatbot_provider_response(message, history):
    normalized = _chatbot_normalize(message)
    intents = _chatbot_classify_intents(message)
    follow_up_intent = _chatbot_follow_up_faq_intent(message, intents, history)
    if follow_up_intent:
        intents.append(follow_up_intent)

    if any(intent in intents for intent in ("cart", "orders")) or re.search(
        r"\b(pedido|pedidos|cliente|clientes|carrito|ventas)\b", normalized
    ):
        return "No tengo acceso a pedidos, carritos ni información de clientes. Puedo consultar el catálogo público y el estado de tus propios productos."

    products_intent = bool(re.search(
        r"\b(mis|mi)\b.*\b(productos?|propuestas?|publicaciones?)\b"
        r"|\b(estado|revision|revisar)\b.*\b(productos?|propuestas?|publicaciones?)\b",
        normalized,
    ))
    responses = [
        _chatbot_faq_response(intent, message)
        for intent in intents
        if intent in {"account", "contact", "hours", "location", "payment", "promotions", "purchase", "returns", "shipping", "size", "social", "technical"}
    ]
    if products_intent:
        products = _db_query(
            """SELECT nombre, marca, estado FROM productos_proveedor
               WHERE id_proveedor=%s ORDER BY fecha_creacion DESC LIMIT 8""",
            (session["id_proveedor"],), fetch_all=True,
        )
        if not products:
            responses.append("Aún no has enviado productos. Puedes proponer un modelo desde tu portal de proveedor.")
        else:
            responses.append(
                "Estado de tus productos:\n" + "\n".join(
                    f"• {product['nombre']} ({product['marca']}): {product['estado']}."
                    for product in products
                )
            )
    elif "catalog" in intents:
        responses.append(_chatbot_catalog(message, history))
    elif not responses and intents == ["greeting"]:
        name = session.get("nombre_proveedor")
        greeting = f"¡Hola, {name}! " if name else "¡Hola! "
        responses.append(greeting + "Este asistente consulta el catálogo público y el estado de tus propios productos.")
    elif not responses and intents == ["thanks"]:
        responses.append("¡Con gusto! Si necesitas otra consulta sobre el catálogo o tus productos, aquí estoy.")
    elif not responses and intents == ["farewell"]:
        responses.append("¡Hasta luego! Estoy aquí si necesitas ayuda con tus productos.")
    elif not responses:
        responses.append("Puedo consultar el catálogo público y el estado de tus propios productos. No tengo acceso a pedidos de clientes ni a datos de otros proveedores.")
    return "\n\n".join(responses)


def _chatbot_role_response(message, role, history, favorite_ids=()):
    normalized = _chatbot_normalize(message)
    if role == "provider":
        return _chatbot_provider_response(message, history)

    intents = _chatbot_classify_intents(message)
    if (
        re.fullmatch(r"\s*\d{1,2}(?:[.,]\d{1,2})?\s*", normalized)
        and _chatbot_has_size_context(history)
    ):
        intents.append("size")
    follow_up_intent = _chatbot_follow_up_faq_intent(message, intents, history)
    if follow_up_intent:
        intents.append(follow_up_intent)
    responses = [
        _chatbot_faq_response(intent, message)
        for intent in intents
        if intent in {"account", "contact", "hours", "location", "payment", "promotions", "purchase", "returns", "shipping", "size", "social", "technical"}
    ]

    if "cart" in intents:
        if role == "provider":
            responses.append(
                f"Para consultar tu carrito, inicia sesión como cliente: "
                f"{url_for('login', next=url_for('carrito'))}"
            )
        elif role != "customer":
            responses.append(
                f"Para consultar tu carrito, inicia sesión como cliente: "
                f"{url_for('login', next=url_for('carrito'))}"
            )
        else:
            items, total = _cart_details()
            if not items:
                responses.append("Tu carrito está vacío. Puedes agregar tenis desde el catálogo.")
            else:
                article_count = sum(item["cantidad"] for item in items)
                model_count = len({item["producto"]["id_producto"] for item in items})
                contents = "\n".join(
                    f"• {item['producto']['nombre']} · talla {item['talla_seleccionada']} × "
                    f"{item['cantidad']} — ${item['producto']['precio']:,.2f} MXN por par "
                    f"(subtotal ${item['subtotal']:,.2f} MXN)."
                    for item in items
                )
                responses.append(
                    f"Tu carrito tiene {article_count} par(es) en {model_count} modelo(s) distinto(s):\n"
                    f"{contents}\nTotal: ${total:,.2f} MXN."
                )

    if "favorites_help" in intents:
        if role == "customer":
            responses.append(_chatbot_faq_response("favorites_help", message))
        else:
            responses.append(
                "Pulsa el corazón en la tarjeta de un modelo para guardarlo. Si no has iniciado sesión, "
                "la selección queda temporalmente en esta sesión; inicia sesión para abrir tu lista de favoritos: "
                f"{url_for('login', next=url_for('favoritos'))}"
            )
    elif "favorites" in intents:
        if role != "customer":
            responses.append(
                f"Para consultar tus favoritos, inicia sesión como cliente: "
                f"{url_for('login', next=url_for('favoritos'))}"
            )
        elif not favorite_ids:
            responses.append(
                "No tienes tenis guardados en favoritos en este navegador. "
                "Los favoritos se almacenan localmente y no se sincronizan entre dispositivos o cuentas."
            )
        else:
            placeholders = ", ".join(["%s"] * len(favorite_ids))
            products = _db_query(
                "SELECT id_producto, nombre, marca, color, talla, precio FROM productos "
                f"WHERE activo = TRUE AND id_producto IN ({placeholders})",
                tuple(int(favorite_id) for favorite_id in favorite_ids),
                fetch_all=True,
            )
            products_by_id = {str(product["id_producto"]): product for product in products}
            favorite_products = [
                products_by_id[favorite_id]
                for favorite_id in favorite_ids
                if favorite_id in products_by_id
            ]
            if not favorite_products:
                responses.append(
                    "No hay modelos activos entre los favoritos guardados en este navegador. "
                    "La lista puede incluir productos que ya no están disponibles."
                )
            else:
                details = "\n".join(
                    f"• {product['nombre']} ({product['marca']}) — ${product['precio']:,.2f} MXN."
                    for product in favorite_products
                )
                responses.append(
                    f"Tienes {len(favorite_products)} modelo(s) activo(s) guardado(s) en favoritos "
                    f"en este navegador:\n{details}\nEstos favoritos no se sincronizan entre cuentas o dispositivos."
                )

    if "orders" in intents:
        if role != "customer":
            responses.append(
                f"Para consultar tus compras y pedidos, inicia sesión como cliente: "
                f"{url_for('login', next=url_for('mis_pedidos'))}"
            )
        else:
            order_states = _db_query(
                """SELECT estado, COUNT(*) AS cantidad FROM pedidos
                   WHERE id_clientes=%s GROUP BY estado""",
                (session["id_cliente"],), fetch_all=True,
            )
            if not order_states:
                responses.append("Todavía no tienes pedidos registrados.")
            else:
                completed = sum(
                    order["cantidad"] for order in order_states
                    if str(order["estado"]).lower() == "completado"
                )
                not_cancelled = sum(
                    order["cantidad"] for order in order_states
                    if str(order["estado"]).lower() != "cancelado"
                )
                responses.append(
                    f"Tienes {not_cancelled} pedido(s) no cancelado(s), de los cuales "
                    f"{completed} aparecen como completados. Los pedidos cancelados no se cuentan "
                    "como compras completadas."
                )

    catalog_follow_up = bool(
        _chatbot_previous_catalog_terms(history)
        and re.search(
            r"\b(y|tambien|otra|otro|otras|otros|mas|cuanto|cuesta|cuestan|precio|precios|"
            r"disponible|talla|color|barato|barata|baratos|baratas|economico|economica|"
            r"economicos|economicas|menor|maximo|maxima|menos)\b",
            normalized,
        )
        and not any(intent != "catalog" for intent in intents)
    )
    if "catalog" in intents or catalog_follow_up:
        if not _chatbot_tokens(message) and re.search(r"\b(cuanto cuesta|cuanto cuestan|precio|precios)\b", normalized) and not catalog_follow_up:
            responses.append(_chatbot_price_recommendation())
        else:
            responses.append(_chatbot_catalog(message, history))

    if "greeting" in intents:
        name = session.get("nombre_cliente")
        greeting = f"¡Hola, {name}! " if name else "¡Hola! "
        responses.append(greeting + "Puedo ayudarte con el catálogo, la compra y la información de la tienda.")
    if "clarification" in intents:
        responses.append("Perdón por la confusión. ¿Qué tema querías consultar: un producto, tallas, envíos, devoluciones, pagos u horarios?")
    if "thanks" in intents:
        responses.append("¡Con gusto! Si tienes otra pregunta sobre la tienda, aquí estoy.")
    if "farewell" in intents:
        responses.append("¡Hasta luego! Gracias por visitar Sneaker Point.")

    if not responses:
        if (
            not message.strip()
            or re.fullmatch(r"[\W_]+", message, flags=re.UNICODE)
            or re.fullmatch(r"[a-z]{8,}", normalized)
        ):
            return "No alcancé a entender tu mensaje. ¿Puedes reformularlo?"
        if "clarification" in intents:
            return "Perdón por la confusión. ¿Qué tema querías consultar: un producto, tallas, envíos, devoluciones, pagos u horarios?"
        if re.search(r"\b(cuanto cuesta|cuanto cuestan|precio|precios)\b", normalized):
            return _chatbot_price_recommendation()
        return (
            "Soy el asistente de Sneaker Point y puedo ayudarte con productos, tallas, compras, pagos, "
            "envíos, devoluciones, horarios y contacto. ¿Qué necesitas consultar?"
        )
    return "\n\n".join(dict.fromkeys(response for response in responses if response))


@app.route("/api/chatbot", methods=["POST"])
def chatbot_message():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="Envía un mensaje en formato JSON."), 400

    message = payload.get("message")
    if not isinstance(message, str) or not message.strip():
        return jsonify(error="Escribe una pregunta para continuar."), 400
    message = message.strip()
    if len(message) > 500:
        return jsonify(error="El mensaje debe tener 500 caracteres o menos."), 400

    history = payload.get("history", [])
    if not isinstance(history, list) or any(not isinstance(item, str) for item in history):
        return jsonify(error="El contexto de conversación no es válido."), 400
    history = [item.strip()[:500] for item in history[-8:] if item.strip()]
    raw_favorite_ids = payload.get("favorites", [])
    if (
        not isinstance(raw_favorite_ids, list)
        or len(raw_favorite_ids) > 100
        or any(
            not isinstance(favorite_id, (str, int))
            or not str(favorite_id).isdigit()
            or int(favorite_id) > 2147483647
            for favorite_id in raw_favorite_ids
        )
    ):
        return jsonify(error="La lista de favoritos no es válida."), 400
    favorite_ids = list(dict.fromkeys(str(int(favorite_id)) for favorite_id in raw_favorite_ids))

    role = session.get("role", "guest") if session.get("loggedin") else "guest"
    if role not in {"guest", "customer", "provider"}:
        role = "guest"

    if role == "provider":
        try:
            account = _db_query(
                "SELECT activo FROM proveedores WHERE id_proveedor=%s",
                (session.get("id_proveedor"),), fetch_one=True,
            )
        except Exception:
            logging.exception("Chatbot could not verify provider access")
            return jsonify(error="No puedo verificar el acceso en este momento. Inténtalo de nuevo."), 503
        if not account or not account["activo"]:
            session.clear()
            return jsonify(error="Tu acceso de proveedor está inactivo. Inicia sesión o contacta al equipo de soporte."), 403

    try:
        reply = _chatbot_role_response(message, role, history, favorite_ids)
    except Exception:
        logging.exception("Chatbot request failed")
        return jsonify(error="No pude consultar la información en este momento. Inténtalo de nuevo en unos minutos."), 503
    return jsonify(reply=reply, role=role)


@app.route("/add_cart", methods=["POST"])
def add_cart():
    wants_json = request.accept_mimetypes.best == "application/json"
    try:
        product_id = int(request.form.get("id_producto", ""))
        quantity = int(request.form.get("cantidad", "1"))
        size = request.form.get("talla", "").strip()
        if quantity < 1 or not size:
            raise ValueError
        product = _db_query(
            "SELECT id_producto, nombre, descripcion, estilo, stock FROM productos WHERE id_producto = %s AND activo = TRUE",
            (product_id,), fetch_one=True,
        )
        if not product:
            if wants_json:
                return jsonify({"error": "Este modelo ya no está disponible."}), 404
            flash("Este modelo ya no está disponible.", "error")
            return redirect(url_for("index"))
        if size not in _shoe_size_options(_is_child_shoe(product)):
            raise ValueError
        cart_name = "cart" if session.get("loggedin") and session.get("role") == "customer" else "pending_items"
        cart = session.get(cart_name, {})
        existing_quantity = sum(
            int(cart_quantity)
            for cart_key, cart_quantity in cart.items()
            if cart_key.split("_", 1)[0] == str(product_id)
        )
        if existing_quantity + quantity > product["stock"]:
            if wants_json:
                return jsonify({"error": f"No hay existencias suficientes de {product['nombre']}."}), 409
            flash(f"No hay existencias suficientes de {product['nombre']}.", "error")
            return redirect(url_for("index"))
    except (TypeError, ValueError):
        if wants_json:
            return jsonify({"error": "Selecciona una talla y cantidad válidas."}), 400
        flash("Selecciona una talla y cantidad válidas.", "error")
        return redirect(url_for("index"))
    except Exception:
        if wants_json:
            logging.exception("Could not add product to cart")
            return jsonify({"error": "No pudimos agregar el modelo al carrito."}), 500
        flash("No pudimos agregar el modelo al carrito.", "error")
        return redirect(url_for("index"))
    if not session.get("loggedin") or session.get("role") != "customer":
        if wants_json:
            return jsonify({"error": "Inicia sesión para agregar productos al carrito."}), 401
        pending_items = session.get("pending_items", {})
        key = f"{product_id}_{size}"
        pending_items[key] = int(pending_items.get(key, 0)) + quantity
        session["pending_items"] = pending_items
        return redirect(url_for("login", next=url_for("carrito")))
    cart = session.setdefault("cart", {})
    key = f"{product_id}_{size}"
    cart[key] = int(cart.get(key, 0)) + quantity
    session.modified = True
    if wants_json:
        return jsonify({"message": "Tenis agregado al carrito."}), 200
    flash("Tenis agregado al carrito.", "success")
    return redirect(url_for("index"))


@app.route("/cart/contents")
@customer_required
def cart_contents():
    try:
        items, total = _cart_details()
    except Exception:
        logging.exception("Could not load cart drawer contents")
        return jsonify({"error": "No fue posible cargar el carrito."}), 500
    return jsonify(_cart_api_payload(items, total))


@app.route("/cart/update", methods=["POST"])
@customer_required
def update_cart_quantity():
    data = request.get_json(silent=True) or request.form
    cart_key = str(data.get("cart_key", "")).strip()
    try:
        quantity = int(data.get("quantity", ""))
        product_id_text, _size = cart_key.split("_", 1)
        product_id = int(product_id_text)
        if quantity < 0 or cart_key not in session.get("cart", {}):
            raise ValueError
    except (TypeError, ValueError):
        return jsonify({"error": "El producto o la cantidad no son válidos."}), 400

    cart = session["cart"]
    previous_cart = cart.copy()
    if quantity == 0:
        cart.pop(cart_key)
    else:
        try:
            product = _db_query(
                "SELECT stock FROM productos WHERE id_producto = %s AND activo = TRUE",
                (product_id,), fetch_one=True,
            )
        except Exception:
            logging.exception("Could not verify product stock for cart update")
            return jsonify({"error": "No fue posible actualizar la cantidad."}), 500
        if not product:
            return jsonify({"error": "Este modelo ya no está disponible."}), 409
        other_sizes_quantity = sum(
            int(cart_quantity)
            for other_key, cart_quantity in cart.items()
            if other_key != cart_key and other_key.split("_", 1)[0] == product_id_text
        )
        if other_sizes_quantity + quantity > product["stock"]:
            return jsonify({"error": "La cantidad supera las existencias disponibles."}), 409
        cart[cart_key] = quantity
    session.modified = True
    try:
        items, total = _cart_details()
    except Exception:
        session["cart"] = previous_cart
        session.modified = True
        logging.exception("Could not refresh cart after quantity update")
        return jsonify({"error": "No fue posible actualizar el carrito."}), 500
    return jsonify(_cart_api_payload(items, total))


@app.route("/carrito")
@customer_required
def carrito():
    try:
        items, total = _cart_details()
    except Exception:
        items, total = [], 0
        flash("No fue posible cargar el carrito.", "error")
    return render_template("carrito.html", items=items, total=total)


@app.route("/eliminar/<path:cart_key>", methods=["POST"])
@customer_required
def eliminar(cart_key):
    session.get("cart", {}).pop(cart_key, None)
    session.modified = True
    return redirect(url_for("carrito"))


@app.route("/checkout/totp/activar", methods=["POST"])
@customer_required
def checkout_totp_activar():
    code = request.form.get("codigo_totp") or (request.get_json(silent=True) or {}).get("codigo_totp")
    customer = _db_query(
        "SELECT totp_secret, totp_enabled FROM clientes WHERE id_clientes=%s",
        (session["id_cliente"],),
        fetch_one=True,
    )
    if not customer:
        return jsonify({"error": "No se encontró la cuenta del cliente."}), 404
    if customer["totp_enabled"]:
        return jsonify({"error": "La app autenticadora ya está vinculada."}), 409
    if not customer["totp_secret"]:
        return jsonify({"error": "No hay una configuración TOTP pendiente. Recarga el checkout."}), 400

    secret = _decrypt_totp_secret(customer["totp_secret"])
    if not _verify_totp(secret, code):
        return jsonify({"error": "Código incorrecto o expirado. Revisa tu app e inténtalo de nuevo."}), 400

    _db_query(
        "UPDATE clientes SET totp_enabled=TRUE WHERE id_clientes=%s AND totp_enabled=FALSE",
        (session["id_cliente"],),
        commit=True,
    )
    session.pop("checkout_totp_verified", None)
    session.modified = True
    return jsonify({"enabled": True, "message": "App autenticadora vinculada."}), 200


@app.route("/checkout/confirmar-totp", methods=["POST"])
@customer_required
def checkout_confirmar_totp():
    session.pop("checkout_totp_verified", None)
    code = request.form.get("codigo_totp") or (request.get_json(silent=True) or {}).get("codigo_totp")
    customer = _db_query(
        "SELECT totp_secret, totp_enabled FROM clientes WHERE id_clientes=%s",
        (session["id_cliente"],),
        fetch_one=True,
    )
    if not customer or not customer["totp_enabled"] or not customer["totp_secret"]:
        return jsonify({"error": "Vincula primero tu app autenticadora."}), 403
    secret = _decrypt_totp_secret(customer["totp_secret"])
    if not _verify_totp(secret, code):
        return jsonify({"error": "Código TOTP incorrecto o expirado."}), 400

    session["checkout_totp_verified"] = True
    session.modified = True
    return jsonify({"verified": True, "message": "Código TOTP validado."}), 200


@app.route("/comprar", methods=["GET", "POST"])
@customer_required
def comprar():
    try:
        items, subtotal = _cart_details()
    except Exception:
        items, subtotal = [], 0
    if not items:
        flash("Tu carrito está vacío.", "warning")
        return redirect(url_for("index"))
    if request.method == "GET":
        try:
            customer = _db_query(
                "SELECT nombre, apellido, correo, telefono FROM clientes WHERE id_clientes=%s",
                (session["id_cliente"],), fetch_one=True,
            )
            if customer:
                customer = dict(customer)
                normalized_phone = _save_normalized_customer_phone(
                    session["id_cliente"], customer["telefono"],
                )
                if normalized_phone:
                    customer["telefono"] = normalized_phone
                totp_setup = _totp_setup_for_customer(
                    session["id_cliente"], customer["correo"],
                )
            else:
                totp_setup = None
        except Exception as error:
            logging.exception("Could not load checkout customer or TOTP setup")
            if _is_missing_totp_schema_column(error):
                flash(
                    "Falta aplicar la migración TOTP de la base de datos. Ejecuta schema.sql y reinicia el servidor.",
                    "error",
                )
            else:
                flash("No se pudo cargar la configuración de seguridad del checkout.", "error")
            return redirect(url_for("carrito"))
        if not customer:
            flash("No se encontró la cuenta del cliente.", "error")
            return redirect(url_for("carrito"))
        session.pop("checkout_totp_verified", None)
        return render_template(
            "compra.html",
            items=items,
            customer=customer,
            total=subtotal,
            totp_setup=totp_setup,
            totp_enabled=bool(totp_setup and totp_setup["enabled"]),
        )
    if not session.get("checkout_totp_verified"):
        flash("Confirma tu compra con el código de tu app autenticadora.", "error")
        return redirect(url_for("comprar"))

    fields = {
        "nombre": request.form.get("nombre", "").strip(),
        "apellido": request.form.get("apellido", "").strip(),
        "correo": request.form.get("correo", "").strip(),
        "telefono": _normalize_mx_phone(request.form.get("telefono", "")) or "",
        "calle": request.form.get("calle", "").strip(),
        "numero_exterior": request.form.get("num_ext", "").strip(),
        "numero_interior": request.form.get("num_int", "").strip(),
        "codigo_postal": request.form.get("CP", "").strip(),
        "metodo_pago": request.form.get("metodo_pago", "").strip(),
    }
    if not all([fields["nombre"], fields["apellido"], fields["correo"], fields["telefono"], fields["calle"], fields["numero_exterior"], fields["codigo_postal"]]) or fields["metodo_pago"] not in {"Transferencia", "Efectivo"}:
        flash("Completa los datos de entrega y selecciona un método de pago.", "error")
        return render_template(
            "compra.html",
            items=items,
            customer=fields,
            total=subtotal,
            totp_setup=None,
            totp_enabled=True,
        )

    conn = None
    cur = None
    try:
        conn = get_conn()
        cur = _cursor(conn)
        total = 0
        locked_items = _locked_cart_items(cur)
        for product, quantity, size in locked_items:
            total += product["precio"] * quantity

        _execute(cur,
                """INSERT INTO pedidos
                    (id_clientes, nombre, apellido, correo, telefono, calle, numero_exterior,
                     numero_interior, codigo_postal, metodo_pago, total, estado)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'pendiente')
                    RETURNING id_pedido""",
                (session["id_cliente"], fields["nombre"], fields["apellido"], fields["correo"],
                 fields["telefono"], fields["calle"], fields["numero_exterior"],
                 fields["numero_interior"], fields["codigo_postal"], fields["metodo_pago"], total),
        )
        order_id = _fetchone(cur)["id_pedido"]
        for product, quantity, size in locked_items:
            line_total = product["precio"] * quantity
            _execute(cur,
                """INSERT INTO ventas (id_producto, id_clientes, id_pedido, cantidad, total, talla, metodo_pago)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                (product["id_producto"], session["id_cliente"], order_id, quantity, line_total, size, fields["metodo_pago"]),
            )
            _execute(cur, "UPDATE productos SET stock = stock - %s WHERE id_producto = %s", (quantity, product["id_producto"]))
        conn.commit()
    except (ValueError,) + _database_error_types() as error:
        if conn:
            conn.rollback()
        logging.exception("Order checkout failed")
        flash(str(error) if isinstance(error, ValueError) else "No se pudo completar el pedido. Intenta de nuevo.", "error")
        return redirect(url_for("carrito"))
    except Exception:
        if conn:
            conn.rollback()
        logging.exception("Unexpected checkout error")
        flash("Ocurrió un error al completar el pedido.", "error")
        return redirect(url_for("carrito"))
    finally:
        if cur:
            cur.close()
        if conn:
            conn.close()

    session.pop("cart", None)
    session.pop("checkout_totp_verified", None)
    flash(f"Pedido #{order_id} recibido. Gracias por tu compra.", "success")
    return redirect(url_for("mis_pedidos"))


def _mp_preference_data(items, total, order_id=None):
    preference_items = []
    for item in items:
        preference_items.append({
            "title": item["producto"]["nombre"],
            "quantity": int(item["cantidad"]),
            "unit_price": float(item["producto"]["precio"]),
            "currency_id": "MXN",
        })
    preference_data = {
        "items": preference_items,
        "external_reference": str(order_id) if order_id else None,
    }
    if MP_BASE_URL:
        preference_data["back_urls"] = {
            "success": f"{MP_BASE_URL}{url_for('pago_mp_exito')}",
            "failure": f"{MP_BASE_URL}{url_for('pago_mp_fallo')}",
            "pending": f"{MP_BASE_URL}{url_for('pago_mp_pendiente')}",
        }
        preference_data["auto_return"] = "approved"
    return preference_data


def _mp_checkout_url(preference):
    if not isinstance(preference, dict):
        return None
    if MP_ACCESS_TOKEN.startswith("TEST-"):
        return preference.get("sandbox_init_point")
    return preference.get("init_point")


@app.route("/pago/mercadopago/crear", methods=["POST"])
@customer_required
def pago_mp_crear():
    if not mp_sdk:
        return jsonify({"error": "Mercado Pago no está configurado. Agrega MERCADOPAGO_ACCESS_TOKEN a .env."}), 503
    if not MP_BASE_URL:
        return jsonify({
            "error": "Mercado Pago no puede regresar a la tienda. Configura MERCADOPAGO_BASE_URL con el dominio HTTPS público.",
        }), 503
    if not session.get("checkout_totp_verified"):
        return jsonify({"error": "Confirma tu compra con tu app autenticadora antes de pagar."}), 403

    try:
        items, total = _cart_details()
    except Exception:
        logging.exception("Could not load cart for Mercado Pago checkout")
        return jsonify({"error": "No se pudo cargar tu carrito. Intenta de nuevo."}), 500
    if not items:
        return jsonify({"error": "Tu carrito está vacío. Agrega productos antes de pagar."}), 400

    conn = None
    cur = None
    try:
        conn = get_conn()
        cur = _cursor(conn)
        total = 0
        locked_items = _locked_cart_items(cur)
        for product, quantity, size in locked_items:
            total += product["precio"] * quantity

        fields = {
            "nombre": request.form.get("nombre", "").strip(),
            "apellido": request.form.get("apellido", "").strip(),
            "correo": request.form.get("correo", "").strip(),
            "telefono": request.form.get("telefono", "").strip(),
            "calle": request.form.get("calle", "").strip(),
            "numero_exterior": request.form.get("num_ext", "").strip(),
            "numero_interior": request.form.get("num_int", "").strip(),
            "codigo_postal": request.form.get("CP", "").strip(),
        }
        if not all([fields["nombre"], fields["apellido"], fields["correo"], fields["telefono"], fields["calle"], fields["numero_exterior"], fields["codigo_postal"]]):
            raise ValueError("Completa todos los datos de entrega.")

        _execute(cur,
                """INSERT INTO pedidos
                    (id_clientes, nombre, apellido, correo, telefono, calle, numero_exterior,
                     numero_interior, codigo_postal, metodo_pago, total, estado)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'pendiente')
                    RETURNING id_pedido""",
                (session["id_cliente"], fields["nombre"], fields["apellido"], fields["correo"],
                 fields["telefono"], fields["calle"], fields["numero_exterior"],
                 fields["numero_interior"], fields["codigo_postal"], "Mercado Pago", total),
        )
        order_id = _fetchone(cur)["id_pedido"]
        for product, quantity, size in locked_items:
            line_total = product["precio"] * quantity
            _execute(cur,
                """INSERT INTO ventas (id_producto, id_clientes, id_pedido, cantidad, total, talla, metodo_pago)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                (product["id_producto"], session["id_cliente"], order_id, quantity, line_total, size, "Mercado Pago"),
            )
            _execute(cur, "UPDATE productos SET stock = stock - %s WHERE id_producto = %s", (quantity, product["id_producto"]))
        conn.commit()
    except ValueError as error:
        if conn:
            conn.rollback()
        logging.exception("Order checkout failed")
        return jsonify({"error": str(error)}), 400
    except _database_error_types():
        if conn:
            conn.rollback()
        logging.exception("Order checkout failed")
        return jsonify({"error": "No se pudo completar el pedido. Revisa la conexión con la base de datos y vuelve a intentar."}), 500
    except Exception:
        if conn:
            conn.rollback()
        logging.exception("Unexpected checkout error")
        return jsonify({"error": "Ocurrió un error al preparar el pedido. Intenta de nuevo."}), 500
    finally:
        if cur:
            cur.close()
        if conn:
            conn.close()

    preference_data = _mp_preference_data(items, total, order_id)
    session.pop("checkout_totp_verified", None)
    try:
        preference_response = mp_sdk.preference().create(preference_data)
    except Exception:
        logging.exception("Could not create Mercado Pago preference")
        _update_order_payment_status(order_id, None, "rejected")
        return jsonify({"error": "No se pudo conectar con Mercado Pago. Verifica el token y vuelve a intentarlo."}), 502

    if not isinstance(preference_response, dict):
        logging.error("Mercado Pago returned an invalid preference response")
        _update_order_payment_status(order_id, None, "rejected")
        return jsonify({"error": "Mercado Pago respondió con un formato inesperado. Vuelve a intentarlo."}), 502

    preference = preference_response.get("response")
    checkout_url = _mp_checkout_url(preference)
    preference_id = preference.get("id") if isinstance(preference, dict) else None
    if not checkout_url or not preference_id:
        causes = preference.get("cause", []) if isinstance(preference, dict) else []
        details = "; ".join(
            cause["description"] for cause in causes
            if isinstance(cause, dict) and cause.get("description")
        )
        detail = details or (preference.get("message") if isinstance(preference, dict) else None)
        logging.error(
            "Mercado Pago rejected preference creation with status %s: %s",
            preference_response.get("status"), detail or "sin detalle",
        )
        message = "Mercado Pago rechazó la solicitud."
        if detail:
            message = f"{message} {detail}"
        _update_order_payment_status(order_id, None, "rejected")
        return jsonify({"error": message}), 502

    pending_orders = dict(session.get("mp_pending_order_carts", {}))
    pending_orders[str(order_id)] = {
        str(cart_key): int(quantity)
        for cart_key, quantity in session.get("cart", {}).items()
    }
    session["mp_pending_order_carts"] = pending_orders
    session.modified = True

    return jsonify({
        "init_point": checkout_url,
        "preference_id": preference_id,
        "order_id": order_id,
    })


def _verify_mp_payment(payment_id):
    if not mp_sdk or not payment_id:
        return None
    try:
        payment_response = mp_sdk.payment().get(payment_id)
        return payment_response["response"]
    except Exception:
        logging.exception("Could not verify Mercado Pago payment")
        return None


def _update_order_payment_status(order_id, payment_id, status, customer_id=None, amount=None, currency=None):
    conn = None
    cur = None
    try:
        conn = get_conn()
        cur = _cursor(conn)
        if customer_id is None:
            _execute(cur, "SELECT id_pedido, estado, total FROM pedidos WHERE id_pedido = %s FOR UPDATE", (order_id,))
        else:
            _execute(cur, "SELECT id_pedido, estado, total FROM pedidos WHERE id_pedido = %s AND id_clientes = %s FOR UPDATE", (order_id, customer_id))
        order = _fetchone(cur)
        if not order:
            return False, "Pedido no encontrado"
        if order["estado"] == "pagado":
            conn.commit()
            if customer_id is not None:
                _remove_mp_order_from_cart(order_id)
            return True, "El pedido ya fue pagado"
        if status == "approved":
            try:
                payment_total = Decimal(str(amount))
            except (InvalidOperation, TypeError, ValueError):
                return False, "Importe de pago inválido"
            if currency != "MXN" or payment_total != Decimal(str(order["total"])):
                return False, "El importe o la moneda del pago no coinciden con el pedido"
            if order["estado"] == "cancelado":
                return False, "El pedido está cancelado"
            _execute(cur, "UPDATE pedidos SET estado = 'pagado' WHERE id_pedido = %s", (order_id,))
            _execute(cur, "UPDATE ventas SET referencia_pago = %s WHERE id_pedido = %s", (str(payment_id), order_id))
            conn.commit()
            if customer_id is not None:
                _remove_mp_order_from_cart(order_id)
            return True, "Pago confirmado"
        if status in {"pending", "in_process"} and order["estado"] != "cancelado":
            conn.commit()
            return True, "Pago pendiente"
        if status in {"rejected", "cancelled"} and order["estado"] != "cancelado":
            _restore_order_stock(cur, order_id)
            _execute(cur, "UPDATE pedidos SET estado = 'cancelado' WHERE id_pedido = %s", (order_id,))
        conn.commit()
        return True, "Estado de pago procesado"
    except Exception:
        if conn:
            conn.rollback()
        logging.exception("Could not update payment status")
        return False, "Error al actualizar el pedido"
    finally:
        if cur:
            cur.close()
        if conn:
            conn.close()


@app.route("/pago/mercadopago/exito")
@customer_required
def pago_mp_exito():
    payment_id = request.args.get("payment_id")
    order_id = request.args.get("external_reference")
    payment = _verify_mp_payment(payment_id)
    if payment and payment.get("status") == "approved" and str(payment.get("external_reference")) == str(order_id):
        success, message = _update_order_payment_status(
            order_id,
            payment_id,
            "approved",
            customer_id=session["id_cliente"],
            amount=payment.get("transaction_amount"),
            currency=payment.get("currency_id"),
        )
        if success:
            flash(f"Pago confirmado. Pedido #{order_id} pagado.", "success")
        else:
            flash(f"Pago recibido pero hubo un problema: {message}", "warning")
    else:
        flash("No se pudo verificar el pago. Contacta al soporte de la tienda.", "warning")
    return redirect(url_for("mis_pedidos"))


@app.route("/pago/mercadopago/fallo")
@customer_required
def pago_mp_fallo():
    order_id = request.args.get("external_reference")
    if order_id:
        _update_order_payment_status(order_id, None, "rejected", customer_id=session["id_cliente"])
    flash("El pago fue rechazado. Puedes intentar de nuevo.", "error")
    return redirect(url_for("carrito"))


@app.route("/pago/mercadopago/pendiente")
@customer_required
def pago_mp_pendiente():
    order_id = request.args.get("external_reference")
    if order_id:
        _update_order_payment_status(order_id, None, "pending", customer_id=session["id_cliente"])
    flash("El pago está pendiente. Te notificaremos cuando se confirme.", "info")
    return redirect(url_for("mis_pedidos"))


@app.route("/pago/mercadopago/webhook", methods=["POST"])
def pago_mp_webhook():
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"error": "Invalid JSON"}), 400

    if not MP_WEBHOOK_SECRET:
        logging.error("Mercado Pago webhook secret is not configured")
        return jsonify({"error": "Webhook no configurado"}), 503

    body_data_id = str((data.get("data") or {}).get("id", ""))
    query_data_id = request.args.get("data.id", "")
    if body_data_id and query_data_id and body_data_id.lower() != query_data_id.lower():
        return jsonify({"error": "Payment ID mismatch"}), 400
    payment_id = query_data_id or body_data_id
    if not payment_id or not _valid_mp_webhook_signature(
        request.headers.get("x-signature", ""),
        request.headers.get("x-request-id", ""),
        payment_id,
    ):
        return jsonify({"error": "Unauthorized"}), 401

    action = data.get("action", "")
    if action not in ("payment.created", "payment.updated"):
        return jsonify({"status": "ignored"}), 200

    payment = _verify_mp_payment(payment_id)
    if not payment:
        return jsonify({"error": "Payment not found"}), 404
    if payment.get("id") is not None and str(payment["id"]) != str(payment_id):
        return jsonify({"error": "Payment ID mismatch"}), 400

    external_reference = payment.get("external_reference")
    if not external_reference or not str(external_reference).isdigit():
        return jsonify({"error": "Missing external reference"}), 400

    order_id = int(external_reference)
    status = payment.get("status")
    success, message = _update_order_payment_status(
        order_id,
        payment_id,
        status,
        amount=payment.get("transaction_amount"),
        currency=payment.get("currency_id"),
    )
    if not success:
        return jsonify({"error": message}), 400
    return jsonify({"status": "processed"}), 200


def _valid_mp_webhook_signature(signature, request_id, data_id):
    if not MP_WEBHOOK_SECRET or not signature or not request_id or not data_id:
        return False

    signature_parts = {}
    for part in signature.split(","):
        key, separator, value = part.strip().partition("=")
        if separator:
            signature_parts[key] = value

    timestamp = signature_parts.get("ts")
    provided_hash = signature_parts.get("v1")
    if not timestamp or not provided_hash:
        return False

    manifest = f"id:{str(data_id).lower()};request-id:{request_id};ts:{timestamp};"
    expected_hash = hmac.new(
        MP_WEBHOOK_SECRET.encode("utf-8"), manifest.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected_hash, provided_hash)


@app.route("/mis-pedidos")
@customer_required
def mis_pedidos():
    try:
        pedidos = _db_query(
            """SELECT id_pedido, total, estado, metodo_pago, fecha_creacion FROM pedidos
               WHERE id_clientes = %s ORDER BY fecha_creacion DESC""",
            (session["id_cliente"],), fetch_all=True,
        )
        for pedido in pedidos:
            pedido["productos"] = _db_query(
                """SELECT p.nombre, p.marca, v.cantidad, v.talla, v.total FROM ventas v
                   JOIN productos p ON p.id_producto = v.id_producto WHERE v.id_pedido = %s""",
                (pedido["id_pedido"],), fetch_all=True,
            )
    except Exception:
        pedidos = []
    return render_template("mis_pedidos.html", pedidos=pedidos)


@app.route("/proveedor")
@provider_required
def provider_dashboard():
    try:
        products = _db_query(
            "SELECT * FROM productos_proveedor WHERE id_proveedor=%s ORDER BY fecha_creacion DESC",
            (session["id_proveedor"],), fetch_all=True,
        )
    except Exception:
        products = []
    return render_template("provider_dashboard.html", products=products)


@app.route("/proveedor/productos", methods=["POST"])
@provider_required
def provider_product_create():
    values = _provider_product_values()
    if values:
        try:
            _db_query(
                """INSERT INTO productos_proveedor
                   (id_proveedor, nombre, marca, descripcion, precio, stock, color, talla, imagen_url, estado)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'pendiente')""",
                (session["id_proveedor"],) + values, commit=True,
            )
            flash("Producto enviado a revisión del catálogo.", "success")
        except Exception:
            flash("No se pudo guardar el producto.", "error")
    return redirect(url_for("provider_dashboard"))


def _provider_product_values():
    name = request.form.get("nombre", "").strip()
    brand = request.form.get("marca", "").strip()
    description = request.form.get("descripcion", "").strip()
    color = request.form.get("color", "").strip()
    size = request.form.get("talla", "").strip()
    image = request.form.get("imagen_url", "").strip()
    try:
        price = float(request.form.get("precio", ""))
        stock = int(request.form.get("stock", ""))
        if not name or not brand or not math.isfinite(price) or price < 0 or stock < 0:
            raise ValueError
        return name, brand, description, price, stock, color, size, image
    except (TypeError, ValueError):
        flash("Revisa nombre, marca, precio y stock.", "error")
        return None


@app.route("/proveedor/productos/<int:product_id>/editar", methods=["POST"])
@provider_required
def provider_product_edit(product_id):
    values = _provider_product_values()
    if values:
        try:
            _db_query(
                """UPDATE productos_proveedor SET nombre=%s, marca=%s, descripcion=%s, precio=%s, stock=%s,
                   color=%s, talla=%s, imagen_url=%s,
                   estado='pendiente'
                   WHERE id_producto_proveedor=%s AND id_proveedor=%s""",
                values + (product_id, session["id_proveedor"]), commit=True,
            )
            flash("Cambios guardados y enviados a revisión.", "success")
        except Exception:
            flash("No se pudo actualizar el producto.", "error")
    return redirect(url_for("provider_dashboard"))


@app.route("/proveedor/productos/<int:product_id>/eliminar", methods=["POST"])
@provider_required
def provider_product_delete(product_id):
    try:
        _db_query(
            "DELETE FROM productos_proveedor WHERE id_producto_proveedor=%s AND id_proveedor=%s",
            (product_id, session["id_proveedor"]), commit=True,
        )
        flash("Producto eliminado de tu lista.", "success")
    except Exception:
        flash("No se pudo eliminar el producto.", "error")
    return redirect(url_for("provider_dashboard"))


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5030")), debug=os.getenv("FLASK_DEBUG") == "1")
