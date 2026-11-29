from datetime import timedelta, timezone
import re

import pytz

from flask import Blueprint, current_app, render_template, request, session
from psycopg2.extras import RealDictCursor

from db import get_db_connection
from helpers import admin_required
from utils.datetime_utils import now_utc

dashboard_bp = Blueprint('dashboard', __name__)

PRECIO_MENSUAL = 149
PRECIO_ANUAL = 1490
PRECIOS_PLAN = {
    'mensual': PRECIO_MENSUAL,
    'anual': PRECIO_ANUAL,
}
CLIENTE_COTIZADOR_SQL = "role = 0 AND COALESCE(active_module, 'cotizador') = 'cotizador'"
ESTADOS_NO_ACTIVOS_SQL = "('cancelada', 'cancelado', 'pago fallido', 'vencida', 'vencido', 'expirada')"


TZ_LOCAL = 'America/Monterrey'
PAGO_EXITOSO_SQL = """
    l.modulo = 'Pagos'
    AND (
        l.accion ILIKE 'Activación PRO%%'
        OR l.accion ILIKE 'Renovación PRO%%'
        OR l.accion ILIKE 'Renovación %%exitosa'
        OR l.accion ILIKE 'Renovación Automática Exitosa'
    )
"""
# Ventanas para deduplicar los logs de pago (un mismo cobro deja 2-3 registros:
# checkout.session.completed, invoice.paid con subscription_create y reintentos
# del webhook de Stripe).
VENTANA_MISMO_COBRO = timedelta(minutes=15)
VENTANA_REINTENTO_AUTO = timedelta(days=20)
SESSION_RE = re.compile(r'\b(cs_(?:live|test)_[A-Za-z0-9]+)')


def _local_ts(col):
    """Columna TIMESTAMP (sin zona, guardada en UTC) convertida a hora local."""
    return f"(({col}) AT TIME ZONE 'UTC' AT TIME ZONE '{TZ_LOCAL}')"


def _local_tstz(col):
    """Columna TIMESTAMPTZ convertida a hora local."""
    return f"(({col}) AT TIME ZONE '{TZ_LOCAL}')"


def _period_filter(local_expr, mes_sel, anio_sel):
    clauses = []
    params = []
    if mes_sel:
        clauses.append(f"EXTRACT(MONTH FROM {local_expr}) = %s")
        params.append(int(mes_sel))
    if anio_sel:
        clauses.append(f"EXTRACT(YEAR FROM {local_expr}) = %s")
        params.append(int(anio_sel))
    return clauses, params


def _a_local(dt):
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(pytz.timezone(TZ_LOCAL))


def _en_periodo(dt_local, mes_sel, anio_sel):
    if dt_local is None:
        return False
    if mes_sel and dt_local.month != int(mes_sel):
        return False
    if anio_sel and dt_local.year != int(anio_sel):
        return False
    return True


def _infer_plan(*textos):
    texto = " ".join(str(t or "") for t in textos).lower()
    if 'anual' in texto:
        return 'anual'
    if 'mensual' in texto:
        return 'mensual'
    return 'desconocido'


def _extraer_monto(detalle, plan):
    detalle = detalle or ''
    match = re.search(r'\$\s*([0-9]+(?:[.,][0-9]{1,2})?)', detalle)
    if match:
        return float(match.group(1).replace(',', '.'))
    return PRECIOS_PLAN.get(plan, 0)


def _reconstruir_pagos(logs):
    """
    Convierte los logs de pago (ordenados por usuario y fecha) en cobros reales.

    - Un mismo ID de sesión de Stripe (cs_...) es un solo cobro.
    - Logs a menos de 15 min del cobro anterior del mismo usuario son el mismo cobro.
    - Un "Renovación Automática" a menos de 20 días del cobro anterior es el
      invoice.paid del alta o un reintento del webhook, no un cobro nuevo.

    Tipo de cada cobro: 'nuevo' (primer pago del usuario), 'reactivacion'
    (vuelve a pasar por checkout) o 'renovacion' (cobro recurrente de Stripe).
    """
    pagos = []
    por_usuario = {}
    for log in logs:
        uid = log['user_id']
        estado = por_usuario.setdefault(uid, {'sesiones': set(), 'ultimo': None})
        detalle = log.get('detalle') or ''
        accion = (log.get('accion') or '')
        fecha = log['created_at']
        sid_match = SESSION_RE.search(detalle)
        sid = sid_match.group(1) if sid_match else None
        es_auto = 'automática' in accion.lower() or 'automatica' in accion.lower()

        if sid and sid in estado['sesiones']:
            continue
        ultimo = estado['ultimo']
        if ultimo is not None:
            gap = fecha - ultimo['created_at']
            if gap <= VENTANA_MISMO_COBRO or (es_auto and gap <= VENTANA_REINTENTO_AUTO):
                if sid:
                    estado['sesiones'].add(sid)
                continue

        plan = _infer_plan(accion, detalle, log.get('plan_type'))
        if ultimo is None:
            tipo = 'nuevo'
        elif es_auto:
            tipo = 'renovacion'
        else:
            tipo = 'reactivacion'

        pago = {
            'user_id': uid,
            'username': log.get('username'),
            'company_name': log.get('company_name'),
            'email': log.get('email'),
            'created_at': fecha,
            'local': _a_local(fecha),
            'plan': plan,
            'tipo': tipo,
            'monto': _extraer_monto(detalle, plan),
        }
        pagos.append(pago)
        estado['ultimo'] = pago
        if sid:
            estado['sesiones'].add(sid)
    return pagos


@dashboard_bp.route('/dashboard')
@admin_required
def index():
    admin_name = session.get('username', 'Admin_Desconocido')
    admin_id = session.get('user_id', 'N/A')

    nombres_meses = ["Ene", "Feb", "Mar", "Abr", "May", "Jun", "Jul", "Ago", "Sep", "Oct", "Nov", "Dic"]
    mes_sel = request.args.get('mes', "")
    anio_sel = request.args.get('anio', "")
    if not (mes_sel.isdigit() and 1 <= int(mes_sel) <= 12):
        mes_sel = ""
    else:
        mes_sel = f"{int(mes_sel):02d}"
    if not (anio_sel.isdigit() and len(anio_sel) == 4):
        anio_sel = ""

    ahora = now_utc()
    hoy_local = _a_local(ahora)

    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)

    try:
        periodo_label = "Histórico total"
        if mes_sel and anio_sel:
            periodo_label = f"{nombres_meses[int(mes_sel) - 1]} {anio_sel}"
        elif mes_sel:
            periodo_label = f"{nombres_meses[int(mes_sel) - 1]} - todos los años"
        elif anio_sel:
            periodo_label = f"Año {anio_sel}"

        # ------------------------------------------------------------------
        # 1. Foto actual de la base de clientes (no depende del periodo)
        # ------------------------------------------------------------------
        cursor.execute(
            f"""
            WITH c AS (
                SELECT
                    LOWER(COALESCE(plan_type, 'free')) AS plan,
                    LOWER(COALESCE(estado_suscripcion, '')) AS estado,
                    subscription_end,
                    stripe_subscription_id,
                    (subscription_end >= %(ahora)s
                     AND LOWER(COALESCE(estado_suscripcion, '')) NOT IN {ESTADOS_NO_ACTIVOS_SQL}) AS con_acceso
                FROM usuarios
                WHERE {CLIENTE_COTIZADOR_SQL}
            )
            SELECT
                COUNT(*) AS total,
                COUNT(*) FILTER (WHERE con_acceso) AS con_acceso,
                COUNT(*) FILTER (WHERE con_acceso AND plan = 'mensual' AND estado IN ('activo', 'activa')) AS mensual,
                COUNT(*) FILTER (WHERE con_acceso AND plan = 'anual' AND estado IN ('activo', 'activa')) AS anual,
                COUNT(*) FILTER (WHERE con_acceso AND plan IN ('mensual', 'anual') AND estado IN ('activo', 'activa')
                                 AND stripe_subscription_id IS NULL) AS pago_manual,
                COUNT(*) FILTER (WHERE con_acceso AND plan = 'cortesia') AS cortesia,
                COUNT(*) FILTER (WHERE con_acceso AND estado = 'trial' AND plan NOT IN ('mensual', 'anual', 'cortesia')) AS trial,
                COUNT(*) FILTER (WHERE con_acceso AND subscription_end < %(semana)s) AS vencen_7d,
                COUNT(*) FILTER (WHERE con_acceso AND subscription_end < %(semana)s
                                 AND plan IN ('mensual', 'anual')) AS vencen_7d_pago
            FROM c
            """,
            {'ahora': ahora, 'semana': ahora + timedelta(days=7)}
        )
        foto = cursor.fetchone()
        total_usuarios = foto['total'] or 0
        activos = foto['con_acceso'] or 0
        vencidos = max(total_usuarios - activos, 0)
        proximos_a_vencer = foto['vencen_7d'] or 0

        planes_dict = {
            'mensual': foto['mensual'] or 0,
            'anual': foto['anual'] or 0,
            'cortesia': foto['cortesia'] or 0,
            'trial': foto['trial'] or 0,
        }
        planes_dict['otros'] = max(activos - sum(planes_dict.values()), 0)
        planes_dict['free'] = planes_dict['cortesia'] + planes_dict['trial'] + planes_dict['otros']
        mrr_total = planes_dict['mensual'] * PRECIO_MENSUAL + planes_dict['anual'] * (PRECIO_ANUAL / 12)

        # Pagos fallidos recientes de clientes que hoy no tienen acceso
        cursor.execute(
            f"""
            SELECT COUNT(DISTINCT l.user_id) AS total
            FROM logs_actividad l
            JOIN usuarios u ON u.id = l.user_id
            WHERE l.modulo = 'Pagos' AND l.accion = 'Fallo de Pago'
              AND l.created_at >= %s
              AND u.role = 0 AND COALESCE(u.active_module, 'cotizador') = 'cotizador'
              AND NOT (u.subscription_end >= %s
                       AND LOWER(COALESCE(u.estado_suscripcion, '')) NOT IN {ESTADOS_NO_ACTIVOS_SQL})
            """,
            (ahora - timedelta(days=30), ahora)
        )
        pagos_fallidos_30d = cursor.fetchone()['total'] or 0

        # ------------------------------------------------------------------
        # 2. Cobros reales reconstruidos desde los logs (historia completa)
        # ------------------------------------------------------------------
        cursor.execute(
            f"""
            SELECT l.user_id, l.accion, l.detalle, l.created_at,
                   u.username, u.email, u.company_name, u.plan_type
            FROM logs_actividad l
            JOIN usuarios u ON u.id = l.user_id
            WHERE {PAGO_EXITOSO_SQL}
              AND u.role = 0
              AND COALESCE(u.active_module, 'cotizador') = 'cotizador'
            ORDER BY l.user_id, l.created_at
            """
        )
        pagos = _reconstruir_pagos(cursor.fetchall())
        pagos_periodo = [p for p in pagos if _en_periodo(p['local'], mes_sel, anio_sel)]
        nuevos_pro = sum(1 for p in pagos_periodo if p['tipo'] == 'nuevo')
        reactivaciones = sum(1 for p in pagos_periodo if p['tipo'] == 'reactivacion')
        renovaciones = sum(1 for p in pagos_periodo if p['tipo'] == 'renovacion')
        ingresos_brutos = round(sum(p['monto'] for p in pagos_periodo), 2)

        primer_pago, ultimo_pago = {}, {}
        for p in pagos:
            primer_pago.setdefault(p['user_id'], p['created_at'])
            ultimo_pago[p['user_id']] = p['created_at']

        # ------------------------------------------------------------------
        # 3. Bajas: eventos de cancelación de Stripe (el estado actual se
        #    sobrescribe con "Pago Fallido" o con una nueva suscripción)
        # ------------------------------------------------------------------
        cursor.execute(
            """
            SELECT DISTINCT ON (l.user_id, (l.created_at AT TIME ZONE %s)::date)
                   l.user_id, l.created_at, u.username, u.email, u.company_name,
                   u.plan_type, u.estado_suscripcion, u.subscription_end
            FROM logs_actividad l
            JOIN usuarios u ON u.id = l.user_id
            WHERE l.modulo = 'Pagos' AND l.accion = 'Suscripción Finalizada'
              AND u.role = 0 AND COALESCE(u.active_module, 'cotizador') = 'cotizador'
            ORDER BY l.user_id, (l.created_at AT TIME ZONE %s)::date, l.created_at
            """,
            (TZ_LOCAL, TZ_LOCAL)
        )
        bajas = []
        for b in cursor.fetchall():
            fecha = b['created_at']
            regreso = ultimo_pago.get(b['user_id']) is not None and ultimo_pago[b['user_id']] > fecha
            bajas.append({**b, 'local': _a_local(fecha), 'fecha_cancelacion': fecha, 'regreso': regreso})
        bajas.sort(key=lambda b: b['created_at'], reverse=True)
        bajas_periodo = [b for b in bajas if _en_periodo(b['local'], mes_sel, anio_sel)]
        churn_total = len(bajas_periodo)
        churn_reciente = bajas_periodo[:10]

        # ------------------------------------------------------------------
        # 4. Suscripciones de pago vigentes
        # ------------------------------------------------------------------
        cursor.execute(
            f"""
            SELECT id, username, email, company_name,
                   LOWER(COALESCE(plan_type, 'free')) AS plan_type,
                   estado_suscripcion, subscription_end, created_at,
                   stripe_subscription_id
            FROM usuarios
            WHERE LOWER(COALESCE(estado_suscripcion, '')) IN ('activo', 'activa')
              AND {CLIENTE_COTIZADOR_SQL}
              AND subscription_end >= %s
              AND LOWER(COALESCE(plan_type, 'free')) IN ('mensual', 'anual')
            ORDER BY subscription_end ASC
            """,
            (ahora,)
        )
        suscripciones_activas = []
        mrr_stripe = 0
        for usuario in cursor.fetchall():
            plan = usuario['plan_type']
            cobro_plan = PRECIOS_PLAN.get(plan, 0)
            aporte_mensual = cobro_plan if plan == 'mensual' else round(cobro_plan / 12, 2)
            origen = 'Stripe' if usuario['stripe_subscription_id'] else 'Manual'
            if origen == 'Stripe':
                mrr_stripe += aporte_mensual
            suscripciones_activas.append({
                **usuario,
                'cobro_plan': cobro_plan,
                'aporte_mensual': aporte_mensual,
                'origen': origen,
                'fecha_suscripcion_real': _a_local(primer_pago.get(usuario['id']) or usuario['created_at']),
                'ultimo_pago': _a_local(ultimo_pago.get(usuario['id'])),
                'vence_local': _a_local(usuario['subscription_end']),
                'dias_restantes': (usuario['subscription_end'].replace(tzinfo=timezone.utc) - ahora).days
                                  if usuario['subscription_end'] else None,
            })
        mrr_manual = round(mrr_total - mrr_stripe, 2)

        # ------------------------------------------------------------------
        # 5. Registros en el periodo
        # ------------------------------------------------------------------
        created_local = _local_ts('created_at')
        periodo_clauses, periodo_params = _period_filter(created_local, mes_sel, anio_sel)
        where_periodo = (" AND " + " AND ".join(periodo_clauses)) if periodo_clauses else ""

        cursor.execute(
            f"""
            SELECT id, username, email, company_name, created_at, plan_type,
                   estado_suscripcion, subscription_end
            FROM usuarios
            WHERE {CLIENTE_COTIZADOR_SQL} {where_periodo}
            ORDER BY created_at DESC
            LIMIT 10
            """,
            periodo_params
        )
        nuevos_usuarios = cursor.fetchall()
        cursor.execute(
            f"SELECT COUNT(id) AS total FROM usuarios WHERE {CLIENTE_COTIZADOR_SQL} {where_periodo}",
            periodo_params
        )
        nuevos_usuarios_total = cursor.fetchone()['total'] or 0

        # ------------------------------------------------------------------
        # 6. Uso: top usuarios y segmentos por cotizaciones del periodo
        # ------------------------------------------------------------------
        venta_clauses, venta_params = _period_filter(_local_tstz('v.fecha'), mes_sel, anio_sel)
        join_venta = ("AND " + " AND ".join(venta_clauses)) if venta_clauses else ""

        cursor.execute(
            f"""
            SELECT u.username, u.company_name, u.subscription_end,
                   (u.subscription_end >= %s
                    AND LOWER(COALESCE(u.estado_suscripcion, '')) NOT IN {ESTADOS_NO_ACTIVOS_SQL}) AS suscripcion_activa,
                   COUNT(v.id) AS total_cotizaciones
            FROM usuarios u
            JOIN ventas v ON u.id = v.user_id {join_venta}
            WHERE u.role = 0 AND COALESCE(u.active_module, 'cotizador') = 'cotizador'
            GROUP BY u.id
            ORDER BY total_cotizaciones DESC
            LIMIT 5
            """,
            [ahora] + venta_params
        )
        top_leales = cursor.fetchall()

        cursor.execute(
            f"""
            SELECT
                COUNT(*) FILTER (WHERE n <= 2) AS sin_uso,
                COUNT(*) FILTER (WHERE n BETWEEN 3 AND 14) AS adopcion,
                COUNT(*) FILTER (WHERE n >= 15) AS power
            FROM (
                SELECT COUNT(v.id) AS n
                FROM usuarios u
                LEFT JOIN ventas v ON u.id = v.user_id {join_venta}
                WHERE u.role = 0 AND COALESCE(u.active_module, 'cotizador') = 'cotizador'
                GROUP BY u.id
            ) t
            """,
            venta_params
        )
        seg = cursor.fetchone()
        segmentos = {
            "Sin uso (0-2)": seg['sin_uso'] or 0,
            "En adopción (3-14)": seg['adopcion'] or 0,
            "Power users (15+)": seg['power'] or 0,
        }

        # ------------------------------------------------------------------
        # 7. Últimos 12 meses (hora local), 2 consultas en vez de 60
        # ------------------------------------------------------------------
        meses = []
        y, m = hoy_local.year, hoy_local.month
        for _ in range(12):
            meses.append((y, m))
            m -= 1
            if m == 0:
                y, m = y - 1, 12
        meses.reverse()
        inicio_rango = f"{meses[0][0]}-{meses[0][1]:02d}-01"

        cursor.execute(
            f"""
            SELECT EXTRACT(YEAR FROM {created_local})::int AS y,
                   EXTRACT(MONTH FROM {created_local})::int AS m,
                   COUNT(*) AS total
            FROM usuarios
            WHERE {CLIENTE_COTIZADOR_SQL} AND {created_local} >= %s::date
            GROUP BY 1, 2
            """,
            (inicio_rango,)
        )
        registros_mes = {(r['y'], r['m']): r['total'] for r in cursor.fetchall()}

        fecha_local = _local_tstz('v.fecha')
        cursor.execute(
            f"""
            SELECT EXTRACT(YEAR FROM {fecha_local})::int AS y,
                   EXTRACT(MONTH FROM {fecha_local})::int AS m,
                   COUNT(*) AS total
            FROM ventas v
            JOIN usuarios u ON u.id = v.user_id
            WHERE u.role = 0 AND COALESCE(u.active_module, 'cotizador') = 'cotizador'
              AND {fecha_local} >= %s::date
            GROUP BY 1, 2
            """,
            (inicio_rango,)
        )
        cotizaciones_mes = {(r['y'], r['m']): r['total'] for r in cursor.fetchall()}

        meses_labels, usuarios_data, ingresos_data = [], [], []
        comparativa_registros, comparativa_mensual_admin = [], []
        total_mes_anterior = None
        for (y, m) in meses:
            mes_label = f"{nombres_meses[m - 1]} {y}"
            pagos_mes = [p for p in pagos if p['local'].year == y and p['local'].month == m]
            bajas_mes = sum(1 for b in bajas if b['local'].year == y and b['local'].month == m)
            total_mes = registros_mes.get((y, m), 0)
            ingresos_mes = round(sum(p['monto'] for p in pagos_mes), 2)

            diferencia = None if total_mes_anterior is None else total_mes - total_mes_anterior
            if total_mes_anterior in (None, 0):
                porcentaje = None if total_mes_anterior is None else (100 if total_mes > 0 else 0)
            else:
                porcentaje = round((diferencia / total_mes_anterior) * 100, 1)
            total_mes_anterior = total_mes

            fila = {
                'mes': mes_label,
                'periodo': f"{y}-{m:02d}",
                'registros': total_mes,
                'total': total_mes,
                'diferencia': diferencia,
                'porcentaje': porcentaje,
                'nuevos_pro': sum(1 for p in pagos_mes if p['tipo'] == 'nuevo'),
                'reactivaciones': sum(1 for p in pagos_mes if p['tipo'] == 'reactivacion'),
                'renovaciones': sum(1 for p in pagos_mes if p['tipo'] == 'renovacion'),
                'bajas': bajas_mes,
                'ingresos': ingresos_mes,
                'cotizaciones': cotizaciones_mes.get((y, m), 0),
                'es_actual': (y, m) == (hoy_local.year, hoy_local.month),
            }
            meses_labels.append(mes_label)
            usuarios_data.append(total_mes)
            ingresos_data.append(ingresos_mes)
            comparativa_registros.append(fila)
            comparativa_mensual_admin.append({k: v for k, v in fila.items() if k not in ('total', 'es_actual')})

        # ------------------------------------------------------------------
        # 8. Contexto para el analista IA (mismas cifras que se muestran)
        # ------------------------------------------------------------------
        def _fmt(dt):
            return dt.strftime('%Y-%m-%d') if dt else None

        admin_dashboard_context = {
            'periodo': periodo_label,
            'notas': [
                'Cobros reconstruidos desde logs de Stripe deduplicados; montos a precio de lista (no incluye cupones).',
                'MRR = suscripciones de pago vigentes hoy (mensual + anual/12).',
                'Bajas = cancelaciones recibidas de Stripe; "regreso" indica que volvió a pagar después.',
            ],
            'metricas': {
                'total_clientes': total_usuarios,
                'con_acceso': activos,
                'sin_acceso': vencidos,
                'vencen_7_dias': proximos_a_vencer,
                'pagos_fallidos_30d_sin_recuperar': pagos_fallidos_30d,
                'mrr_estimado': round(mrr_total, 2),
                'mrr_stripe': round(mrr_stripe, 2),
                'mrr_manual': mrr_manual,
                'ingresos_del_periodo': ingresos_brutos,
                'nuevos_pro': nuevos_pro,
                'reactivaciones': reactivaciones,
                'renovaciones': renovaciones,
                'bajas': churn_total,
                'nuevos_registros': nuevos_usuarios_total,
            },
            'planes_con_acceso': planes_dict,
            'segmentos_uso': segmentos,
            'ultimos_12_meses': comparativa_mensual_admin,
            'usuarios_mas_activos': [
                {
                    'empresa': row.get('company_name') or row.get('username'),
                    'cotizaciones': int(row.get('total_cotizaciones') or 0),
                    'suscripcion_activa': bool(row.get('suscripcion_activa')),
                }
                for row in top_leales
            ],
            'suscripciones_activas': [
                {
                    'empresa': row.get('company_name') or row.get('username'),
                    'plan': row.get('plan_type'),
                    'origen': row['origen'],
                    'aporte_mensual': float(row.get('aporte_mensual') or 0),
                    'vence': _fmt(row['vence_local']),
                }
                for row in suscripciones_activas[:20]
            ],
            'bajas_recientes': [
                {
                    'empresa': row.get('company_name') or row.get('username'),
                    'plan': row.get('plan_type'),
                    'fecha': _fmt(row['local']),
                    'regreso': row['regreso'],
                }
                for row in churn_reciente
            ],
        }

        anio_actual = hoy_local.year
        return render_template(
            'dashboard/index.html',
            total_usuarios=total_usuarios,
            activos=activos,
            vencidos=vencidos,
            proximos_a_vencer=proximos_a_vencer,
            vencen_7d_pago=foto['vencen_7d_pago'] or 0,
            pagos_fallidos_30d=pagos_fallidos_30d,
            ahora_actual=ahora,
            top_leales=top_leales,
            meses_labels=meses_labels,
            usuarios_data=usuarios_data,
            ingresos_data=ingresos_data,
            comparativa_registros=comparativa_registros,
            seg_labels=list(segmentos.keys()),
            seg_data=list(segmentos.values()),
            mes_sel=mes_sel,
            anio_sel=anio_sel,
            periodo_label=periodo_label,
            lista_meses=[(f"{i:02d}", nombres_meses[i - 1]) for i in range(1, 13)],
            lista_anios=list(range(2025, anio_actual + 2)),
            mrr_total=round(mrr_total, 2),
            mrr_stripe=round(mrr_stripe, 2),
            mrr_manual=mrr_manual,
            ingresos_brutos=ingresos_brutos,
            planes_dict=planes_dict,
            pago_manual=foto['pago_manual'] or 0,
            suscripciones_activas=suscripciones_activas,
            churn_total=churn_total,
            churn_reciente=churn_reciente,
            nuevos_pro=nuevos_pro,
            reactivaciones=reactivaciones,
            renovaciones=renovaciones,
            pagos_total=len(pagos_periodo),
            nuevos_usuarios=nuevos_usuarios,
            nuevos_usuarios_total=nuevos_usuarios_total,
            precios_plan={'mensual': PRECIO_MENSUAL, 'anual': PRECIO_ANUAL},
            admin_dashboard_context=admin_dashboard_context,
            a_local=_a_local,
        )

    except Exception as e:
        current_app.logger.error(
            f"DASHBOARD_ERROR: Admin '{admin_name}' (ID: {admin_id}) fallo al cargar metricas globales - {e}"
        )
        return f"Error en Dashboard: {e}", 500
    finally:
        cursor.close()
        conn.close()
