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
from datetime import timedelta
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
from utils.datetime_utils import now_utc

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
            SELECT nombre_empresa, logo_empresa, margen_ganancia, porcentaje_gastos_operativos,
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
        'logo_url': config.get('logo_empresa'),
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
        cursor.execute("SELECT * FROM ventas WHERE id = %s AND user_id = %s", (venta_id, g.api_user['id']))
        v = cursor.fetchone()
        if not v:
            return _error('Cotización no encontrada.', 404)
        cursor.execute("SELECT * FROM venta_detalles WHERE venta_id = %s ORDER BY id", (venta_id,))
        items = cursor.fetchall()
    finally:
        cursor.close()
        conn.close()

    def _composicion(texto):
        try:
            return json.loads(texto) if isinstance(texto, str) else (texto or [])
        except (TypeError, ValueError):
            return []

    tax_engine = v.get('tax_engine') or 'none'
    return jsonify({
        'id': v['id'], 'cliente': v['cliente'], 'cliente_id': v.get('cliente_id'),
        'fecha': _fecha(v['fecha']), 'vence': _fecha(v.get('fecha_vencimiento')),
        'estado': v['estado'], 'estado_pedido': v.get('estado_pedido'),
        'subtotal': _num(v['subtotal']), 'envio': _num(v['envio']),
        'descuento_porcentaje': _num(v['descuento_porcentaje']), 'descuento_monto': _num(v['descuento_monto']),
        'impuestos': _num(v['impuestos']),
        'tax_percent': _num(tax_engine.replace('IVA ', '').replace('%', '')) if tax_engine != 'none' else 0,
        'total': _num(v['total']), 'monto_pagado': _num(v['monto_pagado']),
        'saldo_pendiente': _num(v['saldo_pendiente']),
        # Página pública del ticket para compartir por WhatsApp
        'ticket_url': request.host_url.rstrip('/') + f"/ticket/{v['id']}",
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
    # La app no elige fecha manual: siempre hoy
    data.pop('fecha_venta', None)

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
