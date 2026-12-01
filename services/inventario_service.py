"""
Materiales, equipos (maquinaria) y configuración del negocio para la API de la app.
Mismas reglas que las rutas web (routes/inventory.py y routes/configuracion_bp.py):

- Material: precio_unitario = precio_compra / cantidad_paquete. Nombre único por usuario.
- Equipo: costo_desgaste por uso. Nombre único por usuario.
- No se puede borrar un material o equipo que use alguna receta.
- Receta (tabla productos): nombre único, al menos un material; sus materiales y equipos
  tienen que ser del mismo usuario. La usan la API y las rutas web de recetas.
"""

import json

UNIDADES = {'pieza', 'g', 'kg', 'ml', 'l', 'cm', 'm'}


class InventarioError(Exception):
    def __init__(self, mensaje, status=400, recetas=None):
        super().__init__(mensaje)
        self.mensaje = mensaje
        self.status = status
        self.recetas = recetas or []


def _num(valor, defecto=0.0):
    try:
        return float(valor) if valor not in (None, '') else defecto
    except (TypeError, ValueError):
        raise InventarioError('Revisa los números: deben ser cantidades válidas.')


def _log(cursor, uid, accion, modulo):
    cursor.execute(
        "INSERT INTO logs_actividad (user_id, accion, modulo) VALUES (%s, %s, %s)",
        (uid, accion, modulo),
    )


# =============================================================================
# Materiales
# =============================================================================

def material_json(r):
    return {
        'id': r['id'],
        'nombre': r['nombre'],
        'precio_compra': float(r['precio_compra'] or 0),
        'cantidad_paquete': float(r['cantidad_paquete'] or 1),
        'precio_unitario': float(r['precio_unitario'] or 0),
        'unidad': r['unidad_medida'] or 'pieza',
        'stock_actual': float(r['stock_actual'] or 0) if r.get('stock_actual') is not None else 0.0,
        'stock_minimo': float(r['stock_minimo'] or 0) if r.get('stock_minimo') is not None else 0.0,
    }


def listar_materiales(cursor, uid):
    cursor.execute("SELECT * FROM materiales WHERE user_id = %s ORDER BY LOWER(nombre)", (uid,))
    return [material_json(r) for r in cursor.fetchall()]


def guardar_material(cursor, uid, datos, material_id=None):
    nombre = (datos.get('nombre') or '').strip()
    if not nombre:
        raise InventarioError('El material necesita un nombre.')
    unidad = (datos.get('unidad') or 'pieza').strip().lower()
    if unidad not in UNIDADES:
        unidad = 'pieza'
    precio_compra = _num(datos.get('precio_compra'))
    cantidad_paquete = _num(datos.get('cantidad_paquete'), 1.0)
    stock_minimo = _num(datos.get('stock_minimo'), 5.0)
    if precio_compra < 0 or cantidad_paquete <= 0:
        raise InventarioError('El precio no puede ser negativo y la cantidad del paquete debe ser mayor a 0.')
    precio_unitario = precio_compra / cantidad_paquete

    if material_id:
        cursor.execute(
            "SELECT id FROM materiales WHERE LOWER(nombre) = LOWER(%s) AND user_id = %s AND id != %s",
            (nombre, uid, material_id),
        )
    else:
        cursor.execute("SELECT id FROM materiales WHERE LOWER(nombre) = LOWER(%s) AND user_id = %s", (nombre, uid))
    if cursor.fetchone():
        raise InventarioError(f'Ya tienes un material llamado "{nombre}".', 409)

    if material_id:
        cursor.execute("""
            UPDATE materiales
            SET nombre=%s, es_paquete=TRUE, precio_compra=%s, cantidad_paquete=%s, precio_unitario=%s,
                unidad_medida=%s, stock_minimo=%s
            WHERE id=%s AND user_id=%s
            RETURNING *
        """, (nombre, precio_compra, cantidad_paquete, precio_unitario, unidad, stock_minimo, material_id, uid))
        fila = cursor.fetchone()
        if not fila:
            raise InventarioError('Material no encontrado.', 404)
        _log(cursor, uid, f"Actualizó material '{nombre}' (app)", "Inventario")
    else:
        cursor.execute("""
            INSERT INTO materiales (user_id, nombre, es_paquete, precio_compra, cantidad_paquete, precio_unitario,
                                    unidad_medida, stock_minimo)
            VALUES (%s, %s, TRUE, %s, %s, %s, %s, %s)
            RETURNING *
        """, (uid, nombre, precio_compra, cantidad_paquete, precio_unitario, unidad, stock_minimo))
        fila = cursor.fetchone()
        _log(cursor, uid, f"Creó el material '{nombre}' (app)", "Inventario")
    return material_json(fila)


def eliminar_material(cursor, uid, material_id):
    cursor.execute("SELECT nombre FROM materiales WHERE id=%s AND user_id=%s", (material_id, uid))
    mat = cursor.fetchone()
    if not mat:
        raise InventarioError('Material no encontrado.', 404)
    cursor.execute("""
        SELECT DISTINCT p.nombre FROM productos p
        JOIN producto_detalles pd ON p.id = pd.producto_id
        WHERE pd.material_id = %s AND p.user_id = %s
    """, (material_id, uid))
    recetas = [r['nombre'] for r in cursor.fetchall()]
    if recetas:
        raise InventarioError('Este material se usa en recetas. Quítalo de ellas antes de eliminarlo.', 409, recetas)
    cursor.execute("DELETE FROM movimientos_inventario WHERE material_id=%s AND user_id=%s", (material_id, uid))
    cursor.execute("DELETE FROM materiales WHERE id=%s AND user_id=%s", (material_id, uid))
    _log(cursor, uid, f"Eliminó el material '{mat['nombre']}' (app)", "Inventario")


# =============================================================================
# Stock: compras, merma e historial (mismas reglas que /api/registrar_compra y
# /api/registrar_merma de la web)
# =============================================================================

def _movimiento(cursor, uid, material_id, tipo, cantidad, motivo, stock):
    from utils.datetime_utils import ahora_sql
    cursor.execute("""
        INSERT INTO movimientos_inventario (user_id, material_id, tipo, cantidad, motivo, stock_resultante, fecha)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
    """, (uid, material_id, tipo, cantidad, motivo, stock, ahora_sql()))


def registrar_compra(cursor, uid, material_id, datos):
    """Suma stock. Por paquete multiplica por lo que trae; con costo (>0) actualiza el precio."""
    cantidad = _num(datos.get('cantidad'))
    nuevo_precio = _num(datos.get('nuevo_precio'))
    tipo_ingreso = datos.get('tipo_ingreso') or 'paquete'
    if tipo_ingreso not in ('paquete', 'unidad'):
        raise InventarioError('Formato de compra inválido.')
    if cantidad <= 0 or nuevo_precio < 0 or cantidad > 1_000_000 or nuevo_precio > 10_000_000:
        raise InventarioError('Escribe una cantidad mayor a 0 y un costo válido.')

    cursor.execute("SELECT * FROM materiales WHERE id=%s AND user_id=%s FOR UPDATE", (material_id, uid))
    mat = cursor.fetchone()
    if not mat:
        raise InventarioError('Material no encontrado.', 404)

    por_paquete = float(mat['cantidad_paquete'] or 0)
    if tipo_ingreso == 'paquete' and por_paquete > 0:
        sumar = cantidad * por_paquete
    else:
        sumar = cantidad

    sql = "UPDATE materiales SET stock_actual = COALESCE(stock_actual, 0) + %s"
    params = [sumar]
    if nuevo_precio > 0:
        if tipo_ingreso == 'paquete':
            sql += ", precio_compra = %s, precio_unitario = %s"
            params += [nuevo_precio, nuevo_precio / (por_paquete if por_paquete > 0 else 1)]
        else:
            sql += ", precio_unitario = %s"
            params.append(nuevo_precio)
    sql += " WHERE id = %s AND user_id = %s RETURNING *"
    params += [material_id, uid]
    cursor.execute(sql, params)
    fila = cursor.fetchone()
    _movimiento(cursor, uid, material_id, 'entrada', sumar, 'Compra / Ajuste', fila['stock_actual'])
    _log(cursor, uid, f"Registró compra de {sumar:g} en '{mat['nombre']}' (app)", "Inventario")
    return material_json(fila)


def registrar_merma(cursor, uid, material_id, datos):
    """Resta stock (no puede quedar negativo)."""
    cantidad = _num(datos.get('cantidad'))
    if cantidad <= 0 or cantidad > 1_000_000:
        raise InventarioError('Escribe una cantidad mayor a 0.')
    cursor.execute("SELECT * FROM materiales WHERE id=%s AND user_id=%s FOR UPDATE", (material_id, uid))
    mat = cursor.fetchone()
    if not mat:
        raise InventarioError('Material no encontrado.', 404)
    stock = float(mat['stock_actual'] or 0)
    if stock < cantidad:
        raise InventarioError(f"Stock insuficiente. Tienes {stock:g}.")
    cursor.execute("""
        UPDATE materiales SET stock_actual = COALESCE(stock_actual, 0) - %s
        WHERE id = %s AND user_id = %s RETURNING *
    """, (cantidad, material_id, uid))
    fila = cursor.fetchone()
    _movimiento(cursor, uid, material_id, 'salida', cantidad, 'Merma / Ajuste Manual', fila['stock_actual'])
    _log(cursor, uid, f"Registró merma de {cantidad:g} en '{mat['nombre']}' (app)", "Inventario")
    return material_json(fila)


def historial_movimientos(cursor, uid, offset=0, limite=20, material_id=None):
    offset = max(0, int(offset or 0))
    limite = min(max(1, int(limite or 20)), 50)
    filtro, params = "", [uid]
    if material_id:
        filtro = " AND mi.material_id = %s"
        params.append(material_id)
    cursor.execute(f"""
        SELECT mi.id, mi.tipo, mi.cantidad, mi.motivo, mi.stock_resultante, mi.fecha,
               mi.material_id, m.nombre AS material_nombre, m.unidad_medida
        FROM movimientos_inventario mi
        JOIN materiales m ON mi.material_id = m.id AND m.user_id = mi.user_id
        WHERE mi.user_id = %s{filtro}
        ORDER BY mi.fecha DESC, mi.id DESC
        LIMIT %s OFFSET %s
    """, params + [limite, offset])
    movimientos = [{
        'id': r['id'],
        'tipo': r['tipo'] or '',
        'cantidad': float(r['cantidad'] or 0),
        'motivo': r['motivo'] or '',
        'stock_resultante': float(r['stock_resultante']) if r['stock_resultante'] is not None else None,
        'fecha': r['fecha'].strftime('%Y-%m-%dT%H:%M:%SZ') if r['fecha'] else None,
        'material_id': r['material_id'],
        'material': r['material_nombre'],
        'unidad': r['unidad_medida'] or 'pieza',
    } for r in cursor.fetchall()]
    return {'movimientos': movimientos, 'hay_mas': len(movimientos) == limite}


# =============================================================================
# Equipos
# =============================================================================

def equipo_json(r):
    return {'id': r['id'], 'nombre': r['nombre'], 'costo_por_uso': float(r['costo_desgaste'] or 0)}


def listar_equipos(cursor, uid):
    cursor.execute("SELECT * FROM maquinaria WHERE user_id = %s ORDER BY LOWER(nombre)", (uid,))
    return [equipo_json(r) for r in cursor.fetchall()]


def guardar_equipo(cursor, uid, datos, equipo_id=None):
    nombre = (datos.get('nombre') or '').strip()
    if not nombre:
        raise InventarioError('El equipo necesita un nombre.')
    costo = _num(datos.get('costo_por_uso'))
    if costo < 0:
        raise InventarioError('El costo por uso no puede ser negativo.')

    if equipo_id:
        cursor.execute("SELECT id FROM maquinaria WHERE LOWER(nombre) = LOWER(%s) AND user_id = %s AND id != %s",
                       (nombre, uid, equipo_id))
    else:
        cursor.execute("SELECT id FROM maquinaria WHERE LOWER(nombre) = LOWER(%s) AND user_id = %s", (nombre, uid))
    if cursor.fetchone():
        raise InventarioError(f'Ya existe maquinaria con el nombre "{nombre}".', 409)

    if equipo_id:
        cursor.execute("UPDATE maquinaria SET nombre=%s, costo_desgaste=%s WHERE id=%s AND user_id=%s RETURNING *",
                       (nombre, costo, equipo_id, uid))
        fila = cursor.fetchone()
        if not fila:
            raise InventarioError('Equipo no encontrado.', 404)
        _log(cursor, uid, f"Actualizó equipo '{nombre}' (app)", "Equipos")
    else:
        cursor.execute("INSERT INTO maquinaria (user_id, nombre, costo_desgaste) VALUES (%s, %s, %s) RETURNING *",
                       (uid, nombre, costo))
        fila = cursor.fetchone()
        _log(cursor, uid, f"Registró el equipo '{nombre}' (app)", "Equipos")
    return equipo_json(fila)


def eliminar_equipo(cursor, uid, equipo_id):
    cursor.execute("SELECT nombre FROM maquinaria WHERE id=%s AND user_id=%s", (equipo_id, uid))
    eq = cursor.fetchone()
    if not eq:
        raise InventarioError('Equipo no encontrado.', 404)
    cursor.execute("""
        SELECT DISTINCT p.nombre FROM productos p
        JOIN producto_maquinaria pm ON p.id = pm.producto_id
        WHERE pm.maquinaria_id = %s AND p.user_id = %s
    """, (equipo_id, uid))
    recetas = [r['nombre'] for r in cursor.fetchall()]
    if recetas:
        raise InventarioError('Este equipo se usa en recetas. Quítalo de ellas antes de eliminarlo.', 409, recetas)
    cursor.execute("DELETE FROM maquinaria WHERE id=%s AND user_id=%s", (equipo_id, uid))
    _log(cursor, uid, f"Eliminó el equipo '{eq['nombre']}' (app)", "Equipos")


# =============================================================================
# Configuración del negocio
# =============================================================================

# Campo de la API → (columna, tipo)
CAMPOS_CONFIG = {
    'nombre_empresa': ('nombre_empresa', str),
    'slogan': ('slogan', str),
    'website': ('website', str),
    'notas_ticket': ('notas_ticket', str),
    'margen_ganancia': ('margen_ganancia', float),
    'porcentaje_gastos_operativos': ('porcentaje_gastos_operativos', float),
    'mano_obra_activa': ('labor_activa', bool),
    'salario_deseado': ('salario_deseado', float),
    'horas_semanales': ('horas_semanales', float),
    'inventario_activo': ('inventario_activo', bool),
    'ticket_bw': ('ticket_bw', bool),
    'icono_empresa': ('icono_empresa', str),
}


def leer_configuracion(cursor, uid):
    cursor.execute("SELECT * FROM configuracion WHERE user_id = %s", (uid,))
    c = cursor.fetchone() or {}
    cursor.execute("SELECT id, nombre, monto_mensual, activo FROM gastos_fijos WHERE user_id = %s ORDER BY id", (uid,))
    gastos = [{'id': g['id'], 'nombre': g['nombre'], 'monto_mensual': float(g['monto_mensual'] or 0),
               'activo': bool(g['activo'])} for g in cursor.fetchall()]

    salario = float(c.get('salario_deseado') or 15000)
    horas = float(c.get('horas_semanales') or 20)
    horas_mes = horas * 4.33
    costo_hora = salario / horas_mes if horas_mes > 0 else 0

    return {
        'nombre_empresa': c.get('nombre_empresa') or '',
        'slogan': c.get('slogan') or '',
        'website': c.get('website') or '',
        'notas_ticket': c.get('notas_ticket') or '',
        'icono_empresa': c.get('icono_empresa') or '🎨',
        'logo_url': c.get('logo_empresa') or None,
        'margen_ganancia': float(c.get('margen_ganancia') or 0),
        'porcentaje_gastos_operativos': float(c.get('porcentaje_gastos_operativos') or 0),
        'mano_obra_activa': bool(c.get('labor_activa')),
        'salario_deseado': salario,
        'horas_semanales': horas,
        'costo_por_hora': round(costo_hora, 2),
        'costo_por_minuto': round(costo_hora / 60, 4),
        'inventario_activo': bool(c.get('inventario_activo')),
        'ticket_bw': bool(c.get('ticket_bw')),
        'gastos_fijos': gastos,
        'total_gastos_fijos': round(sum(g['monto_mensual'] for g in gastos if g['activo']), 2),
    }


def actualizar_configuracion(cursor, uid, datos):
    """Actualiza solo los campos que vienen en `datos`."""
    columnas, valores = [], []
    for campo, (columna, tipo) in CAMPOS_CONFIG.items():
        if campo not in datos:
            continue
        valor = datos[campo]
        if tipo is float:
            valor = _num(valor)
            if valor < 0:
                raise InventarioError('Los porcentajes y montos no pueden ser negativos.')
            if columna == 'porcentaje_gastos_operativos' and valor > 100:
                raise InventarioError('El factor operativo no puede ser mayor a 100%.')
        elif tipo is bool:
            valor = bool(valor)
        else:
            valor = (valor or '').strip()
            if columna == 'notas_ticket':
                valor = valor[:150]
            elif columna == 'icono_empresa':
                valor = valor[:8] or '🎨'
        columnas.append(f"{columna} = %s")
        valores.append(valor)

    if not columnas:
        return leer_configuracion(cursor, uid)

    cursor.execute("SELECT id FROM configuracion WHERE user_id = %s", (uid,))
    if not cursor.fetchone():
        cursor.execute("INSERT INTO configuracion (user_id) VALUES (%s)", (uid,))
    cursor.execute(f"UPDATE configuracion SET {', '.join(columnas)} WHERE user_id = %s", valores + [uid])
    if 'nombre_empresa' in datos:
        cursor.execute("UPDATE usuarios SET company_name = %s WHERE id = %s", ((datos['nombre_empresa'] or '').strip(), uid))
    _log(cursor, uid, "Actualizó la configuración de su negocio (app)", "Configuración")
    return leer_configuracion(cursor, uid)


def agregar_gasto_fijo(cursor, uid, datos):
    nombre = (datos.get('nombre') or '').strip()
    if not nombre:
        raise InventarioError('El nombre del gasto es requerido.')
    monto = _num(datos.get('monto_mensual'))
    if monto < 0:
        raise InventarioError('El monto no puede ser negativo.')
    cursor.execute("INSERT INTO gastos_fijos (user_id, nombre, monto_mensual, activo) VALUES (%s, %s, %s, TRUE)",
                   (uid, nombre, monto))
    _log(cursor, uid, f"Agregó gasto fijo: {nombre} (${monto:,.2f}/mes) (app)", "Configuración")


def eliminar_gasto_fijo(cursor, uid, gasto_id):
    cursor.execute("DELETE FROM gastos_fijos WHERE id = %s AND user_id = %s RETURNING nombre", (gasto_id, uid))
    fila = cursor.fetchone()
    if not fila:
        raise InventarioError('Gasto no encontrado.', 404)
    _log(cursor, uid, f"Eliminó gasto fijo: {fila['nombre']} (app)", "Configuración")


# =============================================================================
# Recetas (tabla productos + producto_detalles + producto_maquinaria)
# =============================================================================

def _sufijo(origen):
    return ' (app)' if origen == 'app' else ''


def listar_recetas(cursor, uid):
    """Recetas con sus materiales, equipos y el costo base (materiales + desgaste), como en la web."""
    cursor.execute("SELECT id, nombre FROM productos WHERE user_id = %s ORDER BY LOWER(nombre)", (uid,))
    recetas = {r['id']: {'id': r['id'], 'nombre': r['nombre'], 'materiales': [], 'equipos': []}
               for r in cursor.fetchall()}
    if not recetas:
        return []
    ids = list(recetas)

    cursor.execute("""
        SELECT pd.producto_id, m.id, m.nombre, m.unidad_medida, m.precio_unitario, pd.cantidad
        FROM producto_detalles pd
        JOIN materiales m ON m.id = pd.material_id AND m.user_id = %s
        WHERE pd.producto_id = ANY(%s)
        ORDER BY pd.id
    """, (uid, ids))
    for r in cursor.fetchall():
        cantidad = float(r['cantidad'] or 0)
        precio = float(r['precio_unitario'] or 0)
        recetas[r['producto_id']]['materiales'].append({
            'id': r['id'], 'nombre': r['nombre'], 'unidad': r['unidad_medida'] or 'pieza',
            'cantidad': cantidad, 'precio_unitario': precio, 'costo': round(cantidad * precio, 2),
        })

    cursor.execute("""
        SELECT pm.producto_id, q.id, q.nombre, q.costo_desgaste
        FROM producto_maquinaria pm
        JOIN maquinaria q ON q.id = pm.maquinaria_id AND q.user_id = %s
        WHERE pm.producto_id = ANY(%s)
        ORDER BY pm.id
    """, (uid, ids))
    for r in cursor.fetchall():
        recetas[r['producto_id']]['equipos'].append({
            'id': r['id'], 'nombre': r['nombre'], 'costo_por_uso': float(r['costo_desgaste'] or 0),
        })

    for rec in recetas.values():
        rec['costo_materiales'] = round(sum(m['costo'] for m in rec['materiales']), 2)
        rec['costo_equipos'] = round(sum(e['costo_por_uso'] for e in rec['equipos']), 2)
        rec['costo_base'] = round(rec['costo_materiales'] + rec['costo_equipos'], 2)
    return list(recetas.values())


def obtener_receta(cursor, uid, receta_id):
    for rec in listar_recetas(cursor, uid):
        if rec['id'] == receta_id:
            return rec
    raise InventarioError('Receta no encontrada.', 404)


def guardar_receta(cursor, uid, datos, receta_id=None, origen='app'):
    nombre = (datos.get('nombre') or '').strip()
    if not nombre:
        raise InventarioError('La receta necesita un nombre.')
    if len(nombre) > 150:
        raise InventarioError('El nombre es demasiado largo.')

    # Materiales: [{id, cantidad}] sin repetir (si se repite, se suman las cantidades)
    cantidades = {}
    for m in datos.get('materiales') or []:
        try:
            mid = int(m.get('id'))
        except (TypeError, ValueError, AttributeError):
            raise InventarioError('Hay un material inválido en la receta.')
        cantidad = _num(m.get('cantidad'))
        if cantidad <= 0:
            raise InventarioError('Cada material necesita una cantidad mayor a 0.')
        cantidades[mid] = cantidades.get(mid, 0) + cantidad
    if not cantidades:
        raise InventarioError('Agrega al menos un material a la receta.')

    # Equipos: acepta [3, 4] o [{id: 3}, {id: 4}] (la web manda objetos)
    equipos = []
    for e in datos.get('equipos', datos.get('maquinaria')) or []:
        try:
            eid = int(e.get('id') if isinstance(e, dict) else e)
        except (TypeError, ValueError):
            raise InventarioError('Hay un equipo inválido en la receta.')
        if eid not in equipos:
            equipos.append(eid)

    # Todo tiene que ser de este usuario
    cursor.execute("SELECT id FROM materiales WHERE user_id = %s AND id = ANY(%s)", (uid, list(cantidades)))
    if len(cursor.fetchall()) != len(cantidades):
        raise InventarioError('Uno de los materiales ya no existe. Recarga e intenta de nuevo.')
    if equipos:
        cursor.execute("SELECT id FROM maquinaria WHERE user_id = %s AND id = ANY(%s)", (uid, equipos))
        if len(cursor.fetchall()) != len(equipos):
            raise InventarioError('Uno de los equipos ya no existe. Recarga e intenta de nuevo.')

    if receta_id:
        cursor.execute("SELECT id FROM productos WHERE LOWER(nombre) = LOWER(%s) AND user_id = %s AND id != %s",
                       (nombre, uid, receta_id))
    else:
        cursor.execute("SELECT id FROM productos WHERE LOWER(nombre) = LOWER(%s) AND user_id = %s", (nombre, uid))
    if cursor.fetchone():
        raise InventarioError(f'Ya existe una receta llamada "{nombre}".', 409)

    items_json = json.dumps([{'id': mid, 'cantidad': c} for mid, c in cantidades.items()])
    if receta_id:
        cursor.execute("UPDATE productos SET nombre=%s, items=%s WHERE id=%s AND user_id=%s RETURNING id",
                       (nombre, items_json, receta_id, uid))
        if not cursor.fetchone():
            raise InventarioError('Receta no encontrada.', 404)
        cursor.execute("DELETE FROM producto_detalles WHERE producto_id=%s", (receta_id,))
        cursor.execute("DELETE FROM producto_maquinaria WHERE producto_id=%s", (receta_id,))
        pid = receta_id
        accion = f"Editó la receta '{nombre}'{_sufijo(origen)}"
    else:
        cursor.execute("INSERT INTO productos (user_id, nombre, items) VALUES (%s, %s, %s) RETURNING id",
                       (uid, nombre, items_json))
        pid = cursor.fetchone()['id']
        accion = f"Creó la receta '{nombre}'{_sufijo(origen)}"

    for mid, cantidad in cantidades.items():
        cursor.execute("INSERT INTO producto_detalles (producto_id, material_id, cantidad) VALUES (%s, %s, %s)",
                       (pid, mid, cantidad))
    for eid in equipos:
        cursor.execute("INSERT INTO producto_maquinaria (producto_id, maquinaria_id) VALUES (%s, %s)", (pid, eid))
    _log(cursor, uid, accion, "Recetas")
    return obtener_receta(cursor, uid, pid)


def eliminar_receta(cursor, uid, receta_id, origen='app'):
    cursor.execute("SELECT nombre FROM productos WHERE id=%s AND user_id=%s", (receta_id, uid))
    rec = cursor.fetchone()
    if not rec:
        raise InventarioError('Receta no encontrada.', 404)
    cursor.execute("DELETE FROM producto_detalles WHERE producto_id=%s", (receta_id,))
    cursor.execute("DELETE FROM producto_maquinaria WHERE producto_id=%s", (receta_id,))
    cursor.execute("DELETE FROM productos WHERE id=%s AND user_id=%s", (receta_id, uid))
    _log(cursor, uid, f"Eliminó la receta '{rec['nombre']}'{_sufijo(origen)}", "Recetas")
