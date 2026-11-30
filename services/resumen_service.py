"""
Resumen financiero del mes (mismos cálculos que /mi-panel en la web) para la app.
Solo lectura. Las consultas comparan el mes con to_char(fecha, ...) igual que la web,
para que los números coincidan entre plataformas.
"""
from datetime import datetime

from dateutil.relativedelta import relativedelta

from utils.datetime_utils import hoy_local


class ResumenError(Exception):
    def __init__(self, mensaje, status=400):
        super().__init__(mensaje)
        self.mensaje = mensaje
        self.status = status


# (tope, nivel, título, mensaje): igual que el logro de la web
_LOGROS = [
    (1, 'Primer paso', 'Tu primer documento está esperando',
     'Cuando guardes tu primera cotización o ticket, este contador empezará a celebrar tu avance.'),
    (5, 'Arranque', 'Buen arranque, ya estás cotizando',
     'Cada cotización o ticket guardado te ayuda a responder más rápido y vender con más claridad.'),
    (15, 'Constancia', 'Ya agarraste ritmo',
     'Tu historial empieza a tomar forma. Sigue así: estás construyendo una base real para vender mejor.'),
    (50, 'En crecimiento', 'Cotizas como negocio en movimiento',
     'Ya tienes suficiente recorrido para detectar clientes, productos y oportunidades con más seguridad.'),
    (100, 'Pro', 'Tu historial ya pesa',
     'Este volumen empieza a revelar patrones reales: productos fuertes, clientes frecuentes y oportunidades por cerrar.'),
    (250, 'Operación sólida', 'Cotizas con ritmo de operación',
     'Ya no es solo actividad: tienes una base sólida para medir, dar seguimiento y decidir con más confianza.'),
    (500, 'Negocio activo', 'Tu cotizador ya es parte del negocio',
     'Con este historial puedes leer tendencias, afinar precios y convertir más oportunidades sin empezar de cero.'),
    (1000, 'Alto volumen', 'Máquina de cotizaciones encendida',
     'Tu operación ya tiene mucho aprendizaje acumulado. Este historial es una ventaja para vender mejor.'),
]


def _logro(total):
    for tope, nivel, titulo, mensaje in _LOGROS:
        if total < tope:
            return {'nivel': nivel, 'titulo': titulo, 'mensaje': mensaje, 'siguiente_meta': tope, 'total': total}
    return {'nivel': 'Leyenda', 'titulo': 'Nivel leyenda: operación imparable',
            'mensaje': 'Más de mil documentos creados. Tu historial ya es un mapa completo de clientes, ventas y decisiones.',
            'siguiente_meta': None, 'total': total}


def _f(v):
    return round(float(v or 0), 2)


def _periodo(anio, mes):
    hoy = hoy_local()
    try:
        anio = int(anio) if anio not in (None, '') else int(hoy[:4])
        mes = int(mes) if mes not in (None, '') else int(hoy[5:7])
    except (TypeError, ValueError):
        raise ResumenError('Periodo inválido.')
    if not (2000 <= anio <= 2100 and 1 <= mes <= 12):
        raise ResumenError('Periodo inválido.')
    return anio, mes, f"{anio}-{mes:02d}"


def resumen_mes(cursor, uid, anio=None, mes=None):
    anio, mes, periodo = _periodo(anio, mes)

    cursor.execute("""
        SELECT
            COALESCE(SUM(CASE WHEN estado IN ('pagado','anticipo') THEN total ELSE 0 END), 0) AS total_facturado,
            COALESCE(SUM(CASE WHEN estado IN ('pagado','anticipo') THEN COALESCE(subtotal,0) - COALESCE(descuento_monto,0) ELSE 0 END), 0) AS venta_neta,
            COALESCE(SUM(CASE WHEN estado IN ('pagado','anticipo') THEN COALESCE(monto_pagado,0) ELSE 0 END), 0) AS cobrado,
            COALESCE(SUM(CASE WHEN estado IN ('pagado','anticipo') THEN COALESCE(subtotal,0) - COALESCE(descuento_monto,0) - COALESCE(costo_total,0) ELSE 0 END), 0) AS utilidad,
            COALESCE(SUM(CASE WHEN estado IN ('pagado','anticipo') THEN COALESCE(costo_total,0) ELSE 0 END), 0) AS costos,
            COALESCE(SUM(CASE WHEN estado IN ('pendiente','anticipo') THEN COALESCE(saldo_pendiente,0) ELSE 0 END), 0) AS por_cobrar,
            COUNT(CASE WHEN estado IN ('pagado','anticipo') THEN 1 END) AS ventas,
            COUNT(CASE WHEN estado = 'cotizacion' THEN 1 END) AS cotizaciones,
            COUNT(CASE WHEN estado = 'cancelada' THEN 1 END) AS anuladas
        FROM ventas
        WHERE user_id = %s AND to_char(fecha, 'YYYY-MM') = %s AND estado != 'cancelado'
    """, (uid, periodo))
    k = cursor.fetchone() or {}
    kpis = {
        'cobrado': _f(k.get('cobrado')), 'utilidad': _f(k.get('utilidad')),
        'por_cobrar': _f(k.get('por_cobrar')), 'total_facturado': _f(k.get('total_facturado')),
        'venta_neta': _f(k.get('venta_neta')), 'costos': _f(k.get('costos')),
        'ventas': int(k.get('ventas') or 0), 'cotizaciones': int(k.get('cotizaciones') or 0),
        'anuladas': int(k.get('anuladas') or 0),
    }

    cursor.execute("""
        SELECT COUNT(*) AS n FROM ventas
        WHERE user_id = %s AND estado NOT IN ('cancelada','cancelado')
    """, (uid,))
    logro = _logro(int((cursor.fetchone() or {}).get('n') or 0))

    cursor.execute("""
        SELECT to_char(fecha, 'YYYY-MM-DD') AS dia,
               SUM(COALESCE(monto_pagado,0)) AS cobrado,
               SUM(COALESCE(subtotal,0) - COALESCE(descuento_monto,0) - COALESCE(costo_total,0)) AS utilidad
        FROM ventas
        WHERE user_id = %s AND to_char(fecha, 'YYYY-MM') = %s AND estado IN ('pagado','anticipo')
        GROUP BY dia ORDER BY dia
    """, (uid, periodo))
    diario = [{'dia': r['dia'], 'cobrado': _f(r['cobrado']), 'utilidad': _f(r['utilidad'])} for r in cursor.fetchall()]

    desde = (datetime(anio, mes, 1) - relativedelta(months=5)).strftime('%Y-%m')
    cursor.execute("""
        SELECT to_char(fecha, 'YYYY-MM') AS mes,
               SUM(COALESCE(monto_pagado,0)) AS cobrado,
               SUM(COALESCE(subtotal,0) - COALESCE(descuento_monto,0) - COALESCE(costo_total,0)) AS utilidad
        FROM ventas
        WHERE user_id = %s AND to_char(fecha, 'YYYY-MM') BETWEEN %s AND %s AND estado IN ('pagado','anticipo')
        GROUP BY mes ORDER BY mes
    """, (uid, desde, periodo))
    por_mes = {r['mes']: r for r in cursor.fetchall()}
    # Los 6 meses siempre, aunque alguno no tenga ventas, para que la gráfica no salte meses
    historico = []
    for i in range(5, -1, -1):
        m = (datetime(anio, mes, 1) - relativedelta(months=i)).strftime('%Y-%m')
        r = por_mes.get(m) or {}
        historico.append({'mes': m, 'cobrado': _f(r.get('cobrado')), 'utilidad': _f(r.get('utilidad'))})

    cursor.execute("""
        SELECT vd.concepto,
               SUM(vd.cantidad) AS cantidad,
               SUM(vd.subtotal) AS total,
               SUM(vd.subtotal - vd.cantidad * COALESCE(vd.costo_unitario,0)) AS utilidad,
               COUNT(DISTINCT v.id) AS tickets
        FROM venta_detalles vd JOIN ventas v ON vd.venta_id = v.id
        WHERE v.user_id = %s AND to_char(v.fecha, 'YYYY-MM') = %s AND v.estado IN ('pagado','anticipo')
        GROUP BY vd.concepto
        ORDER BY cantidad DESC, total DESC
        LIMIT 5
    """, (uid, periodo))
    top_productos = [{'concepto': r['concepto'], 'cantidad': _f(r['cantidad']), 'total': _f(r['total']),
                      'utilidad': _f(r['utilidad']), 'tickets': int(r['tickets'] or 0)} for r in cursor.fetchall()]

    cursor.execute("""
        SELECT cliente AS nombre, COUNT(id) AS tickets, SUM(total) AS total
        FROM ventas
        WHERE user_id = %s AND to_char(fecha, 'YYYY-MM') = %s AND estado IN ('pagado','anticipo')
        GROUP BY cliente
        ORDER BY total DESC
        LIMIT 5
    """, (uid, periodo))
    top_clientes = [{'nombre': r['nombre'] or 'Cliente General', 'tickets': int(r['tickets'] or 0),
                     'total': _f(r['total'])} for r in cursor.fetchall()]

    cursor.execute('SELECT inventario_activo FROM configuracion WHERE user_id = %s', (uid,))
    cfg = cursor.fetchone()
    inventario_activo = bool(cfg and cfg['inventario_activo'])
    stock_bajo = []
    if inventario_activo:
        cursor.execute("""
            SELECT id, nombre, stock_actual, COALESCE(stock_minimo, 5) AS stock_minimo,
                   COALESCE(unidad_medida, 'pza') AS unidad_medida
            FROM materiales
            WHERE user_id = %s AND stock_actual <= COALESCE(stock_minimo, 5)
            ORDER BY stock_actual ASC
            LIMIT 5
        """, (uid,))
        stock_bajo = [{'id': r['id'], 'nombre': r['nombre'], 'stock_actual': _f(r['stock_actual']),
                       'stock_minimo': _f(r['stock_minimo']), 'unidad_medida': r['unidad_medida']}
                      for r in cursor.fetchall()]

    return {
        'anio': anio, 'mes': mes, 'periodo': periodo,
        'kpis': kpis, 'logro': logro,
        'diario': diario, 'historico': historico,
        'top_productos': top_productos, 'top_clientes': top_clientes,
        'inventario_activo': inventario_activo, 'stock_bajo': stock_bajo,
        'calendario': calendario_mes(cursor, uid, anio, mes),
    }


def calendario_mes(cursor, uid, anio=None, mes=None):
    """Folios del mes agrupados por día (como /api/historial/calendario de la web)."""
    anio, mes, periodo = _periodo(anio, mes)
    cursor.execute("""
        SELECT id, cliente, total, estado, to_char(fecha, 'YYYY-MM-DD') AS dia
        FROM ventas
        WHERE user_id = %s AND to_char(fecha, 'YYYY-MM') = %s AND estado != 'cancelado'
        ORDER BY fecha, id
    """, (uid, periodo))
    dias = {}
    for r in cursor.fetchall():
        dias.setdefault(r['dia'], []).append({
            'id': r['id'], 'cliente': r['cliente'] or 'Cliente General',
            'total': _f(r['total']), 'estado': r['estado'],
        })
    return dias
