# =============================================================================
# routes/paginas_pago.py — Páginas públicas de pago por transferencia (NFC)
# =============================================================================
# Panel:   /admin/paginas-pago  → crear, editar, activar/desactivar, eliminar
# Pública: /pago/<slug>         → logo, banco, CLABE, titular y botón de copiar
#
# El slug NO se puede editar después de crear la página: es lo que queda
# grabado en la etiqueta NFC. Todo lo demás sí puede cambiar.
#
# Los POST llevan token CSRF: quien cambie una CLABE desvía los pagos.
# =============================================================================

import re
import secrets
import unicodedata
from functools import wraps

import psycopg2
from flask import (
    Blueprint, abort, current_app, flash, make_response, redirect,
    render_template, request, session, url_for
)
from PIL import Image

from db import get_db_connection as get_db
from helpers import admin_required
from services.cloudflare_service import delete_from_cloudflare, upload_to_cloudflare

paginas_pago_bp = Blueprint('paginas_pago', __name__)

CSRF_KEY = '_pagos_csrf'
FORMATOS_LOGO = {'PNG', 'JPEG', 'WEBP'}
MAX_LOGO_BYTES = 8 * 1024 * 1024

COLORES_DEFAULT = {
    'color_fondo_1': '#14b8c8',
    'color_fondo_2': '#053f8f',
    'color_tarjeta': '#24388a',
    'color_boton': '#56e0ec',
}
LIMITES_TEXTO = {'nombre': 120, 'banco': 80, 'titular': 120, 'mensaje': 200}

_tabla_lista = False


# =============================================================================
# UTILIDADES
# =============================================================================

def _asegurar_tabla(conn, cursor):
    """Crea la tabla la primera vez (no hace falta correr migraciones a mano)."""
    global _tabla_lista
    if _tabla_lista:
        return
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS paginas_pago (
            id SERIAL PRIMARY KEY,
            slug TEXT NOT NULL UNIQUE,
            nombre TEXT NOT NULL,
            logo_url TEXT,
            banco TEXT NOT NULL,
            clabe CHAR(18) NOT NULL,
            titular TEXT NOT NULL,
            mensaje TEXT NOT NULL DEFAULT '',
            color_fondo_1 TEXT NOT NULL,
            color_fondo_2 TEXT NOT NULL,
            color_tarjeta TEXT NOT NULL,
            color_boton TEXT NOT NULL,
            activa BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)
    conn.commit()
    _tabla_lista = True


def slugify(texto):
    """'Inchee Cevich' → 'inchee-cevich'"""
    texto = unicodedata.normalize('NFKD', texto or '').encode('ascii', 'ignore').decode()
    return re.sub(r'[^a-z0-9]+', '-', texto.lower()).strip('-')[:60].strip('-')


def clabe_valida(clabe):
    """18 dígitos y dígito verificador correcto (pesos 3, 7, 1)."""
    if not re.fullmatch(r'[0-9]{18}', clabe or ''):
        return False
    suma = sum(int(d) * p % 10 for d, p in zip(clabe[:17], (3, 7, 1) * 6))
    return (10 - suma % 10) % 10 == int(clabe[17])


def color_texto(fondo):
    """Texto claro u oscuro, el que más contraste con el fondo (WCAG)."""
    def lineal(c):
        c /= 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (lineal(int(fondo[i:i + 2], 16)) for i in (1, 3, 5))
    return '#0b1a3d' if 0.2126 * r + 0.7152 * g + 0.0722 * b > 0.2 else '#ffffff'


def url_publica(slug):
    """Enlace para grabar en la etiqueta. Railway termina el HTTPS en su proxy,
    así que fuera de local se fuerza https."""
    local = request.host.split(':')[0] in ('localhost', '127.0.0.1')
    return url_for('paginas_pago.publica', slug=slug, _external=True,
                   _scheme='http' if local else 'https')


def _csrf_token():
    if CSRF_KEY not in session:
        session[CSRF_KEY] = secrets.token_urlsafe(32)
    return session[CSRF_KEY]


def csrf_requerido(f):
    @wraps(f)
    def decorada(*args, **kwargs):
        if request.method == 'POST':
            esperado = session.get(CSRF_KEY, '')
            recibido = request.form.get('csrf_token', '')
            if not esperado or not secrets.compare_digest(esperado.encode(), recibido.encode()):
                flash('La sesión del formulario expiró. Intenta de nuevo.', 'warning')
                return redirect(url_for('paginas_pago.lista'))
        return f(*args, **kwargs)
    return decorada


def _leer_formulario():
    """Devuelve (datos, errores)."""
    datos = {c: request.form.get(c, '').strip() for c in LIMITES_TEXTO}
    datos['clabe'] = re.sub(r'[\s-]', '', request.form.get('clabe', ''))
    errores = []

    for campo, etiqueta in (('nombre', 'el nombre del negocio'), ('banco', 'el banco'),
                            ('titular', 'el titular de la cuenta')):
        if not datos[campo]:
            errores.append(f'Falta {etiqueta}.')
    for campo, limite in LIMITES_TEXTO.items():
        if len(datos[campo]) > limite:
            errores.append(f'El campo {campo} admite hasta {limite} caracteres.')

    if not re.fullmatch(r'[0-9]{18}', datos['clabe']):
        errores.append('La CLABE debe tener 18 dígitos.')
    elif not clabe_valida(datos['clabe']):
        errores.append('La CLABE no es válida: revisa que no haya un número equivocado.')

    for campo, default in COLORES_DEFAULT.items():
        color = request.form.get(campo, '').strip()
        datos[campo] = color if re.fullmatch(r'#[0-9a-fA-F]{6}', color) else default
    return datos, errores


def _validar_logo(archivo):
    """Devuelve un mensaje de error, o None si el logo es una imagen aceptada."""
    archivo.seek(0, 2)
    tamano = archivo.tell()
    archivo.seek(0)
    if tamano > MAX_LOGO_BYTES:
        return 'El logo pesa más de 8 MB.'
    try:
        with Image.open(archivo.stream) as img:
            formato = img.format
            img.load()
    except Exception:
        formato = None
    archivo.seek(0)
    if formato not in FORMATOS_LOGO or not (archivo.content_type or '').startswith('image/'):
        return 'El logo debe ser una imagen PNG, JPG o WebP.'
    return None


def _buscar(cursor, pagina_id):
    cursor.execute("SELECT * FROM paginas_pago WHERE id = %s", (pagina_id,))
    pagina = cursor.fetchone()
    if not pagina:
        abort(404)
    return dict(pagina)


def _log(accion, pagina_id, detalle=''):
    current_app.logger.info(
        f"PAGINA_PAGO_{accion}: admin {session.get('username')} (ID: {session.get('user_id')}) "
        f"página {pagina_id} {detalle}"
    )


# =============================================================================
# PANEL ADMINISTRADOR
# =============================================================================

@paginas_pago_bp.route('/admin/paginas-pago')
@admin_required
def lista():
    conn = get_db()
    cursor = conn.cursor()
    try:
        _asegurar_tabla(conn, cursor)
        cursor.execute("SELECT * FROM paginas_pago ORDER BY created_at DESC, id DESC")
        paginas = [dict(p, url=url_publica(p['slug'])) for p in cursor.fetchall()]
    finally:
        cursor.close()
        conn.close()
    return render_template('paginas_pago/lista.html', paginas=paginas, csrf_token=_csrf_token())


@paginas_pago_bp.route('/admin/paginas-pago/nueva', methods=['GET', 'POST'])
@paginas_pago_bp.route('/admin/paginas-pago/<int:pagina_id>/editar', methods=['GET', 'POST'])
@admin_required
@csrf_requerido
def formulario(pagina_id=None):
    conn = get_db()
    cursor = conn.cursor()
    try:
        _asegurar_tabla(conn, cursor)
        actual = _buscar(cursor, pagina_id) if pagina_id else None

        def mostrar(pagina, estado=200):
            return render_template(
                'paginas_pago/formulario.html', pagina=pagina, actual=actual,
                url_base=url_publica('x')[:-1], url=url_publica(actual['slug']) if actual else None,
                csrf_token=_csrf_token()
            ), estado

        if request.method == 'GET':
            return mostrar(actual or COLORES_DEFAULT)

        datos, errores = _leer_formulario()
        slug = actual['slug'] if actual else slugify(request.form.get('slug') or datos['nombre'])
        if not slug:
            errores.append('Escribe un enlace con letras o números.')
        elif not actual:
            cursor.execute("SELECT 1 FROM paginas_pago WHERE slug = %s", (slug,))
            if cursor.fetchone():
                errores.append(f'El enlace "{slug}" ya está en uso. Elige otro.')

        logo = request.files.get('logo')
        logo = logo if logo and logo.filename else None
        if logo:
            error_logo = _validar_logo(logo)
            if error_logo:
                errores.append(error_logo)

        def rechazar(mensajes):
            for mensaje in mensajes:
                flash(mensaje, 'danger')
            return mostrar(dict(datos, slug=slug), 400)

        if errores:
            return rechazar(errores)

        logo_anterior = actual['logo_url'] if actual else None
        logo_nuevo = None
        if logo:
            try:
                logo_nuevo = upload_to_cloudflare(logo, folder=f"pagos/{slug}")
            except Exception as e:
                current_app.logger.error(f"PAGINA_PAGO_LOGO_ERROR: {e}")
                return rechazar(['No se pudo subir el logo. No se guardó ningún cambio.'])
        quitar_logo = bool(request.form.get('quitar_logo')) and not logo_nuevo
        datos['logo_url'] = None if quitar_logo else (logo_nuevo or logo_anterior)

        columnas = list(datos)  # nombres fijos definidos en este archivo
        try:
            if actual:
                cursor.execute(
                    f"UPDATE paginas_pago SET {', '.join(f'{c} = %s' for c in columnas)}, "
                    "updated_at = NOW() WHERE id = %s",
                    [datos[c] for c in columnas] + [pagina_id]
                )
            else:
                cursor.execute(
                    f"INSERT INTO paginas_pago (slug, {', '.join(columnas)}) "
                    f"VALUES (%s, {', '.join(['%s'] * len(columnas))}) RETURNING id",
                    [slug] + [datos[c] for c in columnas]
                )
                pagina_id = cursor.fetchone()['id']
            conn.commit()
        except psycopg2.Error as e:
            conn.rollback()
            if logo_nuevo:
                delete_from_cloudflare(logo_nuevo)
            if isinstance(e, psycopg2.errors.UniqueViolation):
                return rechazar([f'El enlace "{slug}" ya está en uso. Elige otro.'])
            current_app.logger.error(f"PAGINA_PAGO_ERROR: {e}")
            return rechazar(['No se pudo guardar la página. Intenta de nuevo.'])

        if actual:
            cambio = ''
            if actual['clabe'] != datos['clabe']:
                cambio = f"CLABE ****{actual['clabe'][-4:]} → ****{datos['clabe'][-4:]}"
            _log('EDITADA', pagina_id, cambio)
        else:
            _log('CREADA', pagina_id, f"CLABE ****{datos['clabe'][-4:]}")
        if logo_anterior and logo_anterior != datos['logo_url']:
            delete_from_cloudflare(logo_anterior)
    finally:
        cursor.close()
        conn.close()

    flash('Página de pago guardada.', 'success')
    return redirect(url_for('paginas_pago.lista'))


@paginas_pago_bp.route('/admin/paginas-pago/<int:pagina_id>/estado', methods=['POST'])
@admin_required
@csrf_requerido
def cambiar_estado(pagina_id):
    activa = request.form.get('activa') == '1'
    conn = get_db()
    cursor = conn.cursor()
    try:
        _asegurar_tabla(conn, cursor)
        _buscar(cursor, pagina_id)
        cursor.execute("UPDATE paginas_pago SET activa = %s, updated_at = NOW() WHERE id = %s",
                       (activa, pagina_id))
        conn.commit()
    finally:
        cursor.close()
        conn.close()
    _log('ACTIVADA' if activa else 'DESACTIVADA', pagina_id)
    flash('Página activada.' if activa else 'Página desactivada: ya no muestra los datos de pago.', 'success')
    return redirect(url_for('paginas_pago.lista'))


@paginas_pago_bp.route('/admin/paginas-pago/<int:pagina_id>/eliminar', methods=['POST'])
@admin_required
@csrf_requerido
def eliminar(pagina_id):
    conn = get_db()
    cursor = conn.cursor()
    try:
        _asegurar_tabla(conn, cursor)
        pagina = _buscar(cursor, pagina_id)
        cursor.execute("DELETE FROM paginas_pago WHERE id = %s", (pagina_id,))
        conn.commit()
    finally:
        cursor.close()
        conn.close()
    if pagina['logo_url']:
        delete_from_cloudflare(pagina['logo_url'])
    _log('ELIMINADA', pagina_id, pagina['slug'])
    flash('Página de pago eliminada.', 'success')
    return redirect(url_for('paginas_pago.lista'))


# =============================================================================
# PÁGINA PÚBLICA (destino de la etiqueta NFC)
# =============================================================================

@paginas_pago_bp.route('/pago/<slug>')
def publica(slug):
    conn = get_db()
    cursor = conn.cursor()
    try:
        _asegurar_tabla(conn, cursor)
        cursor.execute("SELECT * FROM paginas_pago WHERE slug = %s AND activa", (slug.lower(),))
        pagina = cursor.fetchone()
    finally:
        cursor.close()
        conn.close()

    colores = pagina or COLORES_DEFAULT
    respuesta = make_response(render_template(
        'paginas_pago/publica.html', pagina=pagina, colores=colores,
        texto_tarjeta=color_texto(colores['color_tarjeta']),
        texto_boton=color_texto(colores['color_boton'])
    ), 200 if pagina else 404)
    respuesta.headers['X-Robots-Tag'] = 'noindex, nofollow'
    respuesta.headers['X-Frame-Options'] = 'DENY'
    return respuesta
