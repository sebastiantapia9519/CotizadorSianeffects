"""
Borrado permanente de cuentas de usuario.

Un solo lugar para "eliminar una cuenta y todos sus datos", usado por:
  - El usuario desde Configuración (eliminar mi cuenta).
  - El superadmin desde el panel de administración.
  - (A futuro) la app de iOS vía API.

Los jobs automáticos de app.py (inactividad 12 meses / no verificados 24 h)
NO usan este servicio y siguen funcionando igual que antes.
"""

import logging

import stripe

from services.cloudflare_service import delete_from_cloudflare

# Estados de Stripe que todavía pueden generar cobros
_SUB_ESTADOS_VIVOS = {'active', 'trialing', 'past_due', 'unpaid', 'incomplete'}


class StripeCancelError(Exception):
    """No se pudo confirmar la cancelación en Stripe: NO se debe borrar la cuenta."""


def cancelar_suscripciones_stripe(stripe_customer_id, stripe_subscription_id=None):
    """
    Cancela de inmediato toda suscripción viva del cliente en Stripe.
    Se conserva el Customer (y sus facturas) por temas fiscales.

    Lanza StripeCancelError si Stripe falla, para no borrar una cuenta
    que podría seguir cobrándose.
    """
    if not stripe_customer_id and not stripe_subscription_id:
        return []

    canceladas = []
    try:
        ids = set()
        if stripe_customer_id:
            subs = stripe.Subscription.list(customer=stripe_customer_id, status='all', limit=100)
            for sub in subs.auto_paging_iter():
                if sub['status'] in _SUB_ESTADOS_VIVOS:
                    ids.add(sub['id'])
        elif stripe_subscription_id:
            ids.add(stripe_subscription_id)

        for sub_id in ids:
            try:
                stripe.Subscription.cancel(sub_id)
                canceladas.append(sub_id)
            except Exception as e:
                # Ya no existe / ya cancelada: no hay nada que cobrar
                if getattr(e, 'http_status', None) == 404 or getattr(e, 'code', None) == 'resource_missing':
                    continue
                raise
    except Exception as e:
        # El customer ya no existe en Stripe: no hay nada que cobrar
        if getattr(e, 'http_status', None) == 404 or getattr(e, 'code', None) == 'resource_missing':
            return canceladas
        logging.error(f"ACCOUNT_DELETE_STRIPE_ERROR customer={stripe_customer_id}: {e}")
        raise StripeCancelError(str(e)) from e

    return canceladas


def _urls_r2_del_usuario(cursor, user_id):
    urls = []
    cursor.execute('SELECT logo_empresa FROM configuracion WHERE user_id = %s', (user_id,))
    urls += [r['logo_empresa'] for r in cursor.fetchall()]

    cursor.execute('SELECT logo_url FROM nails_businesses WHERE user_id = %s', (user_id,))
    urls += [r['logo_url'] for r in cursor.fetchall()]

    cursor.execute(
        'SELECT image_url FROM nails_gallery WHERE business_id IN '
        '(SELECT id FROM nails_businesses WHERE user_id = %s)', (user_id,)
    )
    urls += [r['image_url'] for r in cursor.fetchall()]

    cursor.execute(
        'SELECT image_url FROM nails_services WHERE business_id IN '
        '(SELECT id FROM nails_businesses WHERE user_id = %s)', (user_id,)
    )
    urls += [r['image_url'] for r in cursor.fetchall()]

    return [u for u in urls if u and u.startswith('http')]


def borrar_datos_usuario(cursor, user_id):
    """
    Borra al usuario y todos sus datos dentro de la transacción del cursor.
    NO hace commit. Devuelve la lista de URLs de R2 que hay que borrar
    DESPUÉS del commit (para no perder archivos si la BD hace rollback).
    """
    urls_r2 = _urls_r2_del_usuario(cursor, user_id)

    # Cotizador (tablas sin FK en cascada hacia usuarios)
    cursor.execute('DELETE FROM venta_detalles WHERE venta_id IN (SELECT id FROM ventas WHERE user_id = %s)', (user_id,))
    cursor.execute('DELETE FROM ventas WHERE user_id = %s', (user_id,))
    cursor.execute('DELETE FROM clientes WHERE user_id = %s', (user_id,))
    cursor.execute('DELETE FROM movimientos_inventario WHERE user_id = %s', (user_id,))
    cursor.execute('DELETE FROM producto_detalles WHERE producto_id IN (SELECT id FROM productos WHERE user_id = %s)', (user_id,))
    cursor.execute('DELETE FROM producto_maquinaria WHERE producto_id IN (SELECT id FROM productos WHERE user_id = %s)', (user_id,))
    cursor.execute('DELETE FROM productos WHERE user_id = %s', (user_id,))
    cursor.execute('DELETE FROM materiales WHERE user_id = %s', (user_id,))
    cursor.execute('DELETE FROM maquinaria WHERE user_id = %s', (user_id,))
    cursor.execute('DELETE FROM shipping_rates WHERE zone_id IN (SELECT id FROM shipping_zones WHERE user_id = %s)', (user_id,))
    cursor.execute('DELETE FROM shipping_zones WHERE user_id = %s', (user_id,))
    cursor.execute('DELETE FROM shipping_configs WHERE user_id = %s', (user_id,))
    cursor.execute('DELETE FROM tutoriales_estado WHERE user_id = %s', (user_id,))
    cursor.execute('DELETE FROM configuracion WHERE user_id = %s', (user_id,))

    # Nails: al borrar el negocio, la BD borra en cascada citas, clientes, ventas, etc.
    cursor.execute('DELETE FROM nails_businesses WHERE user_id = %s', (user_id,))

    # El resto (auth_codes, password_resets, logs_actividad, user_modules,
    # gastos_fijos, anuncios_vistos, notificaciones_manuales) se borra en cascada.
    cursor.execute('DELETE FROM usuarios WHERE id = %s', (user_id,))

    return urls_r2


def borrar_archivos_r2(urls):
    for url in urls:
        try:
            delete_from_cloudflare(url)
        except Exception as e:
            logging.warning(f"R2_CLEANUP_WARN: no se pudo borrar {url} → {e}")
