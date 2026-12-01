"""
Perfil, contraseña y logo del negocio para la app (como Configuración → Perfil, Seguridad y Mi Negocio en la web).
Diferencias a propósito con la web: cambiar correo o contraseña pide la contraseña actual,
y al cambiar la contraseña se cierran las demás sesiones de la app.
"""
import re
import uuid

from werkzeug.security import check_password_hash, generate_password_hash

from utils.email_validators import is_disposable_email


class PerfilError(Exception):
    def __init__(self, mensaje, status=400):
        super().__init__(mensaje)
        self.mensaje = mensaje
        self.status = status


LOGO_TIPOS = {'image/png': 'png', 'image/jpeg': 'jpg', 'image/webp': 'webp'}
LOGO_MAX_BYTES = 5 * 1024 * 1024
PAISES = {'MX', 'US', 'CA', 'CO', 'AR', 'CL', 'PE', 'ES', 'GT', 'EC', 'VE', 'CR', 'DO', 'BO', 'UY', 'PY', 'PA', 'HN', 'SV', 'NI'}


def _log(cursor, uid, accion, modulo):
    cursor.execute("INSERT INTO logs_actividad (user_id, accion, modulo) VALUES (%s, %s, %s)", (uid, accion, modulo))


def leer(cursor, uid):
    cursor.execute("SELECT username, email, telefono, country_code FROM usuarios WHERE id = %s", (uid,))
    u = cursor.fetchone()
    if not u:
        raise PerfilError('Cuenta no encontrada.', 404)
    return {'username': u['username'] or '', 'email': u['email'] or '',
            'telefono': u['telefono'] or '', 'country_code': u['country_code'] or 'MX'}


def _password_ok(cursor, uid, password):
    cursor.execute("SELECT password FROM usuarios WHERE id = %s", (uid,))
    fila = cursor.fetchone()
    return bool(fila and password and fila['password'] and check_password_hash(fila['password'], password))


def actualizar(cursor, uid, datos):
    if not isinstance(datos, dict):
        raise PerfilError('Datos inválidos.')
    actual = leer(cursor, uid)

    username = (datos.get('username', actual['username']) or '').strip()[:50]
    email = (datos.get('email', actual['email']) or '').strip().lower()[:150]
    telefono = re.sub(r'\D', '', str(datos.get('telefono', actual['telefono']) or ''))[:15]
    pais = (datos.get('country_code', actual['country_code']) or 'MX').strip().upper()[:2]

    if len(username) < 3:
        raise PerfilError('El nombre de usuario debe tener al menos 3 letras.')
    if not re.match(r"[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        raise PerfilError('Escribe un correo válido.')
    if telefono and len(telefono) < 10:
        raise PerfilError('El teléfono debe tener al menos 10 dígitos.')
    if pais not in PAISES:
        pais = 'MX'

    cambia_correo = email != (actual['email'] or '').lower()
    if cambia_correo:
        if is_disposable_email(email):
            raise PerfilError('Usa un correo electrónico real y válido.')
        if not _password_ok(cursor, uid, datos.get('password_actual')):
            raise PerfilError('Para cambiar tu correo escribe tu contraseña actual.', 403)
        cursor.execute("SELECT 1 FROM usuarios WHERE LOWER(email) = %s AND id != %s", (email, uid))
        if cursor.fetchone():
            raise PerfilError('Ese correo ya está en uso.', 409)
    if username.lower() != (actual['username'] or '').lower():
        cursor.execute("SELECT 1 FROM usuarios WHERE LOWER(username) = %s AND id != %s", (username.lower(), uid))
        if cursor.fetchone():
            raise PerfilError('Ese nombre de usuario ya está en uso.', 409)

    cursor.execute("UPDATE usuarios SET username=%s, email=%s, telefono=%s, country_code=%s WHERE id=%s",
                   (username, email, telefono, pais, uid))
    _log(cursor, uid, "Actualizó su información de perfil (app)", "Configuración")
    return leer(cursor, uid)


def cambiar_password(cursor, uid, datos, token_actual_id=None):
    datos = datos if isinstance(datos, dict) else {}
    nueva = datos.get('nueva') or ''
    if not _password_ok(cursor, uid, datos.get('actual')):
        raise PerfilError('Tu contraseña actual no es correcta.', 403)
    if len(nueva) < 6:
        raise PerfilError('La contraseña nueva debe tener al menos 6 caracteres.')
    if len(nueva) > 128:
        raise PerfilError('La contraseña es demasiado larga.')
    cursor.execute("UPDATE usuarios SET password=%s WHERE id=%s", (generate_password_hash(nueva), uid))
    # Cierra las demás sesiones de la app; esta sigue abierta
    if token_actual_id:
        cursor.execute("DELETE FROM api_tokens WHERE user_id = %s AND id != %s", (uid, token_actual_id))
    _log(cursor, uid, "Cambió su contraseña de acceso (app)", "Seguridad")
    return {'ok': True, 'mensaje': 'Contraseña actualizada.'}


# ----------------------------------------------------------------------------- Logo

def _r2():
    """Mismo bucket y cliente que la web (routes/configuracion_bp)."""
    from routes import configuracion_bp as cfg
    return cfg.s3_client, cfg.BUCKET_NAME, cfg.PUBLIC_URL


def _borrar_de_r2(url):
    s3, bucket, publica = _r2()
    if url and publica and url.startswith(publica):
        try:
            s3.delete_object(Bucket=bucket, Key=url.replace(f"{publica}/", ""))
        except Exception:
            pass


def _logo_actual(cursor, uid):
    cursor.execute("SELECT logo_empresa FROM configuracion WHERE user_id = %s", (uid,))
    fila = cursor.fetchone()
    return (fila or {}).get('logo_empresa') or None


def subir_logo(cursor, uid, archivo):
    if archivo is None or not getattr(archivo, 'filename', ''):
        raise PerfilError('Elige una imagen.')
    tipo = (archivo.mimetype or '').lower()
    if tipo not in LOGO_TIPOS:
        raise PerfilError('El logo debe ser PNG, JPG o WEBP.')
    datos = archivo.read(LOGO_MAX_BYTES + 1)
    if len(datos) > LOGO_MAX_BYTES:
        raise PerfilError('El logo pesa más de 5 MB.')
    if not datos:
        raise PerfilError('La imagen está vacía.')

    import io
    s3, bucket, publica = _r2()
    llave = f"logos/{uid}/{uuid.uuid4().hex}_logo.{LOGO_TIPOS[tipo]}"
    try:
        s3.upload_fileobj(io.BytesIO(datos), bucket, llave, ExtraArgs={'ContentType': tipo})
    except Exception:
        raise PerfilError('No se pudo subir el logo. Intenta de nuevo.', 502)

    anterior = _logo_actual(cursor, uid)
    url = f"{publica}/{llave}"
    cursor.execute("SELECT id FROM configuracion WHERE user_id = %s", (uid,))
    if not cursor.fetchone():
        cursor.execute("INSERT INTO configuracion (user_id) VALUES (%s)", (uid,))
    cursor.execute("UPDATE configuracion SET logo_empresa = %s WHERE user_id = %s", (url, uid))
    _log(cursor, uid, "Subió el logo de su negocio (app)", "Configuración")
    _borrar_de_r2(anterior)
    return {'logo_url': url}


def quitar_logo(cursor, uid, icono=None):
    """Vuelve al emoji, como elegir "Emoji" en la web."""
    anterior = _logo_actual(cursor, uid)
    sets, vals = ["logo_empresa = ''"], []
    if icono:
        icono = str(icono).strip()[:8]
        if icono:
            sets.append("icono_empresa = %s")
            vals.append(icono)
    cursor.execute(f"UPDATE configuracion SET {', '.join(sets)} WHERE user_id = %s", vals + [uid])
    _log(cursor, uid, "Cambió el logo por emoji (app)", "Configuración")
    _borrar_de_r2(anterior)
    return {'logo_url': None}
