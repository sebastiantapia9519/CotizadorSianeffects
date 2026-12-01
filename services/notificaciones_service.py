"""
Campanita de notificaciones para la app: las mismas alertas que obtener_alertas() de la web
(stock bajo, plan por vencer, mensajes directos y anuncios globales), en texto plano.
"""
import html
import re
from datetime import datetime, timezone


class NotificacionError(Exception):
    def __init__(self, mensaje, status=400):
        super().__init__(mensaje)
        self.mensaje = mensaje
        self.status = status


def _texto(valor):
    """Los mensajes del admin pueden traer HTML; la app los muestra como texto."""
    sin_tags = re.sub(r'<br\s*/?>', '\n', str(valor or ''), flags=re.I)
    sin_tags = re.sub(r'<[^>]+>', '', sin_tags)
    return html.unescape(sin_tags).strip()


def _red(url):
    u = (url or '').lower()
    for clave, red in (('tiktok.com', 'tiktok'), ('instagram.com', 'instagram'), ('facebook.com', 'facebook'),
                       ('youtube.com', 'youtube'), ('youtu.be', 'youtube'), ('wa.me', 'whatsapp'),
                       ('whatsapp.com', 'whatsapp')):
        if clave in u:
            return red
    return 'enlace' if u else None


def _fecha(v):
    return v.strftime('%Y-%m-%dT%H:%M:%SZ') if hasattr(v, 'strftime') else None


def listar(cursor, uid):
    avisos = []

    # 1. Stock bajo (si lleva inventario)
    cursor.execute("SELECT inventario_activo FROM configuracion WHERE user_id = %s", (uid,))
    cfg = cursor.fetchone()
    if cfg and cfg['inventario_activo']:
        cursor.execute("""
            SELECT id, nombre, stock_actual, unidad_medida FROM materiales
            WHERE user_id = %s AND stock_actual <= stock_minimo
            ORDER BY stock_actual ASC, nombre
        """, (uid,))
        for m in cursor.fetchall():
            stock = float(m['stock_actual'] or 0)
            avisos.append({
                'id': f"stock-{m['id']}", 'tipo': 'stock',
                'nivel': 'danger' if stock <= 0 else 'warning',
                'titulo': 'Agotado' if stock <= 0 else 'Stock bajo',
                'mensaje': f"{m['nombre']} · quedan {stock:g} {m['unidad_medida'] or ''}".strip(),
                'url': None, 'red': None, 'destino': 'inventario', 'cerrable': False, 'fecha': None,
            })

    # 2. Plan por vencer (solo usuarios normales, como la web)
    cursor.execute("SELECT subscription_end, role FROM usuarios WHERE id = %s", (uid,))
    u = cursor.fetchone()
    if u and u['role'] == 0 and u['subscription_end']:
        fin = u['subscription_end']
        if isinstance(fin, str):
            try:
                fin = datetime.strptime(fin[:19], '%Y-%m-%d %H:%M:%S')
            except ValueError:
                fin = None
        if fin is not None:
            fin = fin if fin.tzinfo else fin.replace(tzinfo=timezone.utc)
            dias = (fin - datetime.now(timezone.utc)).days
            if 0 <= dias <= 5:
                # Sin enlace de pago: Apple no permite mandar a comprar fuera de la App Store
                avisos.append({
                    'id': 'plan', 'tipo': 'plan', 'nivel': 'danger',
                    'titulo': 'Tu plan está por vencer',
                    'mensaje': 'Vence hoy.' if dias == 0 else f"Vence en {dias} {'día' if dias == 1 else 'días'}.",
                    'url': None, 'red': None, 'destino': 'cuenta', 'cerrable': False, 'fecha': None,
                })

    # 3. Mensajes directos sin leer
    cursor.execute("""
        SELECT id, titulo, mensaje, tipo, url, fecha_creacion FROM notificaciones_manuales
        WHERE user_id = %s AND leida = FALSE
        ORDER BY fecha_creacion DESC
    """, (uid,))
    for n in cursor.fetchall():
        avisos.append({
            'id': f"mensaje-{n['id']}", 'tipo': 'mensaje', 'nivel': n['tipo'] or 'info',
            'titulo': _texto(n['titulo']), 'mensaje': _texto(n['mensaje']),
            'url': n['url'] or None, 'red': _red(n['url']), 'destino': None, 'cerrable': True,
            'fecha': _fecha(n['fecha_creacion']),
        })

    # 4. Anuncios globales que no ha cerrado
    cursor.execute("""
        SELECT g.id, g.titulo, g.mensaje, g.tipo, g.url, g.fecha_creacion
        FROM anuncios_globales g
        LEFT JOIN anuncios_vistos v ON g.id = v.anuncio_id AND v.user_id = %s
        WHERE g.activo = TRUE AND v.anuncio_id IS NULL
        ORDER BY g.fecha_creacion DESC
    """, (uid,))
    for g in cursor.fetchall():
        avisos.append({
            'id': f"anuncio-{g['id']}", 'tipo': 'anuncio', 'nivel': g['tipo'] or 'info',
            'titulo': _texto(g['titulo']), 'mensaje': _texto(g['mensaje']),
            'url': g['url'] or None, 'red': _red(g['url']), 'destino': None, 'cerrable': True,
            'fecha': _fecha(g['fecha_creacion']),
        })

    return {'notificaciones': avisos, 'total': len(avisos)}


def cerrar(cursor, uid, aviso_id):
    """Marca como leído un mensaje directo o un anuncio (los automáticos se quitan solos)."""
    tipo, _, num = str(aviso_id or '').partition('-')
    if not num.isdigit():
        raise NotificacionError('Esta notificación no se puede cerrar.')
    num = int(num)
    if tipo == 'mensaje':
        # A diferencia de /marcar-leida de la web, solo el dueño puede marcarla
        cursor.execute("UPDATE notificaciones_manuales SET leida = TRUE WHERE id = %s AND user_id = %s", (num, uid))
        if cursor.rowcount == 0:
            raise NotificacionError('Notificación no encontrada.', 404)
    elif tipo == 'anuncio':
        cursor.execute("SELECT 1 FROM anuncios_globales WHERE id = %s AND activo = TRUE", (num,))
        if not cursor.fetchone():
            raise NotificacionError('Notificación no encontrada.', 404)
        cursor.execute("INSERT INTO anuncios_vistos (user_id, anuncio_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                       (uid, num))
    else:
        raise NotificacionError('Esta notificación no se puede cerrar.')
    return listar(cursor, uid)
