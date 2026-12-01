"""
API JSON para la app de iOS (y futuras apps).

Autenticación por token: la app hace POST /api/v1/auth/login con correo y
contraseña, recibe un token y lo manda en cada petición:

    Authorization: Bearer <token>

En la BD solo se guarda el hash SHA-256 del token, nunca el token en claro.
Cerrar sesión borra el token. Eliminar la cuenta borra todos sus tokens
(ON DELETE CASCADE).

Todas las respuestas son JSON. Los errores tienen la forma:
    {"error": "mensaje para mostrar", "code": "CODIGO_OPCIONAL"}
"""

import hashlib
import json
import math
import secrets
from datetime import datetime, timedelta
from functools import wraps

from flask import Blueprint, current_app, g, jsonify, request
from werkzeug.security import check_password_hash

from db import get_db_connection as get_db
from helpers import calcular_acceso_pro
from services.account_service import (
    StripeCancelError, borrar_archivos_r2, borrar_datos_usuario, cancelar_suscripciones_stripe,
)
from services.cotizador_service import CotizacionError, calcular_precio_producto, guardar_venta_core
from services import inventario_service as inv
from services import logistica_service as logistica
from services import ventas_service as ventas
from services import resumen_service as resumen
from services import clientes_service as clientes
from services import perfil_service as perfil
from services import notificaciones_service as notificaciones
from utils.datetime_utils import now_utc, utc_to_local

api_v1_bp = Blueprint('api_v1', __name__)

TOKEN_DIAS_VIGENCIA = 90
MAX_INTENTOS_LOGIN_POR_MINUTO = 5
ESTADOS_VENTA = {'cotizacion', 'anticipo', 'pagado', 'cancelada'}

_tabla_tokens_lista = False


# =============================================================================
# Utilidades
# =============================================================================

def _error(mensaje, status=400, code=None):
    body = {'error': mensaje}
    if code:
        body['code'] = code
    return jsonify(body), status


def _hash_token(token):
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def _asegurar_tabla_tokens(cursor):
    """Crea la tabla la primera vez (no hace falta correr migraciones a mano)."""
    global _tabla_tokens_lista
    if _tabla_tokens_lista:
        return
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS api_tokens (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
            token_hash TEXT NOT NULL UNIQUE,
            dispositivo TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            last_used_at TIMESTAMPTZ,
            expires_at TIMESTAMPTZ NOT NULL
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_api_tokens_user_id ON api_tokens(user_id)")
    _tabla_tokens_lista = True


def _num(value):
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _fecha(value):
    return value.isoformat() if hasattr(value, 'isoformat') else value


def _ip_cliente():
    # El proxy de Railway agrega la IP real AL FINAL de X-Forwarded-For.
    # Se usa la última porque las primeras las puede inventar el cliente.
    reenviada = request.headers.get('X-Forwarded-For', '')
    return reenviada.split(',')[-1].strip() if reenviada else request.remote_addr


def _usuario_json(user):
    es_pro, gracia = calcular_acceso_pro(user)
    return {
        'id': user['id'],
        'username': user['username'],
        'email': user['email'],
        'company_name': user.get('company_name'),
        'plan': {
            'pro_activo': es_pro,
            'dia_de_gracia': gracia,
            'estado': user.get('estado_suscripcion'),
            'vence': _fecha(user.get('subscription_end')),
        },
    }


# =============================================================================
# Decoradores
# =============================================================================

def api_auth_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        encabezado = request.headers.get('Authorization', '')
        if not encabezado.startswith('Bearer '):
            return _error('Inicia sesión para continuar.', 401, 'NO_AUTH')
        token = encabezado[len('Bearer '):].strip()
        if not token:
            return _error('Inicia sesión para continuar.', 401, 'NO_AUTH')

        conn = get_db()
        cursor = conn.cursor()
        try:
            _asegurar_tabla_tokens(cursor)
            cursor.execute("""
                SELECT t.id AS token_id, t.expires_at, u.*
                FROM api_tokens t JOIN usuarios u ON u.id = t.user_id
                WHERE t.token_hash = %s
            """, (_hash_token(token),))
            fila = cursor.fetchone()
            if not fila or fila['expires_at'] <= now_utc():
                conn.commit()
                return _error('Tu sesión expiró. Vuelve a iniciar sesión.', 401, 'TOKEN_INVALIDO')

            cursor.execute("UPDATE api_tokens SET last_used_at = NOW() WHERE id = %s", (fila['token_id'],))
            conn.commit()
        finally:
            cursor.close()
            conn.close()

        g.api_user = dict(fila)
        g.api_token_id = fila['token_id']
        return f(*args, **kwargs)
    return wrapper


def api_pro_required(f):
    """Va DESPUÉS de api_auth_required."""
    @wraps(f)
    def wrapper(*args, **kwargs):
        es_pro, _ = calcular_acceso_pro(g.api_user)
        if not es_pro:
            return _error('Tu plan venció. Renuévalo en la web para seguir cotizando.', 403, 'SUBSCRIPTION_REQUIRED')
        return f(*args, **kwargs)
    return wrapper


# =============================================================================
# Autenticación
# =============================================================================

@api_v1_bp.route('/auth/login', methods=['POST'])
def login():
    data = request.get_json(silent=True) or {}
    email = (data.get('email') or '').strip().lower()
    password = data.get('password') or ''
    dispositivo = (data.get('dispositivo') or 'iPhone')[:100]
    if not email or not password:
        return _error('Escribe tu correo y contraseña.', 400)

    ip = _ip_cliente()
    conn = get_db()
    cursor = conn.cursor()
    try:
        _asegurar_tabla_tokens(cursor)

        # Mismo límite que la web: 5 intentos fallidos por minuto por IP
        cursor.execute("""
            SELECT COUNT(*) AS intentos FROM logs_actividad
            WHERE accion = 'Login fallido' AND modulo = 'Acceso'
              AND detalle = %s AND created_at > %s
        """, (ip, now_utc() - timedelta(minutes=1)))
        if cursor.fetchone()['intentos'] >= MAX_INTENTOS_LOGIN_POR_MINUTO:
            conn.commit()
            return _error('Demasiados intentos. Espera un minuto e intenta de nuevo.', 429, 'RATE_LIMIT')

        cursor.execute('SELECT * FROM usuarios WHERE LOWER(email) = %s', (email,))
        user = cursor.fetchone()

        if not user or not user['password'] or not check_password_hash(user['password'], password):
            cursor.execute("""
                INSERT INTO logs_actividad (user_id, accion, modulo, detalle)
                VALUES (%s, 'Login fallido', 'Acceso', %s)
            """, (user['id'] if user else None, ip))
            conn.commit()
            current_app.logger.warning(f"API_LOGIN_FAIL: '{email}' desde {ip}")
            return _error('Correo o contraseña incorrectos.', 401, 'CREDENCIALES')

        if not user.get('verificado', False):
            conn.commit()
            return _error('Tu cuenta aún no está verificada. Revisa tu correo.', 403, 'EMAIL_NO_VERIFICADO')

        token = secrets.token_urlsafe(32)
        expira = now_utc() + timedelta(days=TOKEN_DIAS_VIGENCIA)
        cursor.execute("""
            INSERT INTO api_tokens (user_id, token_hash, dispositivo, expires_at)
            VALUES (%s, %s, %s, %s)
        """, (user['id'], _hash_token(token), dispositivo, expira))
        cursor.execute("UPDATE usuarios SET last_login = %s WHERE id = %s", (now_utc(), user['id']))
        cursor.execute("""
            INSERT INTO logs_actividad (user_id, accion, modulo, detalle)
            VALUES (%s, 'Inicio de sesión en app', 'Acceso', %s)
        """, (user['id'], dispositivo))
        conn.commit()

        current_app.logger.info(f"API_LOGIN_OK: usuario {user['id']} ({dispositivo})")
        return jsonify({'token': token, 'expira': expira.isoformat(), 'usuario': _usuario_json(user)})
    except Exception as e:
        conn.rollback()
        current_app.logger.error(f"API_LOGIN_ERROR: {e}")
        return _error('No se pudo iniciar sesión. Intenta de nuevo.', 500)
    finally:
        cursor.close()
        conn.close()


# =============================================================================
# Registro desde la app (mismo flujo que /registro de la web: cuenta + código por correo)
# =============================================================================

MAX_REGISTROS_POR_HORA = 5
MAX_INTENTOS_CODIGO = 5


def _contar_logs(cursor, accion, detalle, minutos):
    cursor.execute("""
        SELECT COUNT(*) AS n FROM logs_actividad
        WHERE accion = %s AND modulo = 'Acceso' AND detalle = %s AND created_at > %s
    """, (accion, detalle, now_utc() - timedelta(minutes=minutos)))
    return cursor.fetchone()['n']


def _enviar_codigo(cursor, user_id, email):
    from utils.auth_utils import generate_verification_code
    cursor.execute("UPDATE auth_codes SET used = TRUE WHERE email = %s AND COALESCE(purpose, 'verify_email') = 'verify_email'",
                   (email,))
    codigo = generate_verification_code()
    cursor.execute("""
        INSERT INTO auth_codes (user_id, email, code, expires_at, purpose)
        VALUES (%s, %s, %s, %s, 'verify_email')
    """, (user_id, email, codigo, now_utc() + timedelta(minutes=10)))
    return codigo


def _mandar_correo_codigo(email, codigo, nombre=None, negocio=None):
    from services.mail_service import enviar_correo_sian
    try:
        enviar_correo_sian(subject="Verifica tu cuenta - Sianeffects", recipient=email, template="auth_code",
                           sender_alias="accounts", code=codigo, nombre=nombre, salon=negocio)
    except Exception as e:
        current_app.logger.error(f"API_REGISTRO_MAIL_ERROR: {email} - {e}")


@api_v1_bp.route('/auth/registro', methods=['POST'])
def registro():
    """Body: {"username", "email", "password", "company_name", "telefono"?, "codigo_embajadora"?, "acepta_terminos": true}
    Crea la cuenta con la prueba gratis y manda un código de 6 dígitos al correo."""
    import re
    from werkzeug.security import generate_password_hash
    from utils.email_validators import is_disposable_email
    from utils.module_activation import ensure_user_module

    data = request.get_json(silent=True) or {}
    username = (data.get('username') or '').strip().lower()[:50]
    email = (data.get('email') or '').strip().lower()[:150]
    password = data.get('password') or ''
    negocio = (data.get('company_name') or '').strip()[:100] or 'Mi Negocio'
    telefono = re.sub(r'\D', '', data.get('telefono') or '')[:15]
    codigo_emb = (data.get('codigo_embajadora') or '').strip().upper()[:30]

    if not username or len(username) < 3:
        return _error('Escribe un nombre de usuario (mínimo 3 letras).')
    if not re.match(r"[^@\s]+@[^@\s]+\.[^@\s]+$", email) or is_disposable_email(email):
        return _error('Usa un correo electrónico real y válido.')
    if len(password) < 6:
        return _error('La contraseña debe tener al menos 6 caracteres.')
    if telefono and len(telefono) < 10:
        return _error('El teléfono debe tener al menos 10 dígitos.')
    if not data.get('acepta_terminos'):
        return _error('Debes aceptar los términos y el aviso de privacidad.')

    ip = _ip_cliente()
    conn = get_db()
    cursor = conn.cursor()
    try:
        if _contar_logs(cursor, 'Registro desde app', ip, 60) >= MAX_REGISTROS_POR_HORA:
            return _error('Demasiados registros desde esta red. Intenta más tarde.', 429, 'RATE_LIMIT')

        cursor.execute('SELECT id, verificado FROM usuarios WHERE LOWER(email) = %s', (email,))
        existente = cursor.fetchone()
        if existente:
            if not existente['verificado']:
                return _error('Ese correo ya se registró pero falta verificarlo.', 409, 'EMAIL_NO_VERIFICADO')
            return _error('Ese correo ya tiene una cuenta Sianeffects. Inicia sesión.', 409, 'EMAIL_EXISTE')

        ambassador_id = None
        if codigo_emb:
            cursor.execute("SELECT id FROM ambassadors WHERE UPPER(code) = %s AND status = 'active' LIMIT 1",
                           (codigo_emb,))
            emb = cursor.fetchone()
            if not emb:
                return _error('El código de embajadora no existe o no está activo.')
            ambassador_id = emb['id']

        from routes.auth import _trial_days
        ahora = now_utc()
        cursor.execute("""
            INSERT INTO usuarios (username, email, password, telefono, company_name, role, subscription_end,
                                  created_at, last_login, terms_accepted, origen_registro, verificado,
                                  estado_suscripcion, plan_type)
            VALUES (%s, %s, %s, %s, %s, 0, %s, %s, %s, TRUE, 'app_ios', FALSE, 'Trial', 'Free')
            RETURNING id
        """, (username, email, generate_password_hash(password), telefono, negocio,
              ahora + timedelta(days=_trial_days()), ahora, ahora))
        user_id = cursor.fetchone()['id']
        ensure_user_module(user_id, 'cotizador', status='trial', plan_type='Free', cursor=cursor)
        if ambassador_id:
            cursor.execute("INSERT INTO ambassador_referrals (ambassador_id, referred_user_id) VALUES (%s, %s)",
                           (ambassador_id, user_id))
        cursor.execute("""
            INSERT INTO configuracion (user_id, margen_ganancia, porcentaje_gastos_operativos,
                                       inventario_activo, ticket_bw, nombre_empresa)
            VALUES (%s, 100, 0, FALSE, FALSE, %s)
        """, (user_id, negocio))
        cursor.execute("""
            INSERT INTO shipping_configs (user_id, local_base_rate, local_km_rate, safety_margin_percent)
            VALUES (%s, 35.00, 8.00, 10)
        """, (user_id,))
        cursor.execute("INSERT INTO logs_actividad (user_id, accion, modulo, detalle) VALUES (%s, 'Registro desde app', 'Acceso', %s)",
                       (user_id, ip))
        codigo = _enviar_codigo(cursor, user_id, email)
        conn.commit()
    except Exception as e:
        conn.rollback()
        current_app.logger.error(f"API_REGISTRO_ERROR: {email} - {e}")
        return _error('No se pudo crear la cuenta. Intenta de nuevo.', 500)
    finally:
        cursor.close()
        conn.close()

    _mandar_correo_codigo(email, codigo, username, negocio)
    current_app.logger.info(f"API_REGISTRO_OK: usuario {user_id} desde la app")
    return jsonify({'ok': True, 'email': email}), 201


@api_v1_bp.route('/auth/verificar', methods=['POST'])
def verificar_email():
    """Body: {"email", "codigo", "dispositivo"?}. Si el código es correcto activa la cuenta y regresa un token."""
    data = request.get_json(silent=True) or {}
    email = (data.get('email') or '').strip().lower()
    codigo = (data.get('codigo') or '').strip()
    dispositivo = (data.get('dispositivo') or 'iPhone')[:100]
    if not email or not codigo:
        return _error('Escribe el código que te llegó por correo.')

    conn = get_db()
    cursor = conn.cursor()
    try:
        _asegurar_tabla_tokens(cursor)
        # Un código de 6 dígitos se podría adivinar: máximo 5 intentos fallidos cada 10 minutos
        if _contar_logs(cursor, 'Código de verificación incorrecto', email, 10) >= MAX_INTENTOS_CODIGO:
            return _error('Demasiados intentos. Pide un código nuevo en unos minutos.', 429, 'RATE_LIMIT')

        cursor.execute("""
            SELECT * FROM auth_codes
            WHERE email = %s AND code = %s AND COALESCE(purpose, 'verify_email') = 'verify_email'
              AND used = FALSE AND expires_at > %s
            ORDER BY created_at DESC LIMIT 1
        """, (email, codigo, now_utc()))
        registro_codigo = cursor.fetchone()
        if not registro_codigo:
            cursor.execute("INSERT INTO logs_actividad (user_id, accion, modulo, detalle) VALUES (NULL, 'Código de verificación incorrecto', 'Acceso', %s)",
                           (email,))
            conn.commit()
            return _error('Código incorrecto o vencido. Pide uno nuevo.', 400, 'CODIGO_INVALIDO')

        cursor.execute('UPDATE auth_codes SET used = TRUE WHERE id = %s', (registro_codigo['id'],))
        cursor.execute('UPDATE usuarios SET verificado = TRUE, last_login = %s WHERE id = %s RETURNING *',
                       (now_utc(), registro_codigo['user_id']))
        user = cursor.fetchone()
        cursor.execute("DELETE FROM auth_codes WHERE email = %s AND used = TRUE AND COALESCE(purpose, 'verify_email') = 'verify_email'",
                       (email,))
        token = secrets.token_urlsafe(32)
        expira = now_utc() + timedelta(days=TOKEN_DIAS_VIGENCIA)
        cursor.execute("INSERT INTO api_tokens (user_id, token_hash, dispositivo, expires_at) VALUES (%s, %s, %s, %s)",
                       (user['id'], _hash_token(token), dispositivo, expira))
        cursor.execute("INSERT INTO logs_actividad (user_id, accion, modulo) VALUES (%s, 'Email verificado desde la app', 'Seguridad')",
                       (user['id'],))
        conn.commit()
    except Exception as e:
        conn.rollback()
        current_app.logger.error(f"API_VERIFICAR_ERROR: {email} - {e}")
        return _error('No se pudo verificar. Intenta de nuevo.', 500)
    finally:
        cursor.close()
        conn.close()

    try:
        from services.mail_service import enviar_correo_sian
        enviar_correo_sian(subject="¡Bienvenido/a a Sianeffects!", recipient=email, template="bienvenida",
                           sender_alias="hola", nombre=user['username'], salon=user.get('company_name'))
    except Exception as e:
        current_app.logger.warning(f"API_BIENVENIDA_MAIL_ERROR: {e}")
    return jsonify({'token': token, 'expira': expira.isoformat(), 'usuario': _usuario_json(user)})


@api_v1_bp.route('/auth/reenviar-codigo', methods=['POST'])
def reenviar_codigo():
    """Body: {"email"}. Responde igual exista o no la cuenta (no revela qué correos están registrados)."""
    email = ((request.get_json(silent=True) or {}).get('email') or '').strip().lower()
    if not email:
        return _error('Escribe tu correo.')
    conn = get_db()
    cursor = conn.cursor()
    codigo = user = None
    try:
        cursor.execute("""
            SELECT 1 FROM auth_codes WHERE email = %s AND created_at > %s
              AND COALESCE(purpose, 'verify_email') = 'verify_email'
        """, (email, now_utc() - timedelta(minutes=1)))
        if cursor.fetchone():
            return _error('Espera un minuto antes de pedir otro código.', 429, 'RATE_LIMIT')
        cursor.execute("SELECT id, username, company_name, verificado FROM usuarios WHERE LOWER(email) = %s", (email,))
        user = cursor.fetchone()
        if user and not user['verificado']:
            codigo = _enviar_codigo(cursor, user['id'], email)
        conn.commit()
    except Exception as e:
        conn.rollback()
        current_app.logger.error(f"API_REENVIAR_ERROR: {email} - {e}")
        return _error('No se pudo reenviar el código. Intenta de nuevo.', 500)
    finally:
        cursor.close()
        conn.close()
    if codigo:
        _mandar_correo_codigo(email, codigo, user['username'], user['company_name'])
    return jsonify({'ok': True})


@api_v1_bp.route('/auth/logout', methods=['POST'])
@api_auth_required
def logout():
    conn = get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("DELETE FROM api_tokens WHERE id = %s", (g.api_token_id,))
        conn.commit()
    finally:
        cursor.close()
        conn.close()
    return jsonify({'ok': True})


@api_v1_bp.route('/me', methods=['GET'])
@api_auth_required
def me():
    conn = get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            SELECT nombre_empresa, logo_empresa, icono_empresa, margen_ganancia, porcentaje_gastos_operativos,
                   labor_activa, salario_deseado, horas_semanales
            FROM configuracion WHERE user_id = %s
        """, (g.api_user['id'],))
        config = cursor.fetchone() or {}
    finally:
        cursor.close()
        conn.close()

    body = _usuario_json(g.api_user)
    body['negocio'] = {
        'nombre': config.get('nombre_empresa'),
        'logo_url': config.get('logo_empresa') or None,
        'icono': config.get('icono_empresa') or '🎨',
        'margen_ganancia': _num(config.get('margen_ganancia')),
        'porcentaje_gastos_operativos': _num(config.get('porcentaje_gastos_operativos')),
        # Si es true, la mano de obra se captura en MINUTOS; si no, en dinero
        'mano_obra_en_minutos': bool(config.get('labor_activa')),
    }
    return jsonify(body)


# =============================================================================
# Catálogo: materiales, equipos y recetas
# =============================================================================

@api_v1_bp.route('/catalogo', methods=['GET'])
@api_auth_required
def catalogo():
    uid = g.api_user['id']
    conn = get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            SELECT id, nombre, precio_unitario, unidad_medida FROM materiales
            WHERE user_id = %s ORDER BY LOWER(nombre)
        """, (uid,))
        materiales = [{
            'id': r['id'], 'nombre': r['nombre'],
            'precio_unitario': _num(r['precio_unitario']) or 0,
            'unidad': r['unidad_medida'] or 'pieza',
        } for r in cursor.fetchall()]

        cursor.execute("""
            SELECT id, nombre, costo_desgaste FROM maquinaria
            WHERE user_id = %s ORDER BY LOWER(nombre)
        """, (uid,))
        equipos = [{
            'id': r['id'], 'nombre': r['nombre'], 'costo_por_uso': _num(r['costo_desgaste']) or 0,
        } for r in cursor.fetchall()]

        cursor.execute("SELECT id, nombre FROM productos WHERE user_id = %s ORDER BY LOWER(nombre)", (uid,))
        recetas = [{'id': r['id'], 'nombre': r['nombre']} for r in cursor.fetchall()]
    finally:
        cursor.close()
        conn.close()
    return jsonify({'materiales': materiales, 'equipos': equipos, 'recetas': recetas})


@api_v1_bp.route('/recetas/<int:receta_id>', methods=['GET'])
@api_auth_required
def receta(receta_id):
    uid = g.api_user['id']
    conn = get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT id, nombre FROM productos WHERE id = %s AND user_id = %s", (receta_id, uid))
        prod = cursor.fetchone()
        if not prod:
            return _error('Receta no encontrada.', 404)
        cursor.execute("SELECT material_id, cantidad FROM producto_detalles WHERE producto_id = %s", (receta_id,))
        materiales = [{'id': r['material_id'], 'cantidad': _num(r['cantidad']) or 0} for r in cursor.fetchall()]
        cursor.execute("SELECT maquinaria_id FROM producto_maquinaria WHERE producto_id = %s", (receta_id,))
        equipos = [r['maquinaria_id'] for r in cursor.fetchall()]
    finally:
        cursor.close()
        conn.close()
    return jsonify({'id': prod['id'], 'nombre': prod['nombre'], 'materiales': materiales, 'equipos': equipos})


# =============================================================================
# Cotizaciones
# =============================================================================

@api_v1_bp.route('/cotizaciones/calcular', methods=['POST'])
@api_auth_required
def calcular():
    """
    Calcula costo y precio de UN producto con los precios guardados en la BD.
    Body: {"materiales": [{"id": 1, "cantidad": 2}], "equipos": [3],
           "mano_obra": 30, "precio_manual": null}
    La respuesta trae costo_unitario, precio_unitario y composicion: la app
    los manda tal cual al guardar la cotización.
    """
    data = request.get_json(silent=True) or {}
    conn = get_db()
    cursor = conn.cursor()
    try:
        resultado = calcular_precio_producto(
            cursor, g.api_user['id'],
            data.get('materiales') or [], data.get('equipos') or [],
            data.get('mano_obra') or 0, data.get('precio_manual'),
        )
        return jsonify(resultado)
    except CotizacionError as e:
        return _error(e.mensaje, e.status)
    finally:
        cursor.close()
        conn.close()


@api_v1_bp.route('/cotizaciones', methods=['GET'])
@api_auth_required
def listar_cotizaciones():
    uid = g.api_user['id']
    estado = request.args.get('estado', 'all')
    q = (request.args.get('q') or '').strip()
    page = max(request.args.get('page', 1, type=int) or 1, 1)
    per_page = 20

    where = "WHERE user_id = %s"
    params = [uid]
    if estado in ESTADOS_VENTA:
        where += " AND estado = %s"
        params.append(estado)
    if q:
        where += (" AND (CAST(id AS TEXT) ILIKE %s OR TRANSLATE(LOWER(cliente), 'áéíóú', 'aeiou') "
                  "ILIKE TRANSLATE(LOWER(%s), 'áéíóú', 'aeiou'))")
        params.extend([f'%{q}%', f'%{q}%'])
    entrega = request.args.get('entrega', 'all')
    if entrega != 'all':
        from routes.main import ENTREGA_FILTROS_PERMITIDOS, entrega_filter_sql
        if entrega in ENTREGA_FILTROS_PERMITIDOS:
            sql_entrega, params_entrega = entrega_filter_sql(entrega)
            where += sql_entrega
            params.extend(params_entrega)

    conn = get_db()
    cursor = conn.cursor()
    try:
        cursor.execute(f"SELECT COUNT(*) AS n FROM ventas {where}", params)
        total = cursor.fetchone()['n']
        cursor.execute(f"""
            SELECT id, cliente, fecha, total, estado, estado_pedido, saldo_pendiente, fecha_vencimiento, fecha_entrega
            FROM ventas {where} ORDER BY id DESC LIMIT %s OFFSET %s
        """, params + [per_page, (page - 1) * per_page])
        filas = cursor.fetchall()
    finally:
        cursor.close()
        conn.close()

    return jsonify({
        'pagina': page,
        'total_paginas': math.ceil(total / per_page) if total else 0,
        'total': total,
        'cotizaciones': [{
            'id': r['id'], 'cliente': r['cliente'], 'fecha': _fecha(r['fecha']),
            'total': _num(r['total']), 'estado': r['estado'], 'estado_pedido': r['estado_pedido'],
            'saldo_pendiente': _num(r['saldo_pendiente']),
            'vence': _fecha(r['fecha_vencimiento']), 'fecha_entrega': _fecha(r['fecha_entrega']),
        } for r in filas],
    })


@api_v1_bp.route('/cotizaciones/<int:venta_id>', methods=['GET'])
@api_auth_required
def detalle_cotizacion(venta_id):
    conn = get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            SELECT v.*, c.nombre AS cliente_relacional, c.contacto, c.plataforma, c.notas_cliente
            FROM ventas v LEFT JOIN clientes c ON c.id = v.cliente_id AND c.user_id = v.user_id
            WHERE v.id = %s AND v.user_id = %s
        """, (venta_id, g.api_user['id']))
        v = cursor.fetchone()
        if not v:
            return _error('Cotización no encontrada.', 404)
        cursor.execute("SELECT * FROM venta_detalles WHERE venta_id = %s ORDER BY id", (venta_id,))
        items = cursor.fetchall()
        cursor.execute("""
            SELECT nombre_empresa, slogan, website, notas_ticket, icono_empresa, logo_empresa, ticket_bw
            FROM configuracion WHERE user_id = %s
        """, (g.api_user['id'],))
        conf = cursor.fetchone() or {}
    finally:
        cursor.close()
        conn.close()

    def _composicion(texto):
        try:
            return json.loads(texto) if isinstance(texto, str) else (texto or [])
        except (TypeError, ValueError):
            return []

    tax_engine = v.get('tax_engine') or 'none'
    from routes.main import procesar_fila_fechas
    fechas = procesar_fila_fechas(v) or {}
    return jsonify({
        'id': v['id'], 'cliente': v['cliente'], 'cliente_id': v.get('cliente_id'),
        'fecha': _fecha(v['fecha']), 'vence': _fecha(v.get('fecha_vencimiento')),
        'estado': v['estado'], 'estado_pedido': v.get('estado_pedido'),
        # Logística (fecha_entrega_local es la hora de México en formato YYYY-MM-DDTHH:MM, como la web)
        'fecha_entrega': _fecha(v.get('fecha_entrega')),
        'fecha_entrega_local': utc_to_local(v['fecha_entrega']).strftime('%Y-%m-%dT%H:%M') if v.get('fecha_entrega') else None,
        'metodo_entrega': v.get('metodo_entrega'), 'notas_pedido': v.get('notas_pedido'),
        'contacto': v.get('contacto'), 'plataforma': v.get('plataforma'), 'notas_cliente': v.get('notas_cliente'),
        'subtotal': _num(v['subtotal']), 'envio': _num(v['envio']),
        'descuento_porcentaje': _num(v['descuento_porcentaje']), 'descuento_monto': _num(v['descuento_monto']),
        'impuestos': _num(v['impuestos']),
        'tax_percent': _num(tax_engine.replace('IVA ', '').replace('%', '')) if tax_engine != 'none' else 0,
        'total': _num(v['total']), 'monto_pagado': _num(v['monto_pagado']),
        'saldo_pendiente': _num(v['saldo_pendiente']),
        # Página pública del ticket para compartir por WhatsApp
        'ticket_url': request.host_url.rstrip('/') + f"/ticket/{v['id']}",
        # Lo que pinta /ticket/<id> (templates/ticket.html), para que la app lo dibuje igual
        'ticket': {
            'fecha': fechas.get('fecha') or '',
            'vence': fechas.get('fecha_vencimiento') or '',
            'impuesto_nombre': v.get('tax_engine') if tax_engine != 'none' else 'Impuestos',
            'negocio': conf.get('nombre_empresa') or 'Mi Negocio',
            'slogan': conf.get('slogan') or '',
            'website': conf.get('website') or '',
            'notas': conf.get('notas_ticket') or '',
            'icono': conf.get('icono_empresa') or '',
            'logo_url': conf.get('logo_empresa') or '',
            'blanco_y_negro': bool(conf.get('ticket_bw')),
        },
        'items': [{
            'concepto': it['concepto'], 'cantidad': _num(it['cantidad']),
            'precio_unitario': _num(it['precio_unitario']), 'costo_unitario': _num(it['costo_unitario']),
            'subtotal': _num(it['subtotal']), 'es_cortesia': bool(it.get('es_cortesia')),
            'composicion': _composicion(it.get('composicion')),
        } for it in items],
    })


@api_v1_bp.route('/cotizaciones', methods=['POST'])
@api_auth_required
@api_pro_required
def guardar_cotizacion():
    """
    Crea (o actualiza si viene "id") una cotización. Mismo formato que usa la web:
    {"id": null, "cliente": "Ana", "cliente_id": null, "estado": "cotizacion",
     "pago_inicial": 0, "envio": 0, "descuento_porcentaje": 0, "tax_percent": 0,
     "items": [{"concepto": "Taza", "cantidad": 2, "precio_unitario": 120,
                "costo_unitario": 60, "composicion": [...], "es_cortesia": false}]}
    """
    data = request.get_json(silent=True) or {}
    items = data.get('items') or []
    if not items:
        return _error('Agrega al menos un producto.', 400)
    for it in items:
        if not (it.get('concepto') or '').strip():
            return _error('Cada producto necesita un nombre.', 400)
        # La web manda la composición como texto JSON; la app puede mandar la lista
        if not isinstance(it.get('composicion', '[]'), str):
            it['composicion'] = json.dumps(it['composicion'], ensure_ascii=False)
    data['estado'] = data.get('estado') or 'cotizacion'
    # Fecha de la venta (opcional, "YYYY-MM-DD", solo días pasados). Al editar se conserva la original.
    fecha = data.pop('fecha_venta', None)
    if fecha and not data.get('id'):
        try:
            dia = datetime.strptime(str(fecha)[:10], '%Y-%m-%d').date()
        except ValueError:
            return _error('La fecha de la venta no es válida.', 400)
        hoy = utc_to_local(now_utc()).date()
        if dia > hoy:
            return _error('La fecha de la venta no puede ser futura.', 400)
        if (hoy - dia).days > 366 * 5:
            return _error('La fecha de la venta es demasiado antigua.', 400)
        data['fecha_venta'] = dia.isoformat()

    uid = g.api_user['id']
    conn = get_db()
    cursor = conn.cursor()
    try:
        venta_id = guardar_venta_core(cursor, uid, data)
        conn.commit()
    except CotizacionError as e:
        conn.rollback()
        return _error(e.mensaje, e.status)
    except Exception as e:
        conn.rollback()
        current_app.logger.error(f"API_SALE_ERROR: usuario {uid} - {e}")
        return _error('No se pudo guardar la cotización.', 500)
    finally:
        cursor.close()
        conn.close()
    return jsonify({'id': venta_id}), 201


# =============================================================================
# Materiales, equipos y configuración
# =============================================================================

def _ejecutar(funcion, *args, status_ok=200, escribir=True):
    """Corre una función del servicio en una transacción y traduce sus errores."""
    conn = get_db()
    cursor = conn.cursor()
    try:
        resultado = funcion(cursor, g.api_user['id'], *args)
        if escribir:
            conn.commit()
        return jsonify(resultado if resultado is not None else {'ok': True}), status_ok
    except (ventas.VentaError, resumen.ResumenError, clientes.ClienteError, perfil.PerfilError,
            notificaciones.NotificacionError) as e:
        conn.rollback()
        return _error(e.mensaje, e.status)
    except inv.InventarioError as e:
        conn.rollback()
        body = {'error': e.mensaje}
        if e.recetas:
            body['recetas'] = e.recetas
            body['code'] = 'EN_USO'
        return jsonify(body), e.status
    except Exception as e:
        conn.rollback()
        current_app.logger.error(f"API_INV_ERROR: usuario {g.api_user['id']} - {e}")
        return _error('No se pudo completar la acción. Intenta de nuevo.', 500)
    finally:
        cursor.close()
        conn.close()


# =============================================================================
# Acciones sobre folios del historial
# =============================================================================

@api_v1_bp.route('/cotizaciones/<int:venta_id>/abono', methods=['POST'])
@api_auth_required
@api_pro_required
def cotizacion_abono(venta_id):
    """Registra un pago. En una cotización la convierte en venta (anticipo o pagado)."""
    return _ejecutar(ventas.registrar_abono, venta_id, request.get_json(silent=True) or {})


@api_v1_bp.route('/cotizaciones/<int:venta_id>/cancelar', methods=['POST'])
@api_auth_required
@api_pro_required
def cotizacion_cancelar(venta_id):
    return _ejecutar(ventas.cancelar_venta, venta_id)


@api_v1_bp.route('/cotizaciones/<int:venta_id>/vencimiento', methods=['POST'])
@api_auth_required
@api_pro_required
def cotizacion_vencimiento(venta_id):
    return _ejecutar(ventas.extender_vencimiento, venta_id, request.get_json(silent=True) or {})


@api_v1_bp.route('/cotizaciones/<int:venta_id>/logistica', methods=['PUT'])
@api_auth_required
def cotizacion_logistica(venta_id):
    return _ejecutar(ventas.actualizar_logistica, venta_id, request.get_json(silent=True) or {})


@api_v1_bp.route('/cotizaciones/<int:venta_id>/estado-pedido', methods=['POST'])
@api_auth_required
def cotizacion_estado_pedido(venta_id):
    return _ejecutar(ventas.cambiar_estado_pedido, venta_id, request.get_json(silent=True) or {})


@api_v1_bp.route('/cotizaciones/estado-pedido', methods=['POST'])
@api_auth_required
def cotizaciones_estado_pedido_varios():
    return _ejecutar(ventas.cambiar_estado_pedido_varios, request.get_json(silent=True) or {})


# =============================================================================
# Mi Resumen (panel financiero)
# =============================================================================

@api_v1_bp.route('/resumen', methods=['GET'])
@api_auth_required
def resumen_financiero():
    return _ejecutar(resumen.resumen_mes, request.args.get('anio'), request.args.get('mes'), escribir=False)


@api_v1_bp.route('/resumen/calendario', methods=['GET'])
@api_auth_required
def resumen_calendario():
    return _ejecutar(resumen.calendario_mes, request.args.get('anio'), request.args.get('mes'), escribir=False)


# =============================================================================
# Clientes (fichas, como /clientes en la web)
# =============================================================================

@api_v1_bp.route('/clientes', methods=['GET'])
@api_auth_required
def clientes_listar():
    return _ejecutar(clientes.listar, request.args.get('q'), escribir=False)


@api_v1_bp.route('/clientes/<int:cliente_id>', methods=['GET'])
@api_auth_required
def clientes_detalle(cliente_id):
    return _ejecutar(clientes.detalle, cliente_id, escribir=False)


@api_v1_bp.route('/clientes', methods=['POST'])
@api_auth_required
@api_pro_required
def clientes_crear():
    return _ejecutar(clientes.crear, request.get_json(silent=True) or {}, status_ok=201)


@api_v1_bp.route('/clientes/<int:cliente_id>', methods=['PUT'])
@api_auth_required
@api_pro_required
def clientes_actualizar(cliente_id):
    return _ejecutar(clientes.actualizar, cliente_id, request.get_json(silent=True) or {})


@api_v1_bp.route('/clientes/<int:cliente_id>', methods=['DELETE'])
@api_auth_required
@api_pro_required
def clientes_eliminar(cliente_id):
    return _ejecutar(clientes.eliminar, cliente_id)


@api_v1_bp.route('/materiales', methods=['GET'])
@api_auth_required
def materiales_listar():
    return _ejecutar(lambda c, uid: {'materiales': inv.listar_materiales(c, uid)}, escribir=False)


@api_v1_bp.route('/materiales', methods=['POST'])
@api_auth_required
@api_pro_required
def materiales_crear():
    return _ejecutar(inv.guardar_material, request.get_json(silent=True) or {}, status_ok=201)


@api_v1_bp.route('/materiales/<int:material_id>', methods=['PUT'])
@api_auth_required
@api_pro_required
def materiales_actualizar(material_id):
    return _ejecutar(inv.guardar_material, request.get_json(silent=True) or {}, material_id)


@api_v1_bp.route('/materiales/<int:material_id>', methods=['DELETE'])
@api_auth_required
@api_pro_required
def materiales_eliminar(material_id):
    return _ejecutar(inv.eliminar_material, material_id)



@api_v1_bp.route('/materiales/<int:material_id>/compra', methods=['POST'])
@api_auth_required
@api_pro_required
def materiales_compra(material_id):
    """Body: {"cantidad": 2, "tipo_ingreso": "paquete"|"unidad", "nuevo_precio": 150} (precio opcional)."""
    return _ejecutar(inv.registrar_compra, material_id, request.get_json(silent=True) or {})


@api_v1_bp.route('/materiales/<int:material_id>/merma', methods=['POST'])
@api_auth_required
@api_pro_required
def materiales_merma(material_id):
    """Body: {"cantidad": 1}."""
    return _ejecutar(inv.registrar_merma, material_id, request.get_json(silent=True) or {})


@api_v1_bp.route('/inventario/movimientos', methods=['GET'])
@api_auth_required
def inventario_movimientos():
    """?offset=0&limite=20&material_id=3 (opcional)."""
    offset = request.args.get('offset', 0, type=int)
    limite = request.args.get('limite', 20, type=int)
    material_id = request.args.get('material_id', type=int)
    return _ejecutar(lambda c, uid: inv.historial_movimientos(c, uid, offset, limite, material_id), escribir=False)

@api_v1_bp.route('/equipos', methods=['GET'])
@api_auth_required
def equipos_listar():
    return _ejecutar(lambda c, uid: {'equipos': inv.listar_equipos(c, uid)}, escribir=False)


@api_v1_bp.route('/equipos', methods=['POST'])
@api_auth_required
@api_pro_required
def equipos_crear():
    return _ejecutar(inv.guardar_equipo, request.get_json(silent=True) or {}, status_ok=201)


@api_v1_bp.route('/equipos/<int:equipo_id>', methods=['PUT'])
@api_auth_required
@api_pro_required
def equipos_actualizar(equipo_id):
    return _ejecutar(inv.guardar_equipo, request.get_json(silent=True) or {}, equipo_id)


@api_v1_bp.route('/equipos/<int:equipo_id>', methods=['DELETE'])
@api_auth_required
@api_pro_required
def equipos_eliminar(equipo_id):
    return _ejecutar(inv.eliminar_equipo, equipo_id)


# =============================================================================
# Reporte en Excel (mismo archivo que "Descargar Excel" de la web)
# =============================================================================

@api_v1_bp.route('/reportes/excel', methods=['GET'])
@api_auth_required
@api_pro_required
def reporte_excel():
    from flask import send_file
    from services.reporte_service import generar_excel
    uid = g.api_user['id']
    conn = get_db()
    try:
        archivo = generar_excel(conn, uid)
    except Exception as e:
        try:
            conn.close()
        except Exception:
            pass
        current_app.logger.error(f"API_EXPORT_ERROR: usuario {uid} - {e}")
        return _error('No se pudo generar el Excel. Intenta de nuevo.', 500)
    current_app.logger.info(f"EXPORT_DATA: usuario {uid} descargó el reporte en Excel (app)")
    nombre = f"Reporte_Sianeffects_{utc_to_local(now_utc()).strftime('%Y%m%d')}.xlsx"
    return send_file(archivo, download_name=nombre, as_attachment=True,
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


# =============================================================================
# Notificaciones (la campanita)
# =============================================================================

@api_v1_bp.route('/notificaciones', methods=['GET'])
@api_auth_required
def notificaciones_listar():
    return _ejecutar(notificaciones.listar, escribir=False)


@api_v1_bp.route('/notificaciones/<string:aviso_id>/cerrar', methods=['POST'])
@api_auth_required
def notificaciones_cerrar(aviso_id):
    return _ejecutar(notificaciones.cerrar, aviso_id)


# =============================================================================
# Perfil, contraseña y logo
# =============================================================================

@api_v1_bp.route('/perfil', methods=['GET'])
@api_auth_required
def perfil_leer():
    return _ejecutar(perfil.leer, escribir=False)


@api_v1_bp.route('/perfil', methods=['PUT'])
@api_auth_required
def perfil_actualizar():
    return _ejecutar(perfil.actualizar, request.get_json(silent=True) or {})


@api_v1_bp.route('/perfil/password', methods=['POST'])
@api_auth_required
def perfil_password():
    return _ejecutar(perfil.cambiar_password, request.get_json(silent=True) or {}, g.api_token_id)


@api_v1_bp.route('/configuracion/logo', methods=['POST'])
@api_auth_required
@api_pro_required
def configuracion_logo_subir():
    """multipart/form-data con el archivo en el campo "logo" (PNG, JPG o WEBP, máx. 5 MB)."""
    return _ejecutar(perfil.subir_logo, request.files.get('logo'))


@api_v1_bp.route('/configuracion/logo', methods=['DELETE'])
@api_auth_required
@api_pro_required
def configuracion_logo_quitar():
    datos = request.get_json(silent=True) or {}
    return _ejecutar(perfil.quitar_logo, datos.get('icono_empresa'))


@api_v1_bp.route('/configuracion', methods=['GET'])
@api_auth_required
def configuracion_leer():
    return _ejecutar(inv.leer_configuracion, escribir=False)


@api_v1_bp.route('/configuracion', methods=['PUT'])
@api_auth_required
@api_pro_required
def configuracion_actualizar():
    return _ejecutar(inv.actualizar_configuracion, request.get_json(silent=True) or {})


@api_v1_bp.route('/gastos-fijos', methods=['POST'])
@api_auth_required
@api_pro_required
def gastos_crear():
    datos = request.get_json(silent=True) or {}
    return _ejecutar(lambda c, uid: (inv.agregar_gasto_fijo(c, uid, datos), inv.leer_configuracion(c, uid))[1],
                     status_ok=201)


@api_v1_bp.route('/gastos-fijos/<int:gasto_id>', methods=['DELETE'])
@api_auth_required
@api_pro_required
def gastos_eliminar(gasto_id):
    return _ejecutar(lambda c, uid: (inv.eliminar_gasto_fijo(c, uid, gasto_id), inv.leer_configuracion(c, uid))[1])


# Recetas: GET /recetas/<id> (arriba) la usa el cotizador para cargar una receta.

@api_v1_bp.route('/recetas', methods=['GET'])
@api_auth_required
def recetas_listar():
    return _ejecutar(lambda c, uid: {'recetas': inv.listar_recetas(c, uid)}, escribir=False)


@api_v1_bp.route('/recetas', methods=['POST'])
@api_auth_required
@api_pro_required
def recetas_crear():
    return _ejecutar(inv.guardar_receta, request.get_json(silent=True) or {}, status_ok=201)


@api_v1_bp.route('/recetas/<int:receta_id>', methods=['PUT'])
@api_auth_required
@api_pro_required
def recetas_actualizar(receta_id):
    return _ejecutar(inv.guardar_receta, request.get_json(silent=True) or {}, receta_id)


@api_v1_bp.route('/recetas/<int:receta_id>', methods=['DELETE'])
@api_auth_required
@api_pro_required
def recetas_eliminar(receta_id):
    return _ejecutar(inv.eliminar_receta, receta_id)


# =============================================================================
# Logística y envíos
# =============================================================================

@api_v1_bp.route('/logistica', methods=['GET'])
@api_auth_required
def logistica_leer():
    return _ejecutar(logistica.obtener, escribir=False)


@api_v1_bp.route('/logistica', methods=['PUT'])
@api_auth_required
@api_pro_required
def logistica_guardar():
    return _ejecutar(logistica.guardar_base, request.get_json(silent=True) or {})


@api_v1_bp.route('/logistica/zonas', methods=['POST'])
@api_auth_required
@api_pro_required
def logistica_crear_zona():
    return _ejecutar(logistica.crear_zona, request.get_json(silent=True) or {}, status_ok=201)


@api_v1_bp.route('/logistica/zonas/<int:zona_id>', methods=['DELETE'])
@api_auth_required
@api_pro_required
def logistica_eliminar_zona(zona_id):
    return _ejecutar(logistica.eliminar_zona, zona_id)


@api_v1_bp.route('/logistica/zonas/<int:zona_id>/tarifas', methods=['POST'])
@api_auth_required
@api_pro_required
def logistica_crear_tarifa(zona_id):
    return _ejecutar(logistica.crear_tarifa, zona_id, request.get_json(silent=True) or {}, status_ok=201)


@api_v1_bp.route('/logistica/tarifas/<int:tarifa_id>', methods=['DELETE'])
@api_auth_required
@api_pro_required
def logistica_eliminar_tarifa(tarifa_id):
    return _ejecutar(logistica.eliminar_tarifa, tarifa_id)


@api_v1_bp.route('/envios/cotizar', methods=['POST'])
@api_auth_required
def envios_cotizar():
    """Body local: {"tipo": "local", "lat", "lng"}. Nacional: {"tipo": "nacional", "peso", "largo", "ancho", "alto", "estado"}.
    Misma lógica que /api/cotizar-envio de la web (services/shipping_service.py)."""
    from services.shipping_service import ShippingService
    data = request.get_json(silent=True) or {}
    servicio = ShippingService(g.api_user['id'])
    try:
        if data.get('tipo') == 'local':
            if data.get('lat') is None or data.get('lng') is None:
                return _error('Elige en el mapa a dónde va el envío.')
            resultado = servicio.cotizar_local(data['lat'], data['lng'])
        else:
            faltan = [k for k in ('peso', 'largo', 'ancho', 'alto', 'estado') if data.get(k) in (None, '')]
            if faltan:
                return _error('Escribe el peso, las medidas y el estado destino.')
            resultado = servicio.cotizar_nacional(data['peso'], data['largo'], data['ancho'], data['alto'], data['estado'])
    except Exception as e:
        current_app.logger.error(f"API_ENVIO_ERROR: usuario {g.api_user['id']} - {e}")
        return _error('No se pudo cotizar el envío. Intenta de nuevo.', 500)
    if resultado.get('error'):
        return _error(resultado['error'], 400)
    return jsonify(resultado)


@api_v1_bp.route('/envios/resolver', methods=['POST'])
@api_auth_required
def envios_resolver():
    """Convierte un link de Google Maps que pegaron en coordenadas. Body: {"url"}"""
    from services.shipping_service import resolver_ubicacion
    url = ((request.get_json(silent=True) or {}).get('url') or '').strip()[:1000]
    if not logistica.es_link_de_mapas(url):
        return _error('Pega un link de Google Maps o Apple Maps.')
    try:
        r = resolver_ubicacion(url)
    except Exception as e:
        current_app.logger.warning(f"API_RESOLVER_ERROR: {e}")
        r = {}
    if not r.get('success'):
        return _error('No pudimos leer la ubicación de ese link. Búscala en el mapa.', 400)
    return jsonify({'lat': r['lat'], 'lng': r['lng'], 'direccion': r.get('address') or ''})


# =============================================================================
# Cuenta
# =============================================================================

@api_v1_bp.route('/cuenta', methods=['DELETE'])
@api_auth_required
def eliminar_cuenta():
    """Requisito de Apple: poder eliminar la cuenta desde la app.
    Body: {"password": "...", "confirmacion": "ELIMINAR"}"""
    data = request.get_json(silent=True) or {}
    user = g.api_user
    if (data.get('confirmacion') or '').strip().upper() != 'ELIMINAR':
        return _error('Escribe ELIMINAR para confirmar.', 400)
    if user['role'] >= 1:
        return _error('Las cuentas de administrador no se pueden eliminar desde la app.', 403)
    if not user['password'] or not check_password_hash(user['password'], data.get('password') or ''):
        return _error('La contraseña no es correcta.', 401, 'CREDENCIALES')

    try:
        cancelar_suscripciones_stripe(user.get('stripe_customer_id'), user.get('stripe_subscription_id'))
    except StripeCancelError:
        return _error('No pudimos cancelar tu suscripción. Tu cuenta NO se eliminó; intenta en unos minutos.', 502)

    conn = get_db()
    cursor = conn.cursor()
    try:
        urls_r2 = borrar_datos_usuario(cursor, user['id'])
        conn.commit()
    except Exception as e:
        conn.rollback()
        current_app.logger.error(f"API_ACCOUNT_DELETE_ERROR: ID {user['id']} → {e}")
        return _error('Ocurrió un error al eliminar tu cuenta.', 500)
    finally:
        cursor.close()
        conn.close()
    borrar_archivos_r2(urls_r2)
    current_app.logger.warning(f"ACCOUNT_SELF_DELETED_APP: '{user['username']}' (ID:{user['id']})")
    return jsonify({'ok': True})


@api_v1_bp.errorhandler(404)
def _no_encontrado(_e):
    return _error('Ruta no encontrada.', 404)


@api_v1_bp.errorhandler(405)
def _metodo_no_permitido(_e):
    return _error('Método no permitido.', 405)
