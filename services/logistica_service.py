"""
Logística: punto de despacho, tarifas locales y zonas de paquetería.

Lo usan la API de la app (routes/api_v1.py) y la web (routes/configuracion_bp.py).
Toda operación sobre zonas y tarifas revisa que pertenezcan al usuario.
"""
import json
from urllib.parse import urlparse

from services.inventario_service import InventarioError

# Estados de México con la clave que usa la paquetería nacional (zonas)
ESTADOS = [
    ('AGS', 'Aguascalientes'), ('BC', 'Baja California'), ('BCS', 'Baja California Sur'),
    ('CAMP', 'Campeche'), ('CHIS', 'Chiapas'), ('CHIH', 'Chihuahua'), ('CDMX', 'Ciudad de México'),
    ('COAH', 'Coahuila'), ('COL', 'Colima'), ('DGO', 'Durango'), ('MEX', 'Estado de México'),
    ('GTO', 'Guanajuato'), ('GRO', 'Guerrero'), ('HGO', 'Hidalgo'), ('JAL', 'Jalisco'),
    ('MICH', 'Michoacán'), ('MOR', 'Morelos'), ('NAY', 'Nayarit'), ('NL', 'Nuevo León'),
    ('OAX', 'Oaxaca'), ('PUE', 'Puebla'), ('QRO', 'Querétaro'), ('QROO', 'Quintana Roo'),
    ('SLP', 'San Luis Potosí'), ('SIN', 'Sinaloa'), ('SON', 'Sonora'), ('TAB', 'Tabasco'),
    ('TAMS', 'Tamaulipas'), ('TLAX', 'Tlaxcala'), ('VER', 'Veracruz'), ('YUC', 'Yucatán'),
    ('ZAC', 'Zacatecas'),
]

# Solo se expanden links de estos dominios (evita que el servidor visite cualquier URL)
HOSTS_MAPS = ('maps.app.goo.gl', 'goo.gl', 'google.com', 'www.google.com', 'maps.google.com',
              'google.com.mx', 'www.google.com.mx', 'maps.google.com.mx', 'maps.apple.com')


def es_link_de_mapas(texto):
    try:
        host = (urlparse(texto.strip()).hostname or '').lower()
    except ValueError:
        return False
    return host in HOSTS_MAPS


def _num(valor, campo, minimo=0.0):
    try:
        n = float(valor)
    except (TypeError, ValueError):
        raise InventarioError(f'{campo}: escribe un número válido.')
    if n < minimo:
        raise InventarioError(f'{campo} no puede ser menor a {minimo:g}.')
    return n


def _estados(valor):
    if isinstance(valor, str):
        valor = [x.strip() for x in valor.upper().split(',')]
    lista = [str(x).strip().upper() for x in (valor or []) if str(x).strip()]
    if 'TODOS' in lista or 'ALL' in lista:
        return ['ALL']
    return list(dict.fromkeys(lista))


def _zona_propia(cursor, uid, zona_id):
    cursor.execute("SELECT id, zone_name FROM shipping_zones WHERE id = %s AND user_id = %s", (zona_id, uid))
    zona = cursor.fetchone()
    if not zona:
        raise InventarioError('Zona no encontrada.', 404)
    return zona


def obtener(cursor, uid):
    cursor.execute("SELECT * FROM shipping_configs WHERE user_id = %s", (uid,))
    c = cursor.fetchone() or {}
    cursor.execute("SELECT * FROM shipping_zones WHERE user_id = %s ORDER BY id", (uid,))
    zonas = cursor.fetchall()
    tarifas = {}
    if zonas:
        cursor.execute("""
            SELECT id, zone_id, max_weight_kg, price FROM shipping_rates
            WHERE zone_id = ANY(%s) ORDER BY max_weight_kg
        """, ([z['id'] for z in zonas],))
        for t in cursor.fetchall():
            tarifas.setdefault(t['zone_id'], []).append(
                {'id': t['id'], 'peso_max': float(t['max_weight_kg'] or 0), 'precio': float(t['price'] or 0)})

    def estados(z):
        v = z['states_included']
        try:
            return json.loads(v) if isinstance(v, str) else (v or [])
        except ValueError:
            return []

    def coord(v):
        try:
            return float(v) if v not in (None, '') else None
        except (TypeError, ValueError):
            return None

    return {
        'origen': {'direccion': c.get('origin_address') or '', 'lat': coord(c.get('origin_lat')),
                   'lng': coord(c.get('origin_lng'))},
        'tarifa_base': float(c.get('local_base_rate') or 35),
        'costo_km': float(c.get('local_km_rate') or 8),
        'margen': int(c.get('safety_margin_percent') or 10) if c else 10,
        'zonas': [{'id': z['id'], 'nombre': z['zone_name'], 'estados': estados(z),
                   'tarifas': tarifas.get(z['id'], [])} for z in zonas],
        'estados_disponibles': [{'clave': k, 'nombre': n} for k, n in ESTADOS],
    }


def guardar_base(cursor, uid, datos):
    """Punto de despacho y tarifas locales. La app manda las coordenadas que eligieron en el mapa."""
    direccion = (datos.get('direccion') or '').strip()[:300]
    lat, lng = datos.get('lat'), datos.get('lng')
    if lat is not None and lng is not None:
        lat, lng = _num(lat, 'Latitud', -90), _num(lng, 'Longitud', -180)
        if lat > 90 or lng > 180:
            raise InventarioError('Las coordenadas no son válidas.')
    else:
        lat = lng = None
    base = _num(datos.get('tarifa_base', 0), 'Banderazo')
    km = _num(datos.get('costo_km', 0), 'Costo por km')
    margen = int(_num(datos.get('margen', 10), 'Margen'))

    cursor.execute("SELECT id FROM shipping_configs WHERE user_id = %s", (uid,))
    if cursor.fetchone():
        cursor.execute("""
            UPDATE shipping_configs SET origin_address = %s, origin_lat = %s, origin_lng = %s,
                   local_base_rate = %s, local_km_rate = %s, safety_margin_percent = %s
            WHERE user_id = %s
        """, (direccion, lat, lng, base, km, margen, uid))
    else:
        cursor.execute("""
            INSERT INTO shipping_configs (user_id, origin_address, origin_lat, origin_lng,
                                          local_base_rate, local_km_rate, safety_margin_percent)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
        """, (uid, direccion, lat, lng, base, km, margen))
    cursor.execute("INSERT INTO logs_actividad (user_id, accion, modulo) VALUES (%s, %s, %s)",
                   (uid, "Actualizó su logística local (app)", "Logística"))
    return obtener(cursor, uid)


def crear_zona(cursor, uid, datos):
    nombre = (datos.get('nombre') or '').strip()[:100]
    estados = _estados(datos.get('estados'))
    if not nombre:
        raise InventarioError('Escribe un nombre para la zona.')
    if not estados:
        raise InventarioError('Elige al menos un estado (o "Todo México").')
    cursor.execute("INSERT INTO shipping_zones (user_id, zone_name, states_included) VALUES (%s, %s, %s)",
                   (uid, nombre, json.dumps(estados)))
    cursor.execute("INSERT INTO logs_actividad (user_id, accion, modulo) VALUES (%s, %s, %s)",
                   (uid, f"Creó la zona de envío '{nombre}'", "Logística"))
    return obtener(cursor, uid)


def eliminar_zona(cursor, uid, zona_id):
    _zona_propia(cursor, uid, zona_id)
    cursor.execute("DELETE FROM shipping_rates WHERE zone_id = %s", (zona_id,))
    cursor.execute("DELETE FROM shipping_zones WHERE id = %s AND user_id = %s", (zona_id, uid))
    return obtener(cursor, uid)


def crear_tarifa(cursor, uid, zona_id, datos):
    _zona_propia(cursor, uid, zona_id)
    peso = _num(datos.get('peso_max'), 'Peso máximo')
    precio = _num(datos.get('precio'), 'Precio')
    if peso <= 0:
        raise InventarioError('El peso máximo debe ser mayor a cero.')
    cursor.execute("INSERT INTO shipping_rates (zone_id, max_weight_kg, price) VALUES (%s, %s, %s)",
                   (zona_id, peso, precio))
    return obtener(cursor, uid)


def eliminar_tarifa(cursor, uid, tarifa_id):
    cursor.execute("""
        DELETE FROM shipping_rates WHERE id = %s
          AND zone_id IN (SELECT id FROM shipping_zones WHERE user_id = %s)
        RETURNING id
    """, (tarifa_id, uid))
    if not cursor.fetchone():
        raise InventarioError('Tarifa no encontrada.', 404)
    return obtener(cursor, uid)
