"""
Fichas de clientes (mismas reglas que /clientes en la web) para la app.
"""
from utils.datetime_utils import utc_to_local


class ClienteError(Exception):
    def __init__(self, mensaje, status=400):
        super().__init__(mensaje)
        self.mensaje = mensaje
        self.status = status


def _texto(datos, campo, max_len, nombre, requerido=False):
    valor = datos.get(campo)
    valor = (valor if isinstance(valor, str) else ('' if valor is None else str(valor))).strip()
    if requerido and not valor:
        raise ClienteError(f'{nombre} es obligatorio')
    if len(valor) > max_len:
        raise ClienteError(f'{nombre} no puede superar {max_len} caracteres')
    return valor


def _limpiar(datos):
    if not isinstance(datos, dict):
        raise ClienteError('Datos inválidos.')
    nombre = _texto(datos, 'nombre', 120, 'Nombre', True)
    if nombre.lower() == 'cliente general':
        raise ClienteError('"Cliente General" no se guarda como cliente real.')
    return (nombre,
            _texto(datos, 'contacto', 60, 'Contacto'),
            _texto(datos, 'plataforma', 80, 'Origen'),
            _texto(datos, 'notas_cliente', 500, 'Notas'))


def _fecha(valor):
    if not valor:
        return None
    try:
        return utc_to_local(valor).strftime('%Y-%m-%d %H:%M')
    except Exception:
        return str(valor)[:16]


def _ficha(r):
    return {
        'id': r['id'], 'nombre': r['nombre'], 'contacto': r['contacto'] or '',
        'plataforma': r['plataforma'] or '', 'notas_cliente': r['notas_cliente'] or '',
        'fecha_registro': _fecha(r.get('fecha_registro')),
        'ventas_count': int(r.get('ventas_count') or 0),
        'ultima_venta': _fecha(r.get('ultima_venta')),
    }


_SELECT = """
    SELECT c.id, c.nombre, c.contacto, c.plataforma, c.notas_cliente, c.fecha_registro,
           COUNT(v.id) AS ventas_count, MAX(v.fecha) AS ultima_venta
    FROM clientes c
    LEFT JOIN ventas v ON v.cliente_id = c.id AND v.user_id = c.user_id
"""


def _log(cursor, uid, accion):
    cursor.execute("INSERT INTO logs_actividad (user_id, accion, modulo) VALUES (%s, %s, %s)",
                   (uid, accion, 'Clientes'))


def listar(cursor, uid, q=None):
    q = (q or '').strip()[:120]
    params = [uid]
    where = 'WHERE c.user_id = %s'
    if q:
        where += """
            AND (
                TRANSLATE(LOWER(c.nombre), 'áéíóú', 'aeiou') ILIKE TRANSLATE(LOWER(%s), 'áéíóú', 'aeiou')
                OR COALESCE(c.contacto, '') ILIKE %s
                OR TRANSLATE(LOWER(COALESCE(c.plataforma, '')), 'áéíóú', 'aeiou') ILIKE TRANSLATE(LOWER(%s), 'áéíóú', 'aeiou')
            )
        """
        like = f'%{q}%'
        params += [like, like, like]
    cursor.execute(f"{_SELECT} {where} GROUP BY c.id ORDER BY LOWER(c.nombre) ASC", params)
    return {'clientes': [_ficha(r) for r in cursor.fetchall()]}


def detalle(cursor, uid, cliente_id):
    cursor.execute(f"{_SELECT} WHERE c.user_id = %s AND c.id = %s GROUP BY c.id", (uid, cliente_id))
    r = cursor.fetchone()
    if not r:
        raise ClienteError('Cliente no encontrado.', 404)
    ficha = _ficha(r)
    cursor.execute("""
        SELECT id, fecha, total, estado, saldo_pendiente
        FROM ventas
        WHERE user_id = %s AND cliente_id = %s AND estado != 'cancelado'
        ORDER BY fecha DESC, id DESC
        LIMIT 100
    """, (uid, cliente_id))
    ficha['folios'] = [{
        'id': v['id'], 'fecha': _fecha(v['fecha']), 'total': round(float(v['total'] or 0), 2),
        'estado': v['estado'], 'saldo_pendiente': round(float(v['saldo_pendiente'] or 0), 2),
    } for v in cursor.fetchall()]
    ficha['total_comprado'] = round(sum(f['total'] for f in ficha['folios']
                                        if f['estado'] in ('pagado', 'anticipo')), 2)
    return ficha


def crear(cursor, uid, datos):
    nombre, contacto, plataforma, notas = _limpiar(datos)
    cursor.execute("""
        INSERT INTO clientes (user_id, nombre, contacto, plataforma, notas_cliente)
        VALUES (%s, %s, %s, %s, %s) RETURNING id
    """, (uid, nombre, contacto, plataforma, notas))
    nuevo = cursor.fetchone()['id']
    _log(cursor, uid, 'Creó cliente')
    return detalle(cursor, uid, nuevo)


def actualizar(cursor, uid, cliente_id, datos):
    nombre, contacto, plataforma, notas = _limpiar(datos)
    cursor.execute("""
        UPDATE clientes SET nombre = %s, contacto = %s, plataforma = %s, notas_cliente = %s
        WHERE id = %s AND user_id = %s
    """, (nombre, contacto, plataforma, notas, cliente_id, uid))
    if cursor.rowcount == 0:
        raise ClienteError('Cliente no encontrado.', 404)
    # Igual que la web: los folios ligados toman el nombre nuevo
    cursor.execute("UPDATE ventas SET cliente = %s WHERE cliente_id = %s AND user_id = %s",
                   (nombre, cliente_id, uid))
    _log(cursor, uid, 'Actualizó cliente')
    return detalle(cursor, uid, cliente_id)


def eliminar(cursor, uid, cliente_id):
    cursor.execute('SELECT id FROM clientes WHERE id = %s AND user_id = %s', (cliente_id, uid))
    if not cursor.fetchone():
        raise ClienteError('Cliente no encontrado.', 404)
    # Los folios se conservan, solo dejan de estar ligados a la ficha
    cursor.execute('UPDATE ventas SET cliente_id = NULL WHERE cliente_id = %s AND user_id = %s', (cliente_id, uid))
    cursor.execute('DELETE FROM clientes WHERE id = %s AND user_id = %s', (cliente_id, uid))
    _log(cursor, uid, 'Eliminó cliente')
    return {'ok': True}
