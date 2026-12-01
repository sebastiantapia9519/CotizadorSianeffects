"""
Lógica del cotizador compartida entre la web y la API de la app.

- calcular_precio_producto: el mismo cálculo que hace el cotizador web en
  JavaScript (calcularTotal en templates/cotizador.html), pero en el servidor
  y con los precios tomados de la BD.
- guardar_venta_core: crea o actualiza una cotización/venta. Es el cuerpo de
  la ruta /guardar_venta movido aquí sin cambios de comportamiento.
"""

import json
import math
from datetime import datetime, timedelta, timezone

from dateutil import parser
from flask import current_app

from utils.datetime_utils import now_utc, utc_to_local, ahora_sql


class CotizacionError(Exception):
    def __init__(self, mensaje, status=400):
        super().__init__(mensaje)
        self.mensaje = mensaje
        self.status = status


def parse_optional_int(value):
    if value in (None, '', 'null'):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def is_general_customer_name(value):
    return (value or '').strip().lower() == 'cliente general'


def _f(value, default=0.0):
    try:
        return float(value) if value is not None else default
    except (TypeError, ValueError):
        return default


def _r2(value):
    # Igual que Math.round(x * 100) / 100 en JS
    return math.floor(value * 100 + 0.5) / 100


def calcular_precio_producto(cursor, user_id, materiales, equipos, mano_obra=0, precio_manual=None):
    """
    materiales: [{'id': 3, 'cantidad': 2.5}, ...]
    equipos:    [5, 7]  (ids de maquinaria usada)
    mano_obra:  minutos si labor_activa está activado en Configuración; si no, dinero.
    precio_manual: precio unitario que el usuario quiere cobrar (se respeta si
                   no es menor al costo de producción, igual que en la web).
    """
    cursor.execute('SELECT * FROM configuracion WHERE user_id = %s', (user_id,))
    config = cursor.fetchone() or {}

    composicion = []

    # 1. Materiales (cada renglón se redondea a 2 decimales como en la web)
    total_materiales = 0.0
    ids_mat = [parse_optional_int(m.get('id')) for m in materiales or []]
    precios = {}
    if any(ids_mat):
        cursor.execute(
            'SELECT id, nombre, precio_unitario, unidad_medida FROM materiales WHERE user_id = %s AND id = ANY(%s)',
            (user_id, [i for i in ids_mat if i])
        )
        precios = {r['id']: r for r in cursor.fetchall()}
    for m, mid in zip(materiales or [], ids_mat):
        mat = precios.get(mid)
        if not mat:
            raise CotizacionError(f'Material {m.get("id")} no encontrado', 404)
        cantidad = _f(m.get('cantidad'))
        if cantidad < 0:
            raise CotizacionError('Cantidad de material inválida', 400)
        total_materiales += round(_f(mat['precio_unitario']) * cantidad, 2)
        composicion.append({'tipo': 'material', 'nombre': mat['nombre'], 'id': str(mid), 'cantidad': cantidad})

    # 2. Maquinaria
    total_maquinaria = 0.0
    ids_eq = [i for i in (parse_optional_int(e) for e in equipos or []) if i]
    if ids_eq:
        cursor.execute(
            'SELECT id, nombre, costo_desgaste FROM maquinaria WHERE user_id = %s AND id = ANY(%s)',
            (user_id, ids_eq)
        )
        filas = {r['id']: r for r in cursor.fetchall()}
        for eid in ids_eq:
            eq = filas.get(eid)
            if not eq:
                raise CotizacionError(f'Equipo {eid} no encontrado', 404)
            costo = _f(eq['costo_desgaste'])
            total_maquinaria += costo
            composicion.append({'tipo': 'maquinaria', 'nombre': eq['nombre'], 'id': str(eid), 'costo': costo})

    # 3. Mano de obra (tiempo o monto fijo)
    mano_obra = _f(mano_obra)
    labor_activa = bool(config.get('labor_activa'))
    if labor_activa:
        salario = _f(config.get('salario_deseado'), 15000)
        horas_mes = _f(config.get('horas_semanales'), 20) * 4.33
        costo_minuto = (salario / horas_mes) / 60 if horas_mes > 0 else 0
        extra = mano_obra * costo_minuto
    else:
        extra = mano_obra
    if mano_obra > 0:
        composicion.append({
            'tipo': 'tiempo_fabricacion' if labor_activa else 'costo_extra',
            'nombre': 'Tiempo de Fabricación' if labor_activa else 'Costo Extra',
            'valor': mano_obra,
        })

    # 4. Costos operativos (porcentaje)
    costo_base = total_materiales + total_maquinaria + extra
    factor_operativo = _f(config.get('porcentaje_gastos_operativos'))
    costo_operativo = costo_base * (factor_operativo / 100)

    # 5-6. Costo total y precio sugerido (la ganancia no multiplica tu sueldo)
    costo_total = costo_base + costo_operativo
    margen = _f(config.get('margen_ganancia'))
    base_ganancia = total_materiales + total_maquinaria + costo_operativo
    precio_sugerido = base_ganancia + base_ganancia * (margen / 100) + extra

    costo_produccion = _r2(costo_total)
    sugerido = _r2(precio_sugerido)
    precio_manual = None if precio_manual in (None, '') else _f(precio_manual)
    usa_manual = precio_manual is not None and precio_manual >= costo_total
    precio = precio_manual if usa_manual else sugerido

    return {
        'costo_materiales': round(total_materiales, 2),
        'costo_maquinaria': round(total_maquinaria, 2),
        'costo_mano_obra': round(extra, 2),
        'costo_operativo': round(costo_operativo, 2),
        'costo_unitario': costo_produccion,
        'precio_sugerido': sugerido,
        'precio_unitario': _r2(precio),
        'precio_manual_aplicado': usa_manual,
        'composicion': composicion,
    }


def guardar_venta_core(cursor, u_id, data):
    """
    Crea o actualiza una cotización/venta y sus detalles. NO hace commit.
    Devuelve el id de la venta. Lanza CotizacionError con mensaje y status HTTP.
    """
    # --- BLOQUE DE FECHAS SEGURO ---
    fecha_usuario = data.get('fecha_venta') 
    # Obtenemos la fecha de hoy local para comparar y no adelantarnos al futuro
    ahora_local = utc_to_local(now_utc())
    hoy_local = ahora_local.strftime('%Y-%m-%d') if ahora_local else now_utc().strftime('%Y-%m-%d')

    # 1. Definimos fecha_actual
    fecha_manual = None
    if fecha_usuario and str(fecha_usuario)[:10] != hoy_local:
        try:
            dia = datetime.strptime(str(fecha_usuario)[:10], '%Y-%m-%d').date()
        except ValueError:
            dia = None
        # Solo días pasados: una fecha futura o inválida se toma como hoy
        if dia and ahora_local and dia < ahora_local.date():
            # El día que eligió + la hora actual EN MÉXICO, guardado en UTC
            # (antes se mezclaba con la hora UTC y las ventas de la noche caían un día antes)
            local = ahora_local.replace(year=dia.year, month=dia.month, day=dia.day)
            fecha_manual = local.astimezone(timezone.utc)
    fecha_actual = fecha_manual or ahora_sql()

    # 2. Definimos fecha_vencimiento (Siempre basada en fecha_actual)
    try:
        # Intentamos calcular 2 días después de la fecha de la venta
        if isinstance(fecha_actual, str):
            base_fecha = parser.parse(fecha_actual)
        else:
            base_fecha = fecha_actual
        fecha_vencimiento = base_fecha + timedelta(days=2)
    except Exception as e:
        # Si algo falla, el "Plan B" es 2 días desde hoy
        fecha_vencimiento = ahora_sql(dias=2)
    # --- FIN DEL BLOQUE ---

    cursor.execute('SELECT inventario_activo FROM configuracion WHERE user_id=%s', (u_id,))
    config = cursor.fetchone()
    usar_inventario = config['inventario_activo'] if config else False

    venta_id = data.get('id')
    if venta_id in ("", None):
        venta_id = None
    else:
        venta_id = int(venta_id)

    cliente = (data.get('cliente') or 'Cliente General').strip() or 'Cliente General'
    cliente_id_payload = parse_optional_int(data.get('cliente_id'))
    cliente_id = None
    items = data.get('items', [])
    costo_envio = float(data.get('envio', 0))
    descuento_pct = float(data.get('descuento_porcentaje', 0))
    descuento_monto = float(data.get('descuento_monto', 0))
    tax_percent = float(data.get('tax_percent', 0)) 

    estado = data.get('estado', 'pagado')
    monto_pagado_request = float(data.get('pago_inicial', 0)) 

    pagado_historico = 0.0
    if venta_id:
        cursor.execute("""
            SELECT monto_pagado, estado, fecha
            FROM ventas
            WHERE id=%s AND user_id=%s
            FOR UPDATE
        """, (venta_id, u_id))
        row = cursor.fetchone()
        # Sin esto, un id ajeno borraría los productos de ese folio (el DELETE de abajo no filtra por usuario)
        if not row:
            raise CotizacionError('Folio no encontrado.', 404)
        if row['estado'] == 'cancelada':
            raise CotizacionError('No se puede editar un folio anulado.', 400)
        pagado_historico = float(row['monto_pagado'] or 0)
        # Editar no cambia la fecha del folio, salvo que el usuario elija otro día a propósito
        fecha_original = row.get('fecha')
        if fecha_original:
            dia_original = fecha_original if isinstance(fecha_original, str) else utc_to_local(fecha_original).strftime('%Y-%m-%d')
            if not fecha_usuario or str(dia_original)[:10] == str(fecha_usuario)[:10]:
                fecha_actual = fecha_original

    monto_pagado_total = pagado_historico + monto_pagado_request

    subtotal_calculado = 0.0
    costo_total_calculado = 0.0

    # --- COSTOS OPERATIVOS (PORCENTAJE) ---
    cursor.execute("""
        SELECT porcentaje_gastos_operativos 
        FROM configuracion 
        WHERE user_id=%s
    """, (u_id,))
    config_row = cursor.fetchone()
    porcentaje_operativo = float(config_row['porcentaje_gastos_operativos']) if config_row and config_row['porcentaje_gastos_operativos'] else 0.0

    if cliente_id_payload:
        cursor.execute("""
            SELECT id
            FROM clientes
            WHERE id = %s AND user_id = %s
        """, (cliente_id_payload, u_id))
        if not cursor.fetchone():
            raise CotizacionError('Cliente no encontrado', 404)
        cliente_id = cliente_id_payload
        cursor.execute("""
            UPDATE clientes
            SET nombre = %s
            WHERE id = %s AND user_id = %s
        """, (cliente, cliente_id, u_id))
    elif not is_general_customer_name(cliente):
        cursor.execute("""
            INSERT INTO clientes (user_id, nombre)
            VALUES (%s, %s)
            RETURNING id
        """, (u_id, cliente))
        cliente_id = cursor.fetchone()['id']

    for item in items:
        cantidad = float(item.get('cantidad', 0))
        precio_u = float(item.get('precio_unitario', 0))
        costo_u = float(item.get('costo_unitario', 0))

        if cantidad <= 0 or precio_u < 0:
            raise CotizacionError('Cantidades o precios invalidos', 400)

        item_subtotal_real = cantidad * precio_u 
        item['subtotal'] = item_subtotal_real 

        subtotal_calculado += item_subtotal_real
        costo_total_calculado += (cantidad * costo_u)

    subtotal_calculado = round(subtotal_calculado, 2)

    if descuento_pct > 0:
        descuento_monto = round(subtotal_calculado * (descuento_pct / 100), 2)

    if descuento_monto > subtotal_calculado:
        descuento_monto = subtotal_calculado 

    subtotal_con_descuento = round(subtotal_calculado - descuento_monto, 2)
    base_imponible = round(subtotal_con_descuento + costo_envio, 2)

    tax_amount_calculado = 0.0
    tax_engine = "none"

    if tax_percent > 0:
        tax_amount_calculado = base_imponible * (tax_percent / 100)
        tax_engine = f"IVA {int(tax_percent)}%" if tax_percent.is_integer() else f"IVA {tax_percent}%"

    # Calculamos el costo operativo basado en el costo base de los productos
    costo_operativo_de_esta_venta = costo_total_calculado * (porcentaje_operativo / 100.0)

    # Se lo sumamos al costo total para saber tu costo real final
    costo_total_calculado += costo_operativo_de_esta_venta

    total_calculado_exacto = base_imponible + tax_amount_calculado
    total_calculado = math.ceil(total_calculado_exacto) 

    # Si el redondeo hacia arriba cabe dentro del descuento, lo absorbemos ahí
    # para mantener intactos los precios unitarios de los productos.
    diferencia_redondeo = round(total_calculado - total_calculado_exacto, 2)
    factor_tax = 1 + (tax_percent / 100)
    ajuste_descuento = round(diferencia_redondeo / factor_tax, 2)
    if diferencia_redondeo > 0 and descuento_monto >= ajuste_descuento:
        descuento_monto = round(descuento_monto - ajuste_descuento, 2)
        subtotal_con_descuento = round(subtotal_calculado - descuento_monto, 2)
        base_imponible = round(subtotal_con_descuento + costo_envio, 2)
        if tax_percent > 0:
            tax_amount_calculado = base_imponible * (tax_percent / 100)

    monto_pagado_real = min(monto_pagado_total, total_calculado)
    saldo_pendiente_real = total_calculado - monto_pagado_real

    if saldo_pendiente_real < 0.05: 
        saldo_pendiente_real = 0.0
        estado = 'pagado'
    elif monto_pagado_real > 0:
        estado = 'anticipo'

    #fecha_actual = ahora_sql()
    #fecha_vencimiento = ahora_sql(dias=2) 

    if venta_id:
        cursor.execute('''
            UPDATE ventas 
            SET cliente=%s, cliente_id=%s, subtotal=%s, envio=%s, descuento_porcentaje=%s, descuento_monto=%s,
            impuestos=%s, tax_engine=%s,
            total=%s, costo_total=%s, costo_fijo_prorrateado=%s,
            estado=%s, monto_pagado=%s, saldo_pendiente=%s, fecha=%s
            WHERE id=%s AND user_id=%s
        ''', (
                cliente, cliente_id, subtotal_calculado, costo_envio, descuento_pct, descuento_monto,
                tax_amount_calculado, tax_engine,
                total_calculado,
                costo_total_calculado,
                round(costo_operativo_de_esta_venta, 2),
                estado,
                monto_pagado_real,
                saldo_pendiente_real,
                fecha_actual,
                venta_id,
                u_id
        ))
        cursor.execute('DELETE FROM venta_detalles WHERE venta_id=%s', (venta_id,))
    else:
        cursor.execute('''
            INSERT INTO ventas (
                user_id, fecha, cliente, cliente_id, subtotal, envio, 
                descuento_porcentaje, descuento_monto, 
                impuestos, tax_engine,
                total, costo_total, costo_fijo_prorrateado,
                estado, 
                monto_pagado, saldo_pendiente, fecha_vencimiento
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
        ''', (
                u_id,
                fecha_actual,
                cliente,
                cliente_id,
                subtotal_calculado,
                costo_envio,
                descuento_pct,
                descuento_monto,
                tax_amount_calculado,
                tax_engine,
                total_calculado,
                costo_total_calculado,
                round(costo_operativo_de_esta_venta, 2),
                estado,
                monto_pagado_real,
                saldo_pendiente_real,
                fecha_vencimiento
        ))
        venta_id = cursor.fetchone()['id']

    materiales_a_descontar = {}

    for item in items:
        # Atrapamos el valor de cortesía (por defecto False si no viene)
        es_cortesia = bool(item.get('es_cortesia', False))

        cursor.execute('''
            INSERT INTO venta_detalles (
                venta_id, concepto, cantidad, precio_unitario, 
                costo_unitario, subtotal, composicion, es_cortesia
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        ''', (
            venta_id,
            item['concepto'],
            float(item['cantidad']),
            float(item.get('precio_unitario', 0)),
            float(item.get('costo_unitario', 0)),
            float(item['subtotal']),
            item.get('composicion', '[]'),
            es_cortesia
        ))

        if usar_inventario and not data.get('id'): 
            try:
                composicion = json.loads(item.get('composicion', '[]'))
                cantidad_producto = float(item['cantidad'])

                for comp in composicion:
                    if comp.get('tipo') == 'material':
                        material_id = comp.get('id')
                        cantidad_requerida = float(comp.get('cantidad', 0)) * cantidad_producto

                        if cantidad_requerida > 0:
                            materiales_a_descontar[material_id] = materiales_a_descontar.get(material_id, 0) + cantidad_requerida
            except Exception as e:
                current_app.logger.warning(f"INVENTORY_CALC_WARNING: Error calculando receta en memoria para venta - {e}")

    if usar_inventario and not data.get('id') and materiales_a_descontar:
        try:
            for mat_id, total_descuento in materiales_a_descontar.items():
                cursor.execute('UPDATE materiales SET stock_actual = stock_actual - %s WHERE id = %s', (total_descuento, mat_id))
                cursor.execute('''
                    INSERT INTO movimientos_inventario 
                    (user_id, material_id, tipo, cantidad, motivo, stock_resultante, fecha)
                    VALUES (%s, %s, 'salida', %s, %s, 
                        (SELECT stock_actual FROM materiales WHERE id=%s), %s)
                ''', (u_id, mat_id, total_descuento, f"Venta #{venta_id} - Descuento agrupado", mat_id, ahora_sql()))
        except Exception as e:
            current_app.logger.error(f"INVENTORY_DB_ERROR: Error descontando stock para venta {venta_id} - {e}")


    try:
        # Determinamos si es nueva o si está editando una existente
        es_nueva = not bool(data.get('id'))
        mensaje_log = f"Creó la Cotización/Venta #{venta_id}" if es_nueva else f"Actualizó la Cotización/Venta #{venta_id}"

        cursor.execute("""
            INSERT INTO logs_actividad (user_id, accion, modulo) 
            VALUES (%s, %s, %s)
        """, (u_id, mensaje_log, "Cotizador"))
    except Exception as e:
        current_app.logger.warning(f"Error al guardar log de actividad en Cotizador: {e}")


    return venta_id
