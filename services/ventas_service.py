"""
Acciones sobre folios ya guardados (historial), para la API de la app.

Misma lógica que las rutas web de routes/api.py y routes/main.py:
abonos, cancelar, extender vigencia, logística y estado del pedido.
Cada función recibe un cursor (RealDictCursor) y el id del usuario; quien
llama hace commit/rollback. Los errores para el usuario salen como VentaError.
"""
import json
import math
from datetime import datetime

import pytz
from dateutil.relativedelta import relativedelta

from utils.datetime_utils import ahora_sql, now_utc, utc_to_local

TZ_LOCAL = 'America/Mexico_City'
ESTADOS_PEDIDO = {'pendiente', 'en_proceso', 'listo', 'entregado', 'cancelado'}
METODOS_ENTREGA = {'', 'Local', 'Paquetería', 'Repartidor'}
MAX_ABONO = 100_000_000


class VentaError(Exception):
    def __init__(self, mensaje, status=400):
        super().__init__(mensaje)
        self.mensaje = mensaje
        self.status = status


def _log(cursor, uid, accion):
    cursor.execute(
        "INSERT INTO logs_actividad (user_id, accion, modulo) VALUES (%s, %s, %s)",
        (uid, accion, "Ventas"),
    )


def _venta(cursor, uid, venta_id, bloquear=False):
    cursor.execute(
        "SELECT id, estado, total, monto_pagado, cliente_id FROM ventas WHERE id = %s AND user_id = %s"
        + (" FOR UPDATE" if bloquear else ""),
        (venta_id, uid),
    )
    venta = cursor.fetchone()
    if not venta:
        raise VentaError('Folio no encontrado.', 404)
    return venta


def _texto(valor, maximo, campo):
    valor = (valor or '').strip() if isinstance(valor, str) or valor is None else str(valor).strip()
    if len(valor) > maximo:
        raise VentaError(f'{campo} es muy largo (máximo {maximo} letras).')
    return valor


# ---------------------------------------------------------------------------
# Abonos (también convierte una cotización en venta)
# ---------------------------------------------------------------------------

def registrar_abono(cursor, uid, venta_id, datos):
    try:
        abono = float(datos.get('monto', datos.get('abono', 0)))
    except (TypeError, ValueError):
        raise VentaError('El abono debe ser un número válido.')
    if not math.isfinite(abono) or abono <= 0:
        raise VentaError('El abono debe ser mayor a cero.')
    if abono > MAX_ABONO:
        raise VentaError('El monto es demasiado grande.')

    venta = _venta(cursor, uid, venta_id, bloquear=True)
    if venta['estado'] == 'cancelada':
        raise VentaError('No se pueden registrar pagos en un folio anulado.')

    total = float(venta['total'] or 0)
    pagado = float(venta['monto_pagado'] or 0)
    saldo = total - pagado
    if saldo < 0.05:
        raise VentaError('Este folio ya está pagado.')
    era_cotizacion = venta['estado'] == 'cotizacion'

    abono = min(abono, saldo)
    nuevo_pagado = pagado + abono
    nuevo_saldo = total - nuevo_pagado
    if nuevo_saldo < 0.05:
        nuevo_saldo = 0.0
        estado = 'pagado'
    else:
        estado = 'anticipo'

    cursor.execute(
        "UPDATE ventas SET monto_pagado = %s, saldo_pendiente = %s, estado = %s WHERE id = %s AND user_id = %s",
        (nuevo_pagado, nuevo_saldo, estado, venta_id, uid),
    )
    if era_cotizacion:
        _log(cursor, uid, f"Convirtió la Cotización #{venta_id} en venta con ${abono:,.2f}")
    else:
        _log(cursor, uid, f"Registró abono de ${abono:,.2f} a Venta #{venta_id}")
    return {'estado': estado, 'abono': round(abono, 2), 'saldo_pendiente': round(nuevo_saldo, 2)}


# ---------------------------------------------------------------------------
# Cancelar (devuelve stock si el control de inventario está activo)
# ---------------------------------------------------------------------------

def cancelar_venta(cursor, uid, venta_id):
    venta = _venta(cursor, uid, venta_id, bloquear=True)
    if venta['estado'] == 'cancelada':
        raise VentaError('Este folio ya estaba anulado.')

    cursor.execute('SELECT inventario_activo FROM configuracion WHERE user_id = %s', (uid,))
    config = cursor.fetchone()
    devueltos = 0
    if config and config['inventario_activo']:
        cursor.execute('SELECT cantidad, composicion FROM venta_detalles WHERE venta_id = %s', (venta_id,))
        a_devolver = {}
        for detalle in cursor.fetchall():
            try:
                composicion = detalle['composicion']
                if isinstance(composicion, str):
                    composicion = json.loads(composicion or '[]')
                cantidad_producto = float(detalle['cantidad'] or 0)
                for comp in composicion or []:
                    if comp.get('tipo') != 'material':
                        continue
                    mat_id = int(comp.get('id'))
                    requerida = float(comp.get('cantidad') or 0) * cantidad_producto
                    if requerida > 0:
                        a_devolver[mat_id] = a_devolver.get(mat_id, 0) + requerida
            except (TypeError, ValueError, AttributeError):
                continue

        for mat_id, cantidad in a_devolver.items():
            # Solo materiales del mismo usuario
            cursor.execute(
                "UPDATE materiales SET stock_actual = COALESCE(stock_actual, 0) + %s "
                "WHERE id = %s AND user_id = %s RETURNING stock_actual",
                (cantidad, mat_id, uid),
            )
            fila = cursor.fetchone()
            if not fila:
                continue
            cursor.execute(
                "INSERT INTO movimientos_inventario "
                "(user_id, material_id, tipo, cantidad, motivo, stock_resultante, fecha) "
                "VALUES (%s, %s, 'entrada', %s, %s, %s, %s)",
                (uid, mat_id, cantidad, f"Cancelacion Venta #{venta_id} - Devolucion de stock",
                 fila['stock_actual'], ahora_sql()),
            )
            devueltos += 1

    cursor.execute(
        "UPDATE ventas SET estado = 'cancelada', estado_pedido = 'cancelado' WHERE id = %s AND user_id = %s",
        (venta_id, uid),
    )
    _log(cursor, uid, f"Canceló la Venta #{venta_id} y anuló el pedido")
    return {'estado': 'cancelada', 'materiales_devueltos': devueltos}


# ---------------------------------------------------------------------------
# Extender vigencia de una cotización (máximo 1 mes)
# ---------------------------------------------------------------------------

def extender_vencimiento(cursor, uid, venta_id, datos):
    texto = (datos.get('fecha') or datos.get('nueva_fecha') or '').strip()
    try:
        nueva = datetime.strptime(texto, '%Y-%m-%d')
    except ValueError:
        raise VentaError('La fecha no es válida.')

    ahora_local = utc_to_local(now_utc())
    if nueva.date() <= ahora_local.date():
        raise VentaError('La fecha de vencimiento debe ser en el futuro.')
    if nueva.date() > (ahora_local + relativedelta(months=1)).date():
        raise VentaError('No puedes extender la cotización más de 1 mes.')

    venta = _venta(cursor, uid, venta_id, bloquear=True)
    if venta['estado'] != 'cotizacion':
        raise VentaError('Solo las cotizaciones tienen vencimiento.')

    fin_dia = pytz.timezone(TZ_LOCAL).localize(nueva.replace(hour=23, minute=59, second=59))
    cursor.execute(
        "UPDATE ventas SET fecha_vencimiento = %s WHERE id = %s AND user_id = %s",
        (fin_dia.astimezone(pytz.utc), venta_id, uid),
    )
    _log(cursor, uid, f"Extendió vigencia de Cotización #{venta_id} a {texto}")
    return {'vence': texto}


# ---------------------------------------------------------------------------
# Logística y datos del cliente
# ---------------------------------------------------------------------------

def actualizar_logistica(cursor, uid, venta_id, datos):
    nombre = _texto(datos.get('cliente'), 100, 'El nombre del cliente')
    contacto = _texto(datos.get('contacto'), 50, 'El contacto') or None
    plataforma = _texto(datos.get('plataforma'), 50, 'El origen') or None
    notas_cliente = _texto(datos.get('notas_cliente'), 500, 'Las notas del cliente') or None
    metodo = _texto(datos.get('metodo_entrega'), 30, 'El método de entrega')
    if metodo not in METODOS_ENTREGA:
        raise VentaError('Método de entrega no válido.')
    notas_pedido = _texto(datos.get('notas_pedido'), 500, 'Las notas del pedido') or None

    fecha_utc = None
    texto_fecha = (datos.get('fecha_entrega') or '').strip()
    if texto_fecha:
        try:
            local = datetime.strptime(texto_fecha[:16], '%Y-%m-%dT%H:%M')
        except ValueError:
            raise VentaError('La fecha de entrega no es válida.')
        fecha_utc = pytz.timezone(TZ_LOCAL).localize(local).astimezone(pytz.utc)

    _venta(cursor, uid, venta_id, bloquear=True)

    cliente_id = None
    cliente_id_payload = datos.get('cliente_id')
    try:
        cliente_id_payload = int(cliente_id_payload) if cliente_id_payload not in (None, '', 'null') else None
    except (TypeError, ValueError):
        cliente_id_payload = None

    # Igual que la web: el nombre nunca decide identidad, solo el id explícito.
    if cliente_id_payload:
        cursor.execute("SELECT id FROM clientes WHERE id = %s AND user_id = %s", (cliente_id_payload, uid))
        if not cursor.fetchone():
            raise VentaError('Cliente no encontrado.', 404)
        cliente_id = cliente_id_payload
        cursor.execute(
            "UPDATE clientes SET nombre = %s, contacto = %s, plataforma = %s, notas_cliente = %s "
            "WHERE id = %s AND user_id = %s",
            (nombre or 'Cliente General', contacto, plataforma, notas_cliente, cliente_id, uid),
        )
    elif nombre and nombre.lower() != 'cliente general':
        cursor.execute(
            "INSERT INTO clientes (user_id, nombre, contacto, plataforma, notas_cliente) "
            "VALUES (%s, %s, %s, %s, %s) RETURNING id",
            (uid, nombre, contacto, plataforma, notas_cliente),
        )
        cliente_id = cursor.fetchone()['id']

    cursor.execute(
        "UPDATE ventas SET cliente_id = %s, cliente = %s, fecha_entrega = %s, metodo_entrega = %s, "
        "notas_pedido = %s WHERE id = %s AND user_id = %s",
        (cliente_id, nombre or 'Cliente General', fecha_utc, metodo or None, notas_pedido, venta_id, uid),
    )
    _log(cursor, uid, f"Actualizó logística y cliente de Venta #{venta_id}")
    return {'ok': True, 'cliente_id': cliente_id}


# ---------------------------------------------------------------------------
# Estado del pedido (pendiente → en proceso → listo → entregado)
# ---------------------------------------------------------------------------

def cambiar_estado_pedido(cursor, uid, venta_id, datos):
    nuevo = datos.get('estado_pedido')
    if nuevo not in ESTADOS_PEDIDO:
        raise VentaError('Estado de pedido no válido.')
    venta = _venta(cursor, uid, venta_id, bloquear=True)
    if venta['estado'] == 'cancelada':
        raise VentaError('No se puede modificar un pedido anulado.')
    cursor.execute(
        "UPDATE ventas SET estado_pedido = %s WHERE id = %s AND user_id = %s",
        (nuevo, venta_id, uid),
    )
    _log(cursor, uid, f"Cambió el estado del pedido a '{nuevo}' en Venta #{venta_id}")
    return {'estado_pedido': nuevo}


def cambiar_estado_pedido_varios(cursor, uid, datos):
    nuevo = datos.get('estado_pedido')
    if nuevo not in ESTADOS_PEDIDO:
        raise VentaError('Estado de pedido no válido.')
    ids = datos.get('ids')
    if not isinstance(ids, list) or not ids:
        raise VentaError('Elige al menos un folio.')
    if len(ids) > 200:
        raise VentaError('Puedes cambiar hasta 200 folios a la vez.')
    try:
        ids = sorted({int(i) for i in ids})
    except (TypeError, ValueError):
        raise VentaError('Folios no válidos.')

    cursor.execute(
        "UPDATE ventas SET estado_pedido = %s WHERE id = ANY(%s) AND user_id = %s AND estado != 'cancelada'",
        (nuevo, ids, uid),
    )
    actualizadas = cursor.rowcount
    _log(cursor, uid, f"Cambió en masa el estado del pedido a '{nuevo}' para {actualizadas} ventas")
    return {'actualizadas': actualizadas, 'estado_pedido': nuevo}
