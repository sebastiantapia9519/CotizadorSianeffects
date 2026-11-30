import os
import json
import uuid
import boto3
from botocore.config import Config
from datetime import timezone
from dateutil import parser
from flask import Blueprint, render_template, request, redirect, url_for, flash, session, current_app, jsonify
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from dotenv import load_dotenv

# Importes de tu ecosistema
from db import get_db_connection as get_db
from helpers import login_required, subscription_required
from utils.datetime_utils import utc_to_local
from utils.tutorial_utils import debe_mostrar_tutorial, obtener_version_tutorial 
from services.shipping_service import resolver_ubicacion
from services.account_service import (
    borrar_datos_usuario, borrar_archivos_r2, cancelar_suscripciones_stripe, StripeCancelError
)

# Carga de variables de entorno
load_dotenv()

config_bp = Blueprint('configuracion', __name__)

# =========================================================
# CONFIGURACIÓN DE CLOUDFLARE R2
# =========================================================
ACCESS_KEY = os.getenv('R2_ACCESS_KEY')
SECRET_KEY = os.getenv('R2_SECRET_KEY')
ENDPOINT_URL = os.getenv('R2_ENDPOINT_URL')
BUCKET_NAME = os.getenv('R2_BUCKET_NAME')
PUBLIC_URL = os.getenv('R2_PUBLIC_URL')

# Cliente Boto3 para R2
s3_client = boto3.client(
    service_name='s3',
    endpoint_url=ENDPOINT_URL,
    aws_access_key_id=ACCESS_KEY,
    aws_secret_access_key=SECRET_KEY,
    region_name='auto',
    config=Config(signature_version='s3v4')
)

ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'svg', 'webp'}

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

# =========================================================
# HELPER LOCAL: FORMATEO DE FECHAS
# =========================================================
def procesar_fila_fechas(fila_db):
    if not fila_db: return None
    item = dict(fila_db)
    campos_fecha = ['fecha', 'fecha_vencimiento', 'created_at']
    
    for campo in campos_fecha:
        valor_original = item.get(campo)
        if valor_original:
            try:
                str_fecha = str(valor_original).replace('T', ' ')[:19]
                dt_utc = parser.parse(str_fecha)
                
                if dt_utc.tzinfo is None:
                    dt_utc = dt_utc.replace(tzinfo=timezone.utc)
                
                dt_local = utc_to_local(dt_utc)
                
                if campo == 'fecha_vencimiento':
                    item[campo] = dt_local.strftime('%d/%m/%Y') 
                else:
                    item[campo] = dt_local.strftime('%d/%m/%Y %H:%M') 
            except Exception as e:
                current_app.logger.warning(f"DATE_FORMAT_WARNING: Fallo procesando {campo} - {e}")
                pass 
    return item


def _clean_onboarding_money(value, default):
    try:
        return float(value or default)
    except (TypeError, ValueError):
        return float(default)


def _clean_onboarding_int(value, default):
    try:
        return int(value or default)
    except (TypeError, ValueError):
        return int(default)


def _user_completed_cotizador_onboarding(cursor, user_id):
    cursor.execute("""
        SELECT 1
        FROM logs_actividad
        WHERE user_id = %s
          AND accion = 'Completó onboarding cotizador'
        LIMIT 1
    """, (user_id,))
    return cursor.fetchone() is not None


@config_bp.route('/cotizador/onboarding', methods=['GET', 'POST'])
@login_required
def cotizador_onboarding():
    uid = session['user_id']
    u_name = session.get('username', 'Anonimo')
    conn = get_db()
    cursor = conn.cursor()

    if request.method == 'POST':
        empresa = (request.form.get('nombre_empresa') or '').strip()
        slogan = (request.form.get('slogan') or '').strip()
        website = (request.form.get('website') or '').strip()
        notas_ticket = (request.form.get('notas_ticket') or '').strip()[:150]
        icono_empresa = request.form.get('icono_empresa') or '🎨'
        tipo_identidad = request.form.get('tipo_identidad', 'emoji')
        logo_url_final = request.form.get('current_logo', '')

        if not empresa:
            flash('Escribe el nombre de tu negocio para continuar.', 'warning')
            cursor.close()
            conn.close()
            return redirect(url_for('configuracion.cotizador_onboarding'))

        try:
            if tipo_identidad == 'logo' and 'logo_file' in request.files:
                file = request.files['logo_file']
                if file and file.filename and allowed_file(file.filename):
                    base_filename = secure_filename(file.filename)
                    unique_filename = f"logos/{uid}/{uuid.uuid4().hex}_{base_filename}"
                    s3_client.upload_fileobj(
                        file,
                        BUCKET_NAME,
                        unique_filename,
                        ExtraArgs={'ContentType': file.content_type}
                    )
                    logo_url_final = f"{PUBLIC_URL}/{unique_filename}"
            elif tipo_identidad == 'emoji':
                logo_url_final = ''

            cursor.execute('UPDATE usuarios SET company_name=%s WHERE id=%s', (empresa, uid))

            cursor.execute('SELECT id FROM configuracion WHERE user_id=%s', (uid,))
            config_existente = cursor.fetchone()
            if config_existente:
                cursor.execute("""
                    UPDATE configuracion
                    SET nombre_empresa=%s,
                        slogan=%s,
                        website=%s,
                        notas_ticket=%s,
                        icono_empresa=%s,
                        logo_empresa=%s
                    WHERE user_id=%s
                """, (empresa, slogan, website, notas_ticket, icono_empresa, logo_url_final, uid))
            else:
                cursor.execute("""
                    INSERT INTO configuracion (
                        user_id, margen_ganancia, porcentaje_gastos_operativos,
                        inventario_activo, ticket_bw, nombre_empresa, slogan,
                        website, notas_ticket, icono_empresa, logo_empresa
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """, (uid, 100, 0, False, False, empresa, slogan, website,
                      notas_ticket, icono_empresa, logo_url_final))

            if request.form.get('configure_shipping') == '1':
                origin_address = (request.form.get('origin_address') or '').strip()
                origin_lat = request.form.get('origin_lat') or None
                origin_lng = request.form.get('origin_lng') or None
                local_base = _clean_onboarding_money(request.form.get('local_base_rate'), 35)
                local_km = _clean_onboarding_money(request.form.get('local_km_rate'), 8)
                safety_margin = _clean_onboarding_int(request.form.get('safety_margin'), 10)

                if origin_address:
                    ubicacion = resolver_ubicacion(origin_address)
                    if ubicacion.get("success"):
                        origin_address = ubicacion["address"]
                        origin_lat = ubicacion["lat"]
                        origin_lng = ubicacion["lng"]
                        current_app.logger.info(f"COTIZADOR_ONBOARDING_GEO_RESOLVE: Usuario '{u_name}' (ID: {uid}) resolvio punto de despacho en {origin_lat}, {origin_lng}")
                    elif not origin_lat or not origin_lng:
                        flash(ubicacion.get("error", "No fue posible encontrar la ubicación."), 'danger')
                        conn.rollback()
                        return redirect(url_for('configuracion.cotizador_onboarding'))

                cursor.execute("SELECT id FROM shipping_configs WHERE user_id=%s", (uid,))
                shipping_existente = cursor.fetchone()
                if shipping_existente:
                    cursor.execute("""
                        UPDATE shipping_configs
                        SET origin_address=%s,
                            origin_lat=%s,
                            origin_lng=%s,
                            local_base_rate=%s,
                            local_km_rate=%s,
                            safety_margin_percent=%s
                        WHERE user_id=%s
                    """, (origin_address, origin_lat, origin_lng, local_base, local_km, safety_margin, uid))
                else:
                    cursor.execute("""
                        INSERT INTO shipping_configs (
                            user_id, origin_address, origin_lat, origin_lng,
                            local_base_rate, local_km_rate, safety_margin_percent
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s)
                    """, (uid, origin_address, origin_lat, origin_lng, local_base, local_km, safety_margin))

            if not _user_completed_cotizador_onboarding(cursor, uid):
                cursor.execute("""
                    INSERT INTO logs_actividad (user_id, accion, modulo)
                    VALUES (%s, %s, %s)
                """, (uid, 'Completó onboarding cotizador', 'Configuración'))

            conn.commit()
            flash('Tu cotizador quedó configurado. Ya puedes empezar a cotizar.', 'success')
            return redirect(url_for('main.cotizador'))

        except Exception as e:
            conn.rollback()
            current_app.logger.error(f"COTIZADOR_ONBOARDING_ERROR: Usuario '{u_name}' (ID: {uid}) - {e}")
            flash('No se pudo guardar la configuración inicial. Intenta de nuevo.', 'danger')

        finally:
            cursor.close()
            conn.close()

        return redirect(url_for('configuracion.cotizador_onboarding'))

    try:
        cursor.execute("""
            SELECT u.company_name, u.telefono, c.*
            FROM usuarios u
            LEFT JOIN configuracion c ON c.user_id = u.id
            WHERE u.id = %s
            LIMIT 1
        """, (uid,))
        config_row = cursor.fetchone() or {}
        config = dict(config_row)
        config['nombre_empresa'] = config.get('nombre_empresa') or config.get('company_name') or ''
        config['slogan'] = config.get('slogan') or ''
        config['website'] = config.get('website') or ''
        config['notas_ticket'] = config.get('notas_ticket') or ''
        config['icono_empresa'] = config.get('icono_empresa') or '🎨'
        config['logo_empresa'] = config.get('logo_empresa') or ''
        config['modo_oscuro'] = config.get('modo_oscuro') or False

        cursor.execute("SELECT * FROM shipping_configs WHERE user_id = %s", (uid,))
        shipping_row = cursor.fetchone()
        shipping_config = dict(shipping_row) if shipping_row else {
            'origin_address': '',
            'origin_lat': '',
            'origin_lng': '',
            'local_base_rate': '35.00',
            'local_km_rate': '8.00',
            'safety_margin_percent': '10',
        }
    finally:
        cursor.close()
        conn.close()

    return render_template(
        'cotizador_onboarding.html',
        config=config,
        shipping_config=shipping_config,
    )

# ==============================================================================
# 1. SERVICIO DE LECTURA (GET) - CARGA TODA LA VISTA DE CONFIGURACIÓN
# ==============================================================================
@config_bp.route('/configuracion', methods=['GET'])
@login_required
def configuracion():
    conn = get_db()
    cursor = conn.cursor()
    uid = session['user_id']
    u_name = session.get('username', 'Anonimo')
    
    try:
        # --- 1. Datos del Usuario ---
        cursor.execute('SELECT * FROM usuarios WHERE id=%s', (uid,))
        user_raw = cursor.fetchone()
        user_display = procesar_fila_fechas(user_raw)
        
        # --- 2. Configuración del Negocio ---
        cursor.execute('SELECT * FROM configuracion WHERE user_id=%s', (uid,))
        config_row = cursor.fetchone()
        
        if config_row:
            config = dict(config_row) 
            # Valores por defecto para usuarios antiguos
            config.setdefault('porcentaje_gastos_operativos', 0)
            config.setdefault('labor_activa', False)
            config.setdefault('salario_deseado', 15000.0)
            config.setdefault('horas_semanales', 20.0)
        else:
            config = {
                'margen_ganancia': 100,
                'porcentaje_gastos_operativos': 0,
                'labor_activa': False,
                'salario_deseado': 15000.0,
                'horas_semanales': 20.0,
                'slogan': '',
                'website': '',
                'inventario_activo': False,
                'ticket_bw': False,
                'icono_empresa': '🎨',
                'logo_empresa': ''
            }
        
        config['nombre_empresa'] = user_raw['company_name'] if user_raw['company_name'] else ''

        # --- 3. Zonas de Envío ---
        cursor.execute("SELECT * FROM shipping_zones WHERE user_id=%s", (uid,))
        zones_db = cursor.fetchall()
        zones = []
        for z in zones_db:
            z_dict = dict(z)
            cursor.execute("SELECT * FROM shipping_rates WHERE zone_id=%s ORDER BY max_weight_kg ASC", (z['id'],))
            rates_db = cursor.fetchall()
            z_dict['rates'] = [dict(r) for r in rates_db]
            try:
                z_dict['states_str'] = ", ".join(json.loads(z['states_included']))
            except:
                z_dict['states_str'] = z['states_included']
            zones.append(z_dict)

        # --- 4. Configuración Base Logística ---
        cursor.execute("SELECT * FROM shipping_configs WHERE user_id = %s", (uid,))
        shipping_config_row = cursor.fetchone()
        shipping_config = dict(shipping_config_row) if shipping_config_row else None

        # --- 5. Gastos Fijos ---
        cursor.execute("""
            SELECT * FROM gastos_fijos 
            WHERE user_id=%s AND activo=TRUE 
            ORDER BY nombre ASC
        """, (uid,))
        gastos_fijos = cursor.fetchall()
        
        # LOG DE ACCESO
        current_app.logger.info(f"DATA_ACCESS: Usuario '{u_name}' (ID: {uid}) consulto su configuracion general")

    except Exception as e:
        current_app.logger.error(f"CONFIG_LOAD_ERROR: Usuario '{u_name}' (ID: {uid}) experimento error al cargar vista - {e}")
        flash("Hubo un problema al cargar tu configuración.", "danger")
        config, user_display, shipping_config, zones = {}, {}, None, []
    finally:
        cursor.close()
        conn.close()

    mostrar_tour = debe_mostrar_tutorial(uid, 'configuracion')
    version_tour = obtener_version_tutorial('configuracion')
    
    return render_template('configuracion.html', 
                           config=config, 
                           usuario=user_display, 
                           shipping_config=shipping_config,
                           zones=zones,
                           gastos_fijos=gastos_fijos,
                           mostrar_tour=mostrar_tour,  
                           version_tour=version_tour)

# ==============================================================================
# 2. SERVICIO: ACTUALIZAR PERFIL Y CONTACTO
# ==============================================================================
@config_bp.route('/configuracion/perfil', methods=['POST'])
@login_required
def actualizar_perfil():
    conn = get_db()
    cursor = conn.cursor()
    uid = session['user_id']
    u_name = session.get('username', 'Anonimo')
    
    new_username = request.form.get('username')
    new_email = request.form.get('email')
    new_phone = request.form.get('telefono')
    new_country = request.form.get('country_code', 'MX')
    
    es_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest' or 'application/json' in request.headers.get('Accept', '')

    try:
        cursor.execute('''
            UPDATE usuarios SET username=%s, email=%s, telefono=%s, country_code=%s WHERE id=%s
        ''', (new_username, new_email, new_phone, new_country, uid))
        session['username'] = new_username
        
        # --- NUEVO: REGISTRO ADMIN ---
        cursor.execute("INSERT INTO logs_actividad (user_id, accion, modulo) VALUES (%s, %s, %s)", 
                       (uid, "Actualizó su información de perfil", "Configuración"))
                       
        conn.commit()
        
        current_app.logger.info(f"PROFILE_UPDATE: Usuario '{new_username}' (ID: {uid}) actualizo su informacion personal.")
        
        if es_ajax:
            return jsonify({"success": True, "message": "Perfil actualizado correctamente."})
        else:
            flash('Perfil actualizado correctamente.', 'success')
            
    except Exception as e:
        conn.rollback()
        current_app.logger.error(f"PROFILE_UPDATE_ERROR: Usuario '{u_name}' (ID: {uid}) fallo actualizando perfil - {e}")
        
        if es_ajax:
            return jsonify({"error": "El nombre de usuario o correo ya está en uso."}), 400
        else:
            flash('Error: El nombre de usuario o correo ya está en uso.', 'danger')
    finally:
        cursor.close()
        conn.close()

    return redirect(url_for('configuracion.configuracion') + '#list-perfil')

# ==============================================================================
# 3. SERVICIO: SEGURIDAD (CAMBIAR CONTRASEÑA)
# ==============================================================================
@config_bp.route('/configuracion/password', methods=['POST'])
@login_required
def actualizar_password():
    conn = get_db()
    cursor = conn.cursor()
    uid = session['user_id']
    u_name = session.get('username', 'Anonimo')
    new_password = request.form.get('password')
    
    es_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest' or 'application/json' in request.headers.get('Accept', '')

    if new_password and len(new_password) >= 6:
        hashed_pw = generate_password_hash(new_password)
        cursor.execute('UPDATE usuarios SET password=%s WHERE id=%s', (hashed_pw, uid))
        
        # --- NUEVO: REGISTRO ADMIN ---
        cursor.execute("INSERT INTO logs_actividad (user_id, accion, modulo) VALUES (%s, %s, %s)", 
                       (uid, "Cambió su contraseña de acceso", "Seguridad"))
                       
        conn.commit()
        current_app.logger.info(f"SECURITY_UPDATE: Usuario '{u_name}' (ID: {uid}) cambio su contrasena.")
        
        if es_ajax:
            return jsonify({"success": True, "message": "Contraseña actualizada. Por favor inicia sesión de nuevo."})
        else:
            flash('Contraseña actualizada. Por favor inicia sesión de nuevo.', 'success')
    else:
        current_app.logger.warning(f"SECURITY_WARNING: Usuario '{u_name}' (ID: {uid}) intento guardar una contrasena muy corta.")
        if es_ajax:
            return jsonify({"error": "La contraseña es muy corta. Mínimo 6 caracteres."}), 400
        else:
            flash('La contraseña es muy corta. Mínimo 6 caracteres.', 'danger')

    cursor.close()
    conn.close()
    return redirect(url_for('configuracion.configuracion') + '#list-seguridad')

# ==============================================================================
# 3b. SERVICIO: ELIMINAR MI CUENTA (permanente)
# ==============================================================================
@config_bp.route('/configuracion/eliminar-cuenta', methods=['POST'])
@login_required
def eliminar_cuenta():
    """
    El usuario elimina su cuenta y TODOS sus datos (cotizador y nails).
    Pide contraseña + escribir ELIMINAR. Cancela primero la suscripción en
    Stripe; si eso falla, no se borra nada para no seguir cobrando.
    """
    uid = session['user_id']
    destino_error = url_for('configuracion.configuracion') + '#list-seguridad'
    password = request.form.get('password') or ''
    confirmacion = (request.form.get('confirmacion') or '').strip().upper()

    if confirmacion != 'ELIMINAR':
        flash('Escribe ELIMINAR para confirmar.', 'danger')
        return redirect(destino_error)

    conn = get_db()
    cursor = conn.cursor()
    try:
        cursor.execute(
            'SELECT username, email, password, role, stripe_customer_id, stripe_subscription_id '
            'FROM usuarios WHERE id = %s', (uid,)
        )
        user = cursor.fetchone()
        if not user:
            session.clear()
            return redirect(url_for('auth.login'))

        if user['role'] >= 1:
            flash('Las cuentas de administrador no se pueden eliminar desde aquí.', 'danger')
            return redirect(destino_error)

        if not user['password'] or not check_password_hash(user['password'], password):
            current_app.logger.warning(f"ACCOUNT_DELETE_BAD_PASSWORD: ID {uid}")
            flash('La contraseña no es correcta.', 'danger')
            return redirect(destino_error)

        try:
            cancelar_suscripciones_stripe(user['stripe_customer_id'], user['stripe_subscription_id'])
        except StripeCancelError:
            flash('No pudimos cancelar tu suscripción en este momento. Tu cuenta NO se eliminó; '
                  'intenta de nuevo en unos minutos.', 'danger')
            return redirect(destino_error)

        urls_r2 = borrar_datos_usuario(cursor, uid)
        conn.commit()
        borrar_archivos_r2(urls_r2)

        current_app.logger.warning(
            f"ACCOUNT_SELF_DELETED: '{user['username']}' (ID:{uid}, {user['email']}) eliminó su cuenta."
        )
    except Exception as e:
        conn.rollback()
        current_app.logger.error(f"ACCOUNT_SELF_DELETE_ERROR: ID {uid} → {e}")
        flash('Ocurrió un error al eliminar tu cuenta. Intenta de nuevo.', 'danger')
        return redirect(destino_error)
    finally:
        cursor.close()
        conn.close()

    session.clear()
    flash('Tu cuenta y todos tus datos fueron eliminados. Gracias por usar Sianeffects.', 'success')
    return redirect(url_for('auth.login'))

# ==============================================================================
# 4. SERVICIO: ACTUALIZAR NEGOCIO (EXCLUSIVIDAD ÍCONO VS LOGO)
# ==============================================================================
@config_bp.route('/configuracion/negocio', methods=['POST'])
@subscription_required
def actualizar_negocio():
    conn = get_db()
    cursor = conn.cursor()
    uid = session['user_id']
    u_name = session.get('username', 'Anonimo')
    
    es_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest' or 'application/json' in request.headers.get('Accept', '')
    
    try:
        margen = float(request.form.get('margen') or 0)
        try:
            porcentaje_operativo = float(
                request.form.get('porcentaje_gastos_operativos') or 0
            )
        except ValueError:
            porcentaje_operativo = 0.0

        empresa = request.form.get('nombre_empresa', '')
        slogan = request.form.get('slogan', '')
        website = request.form.get('website', '')
        notas_ticket = request.form.get('notas_ticket', '')[:150] # Tope extra de seguridad

        # CAMPOS DE MANO DE OBRA
        labor_activa = True if request.form.get('labor_activa') else False
        try:
            salario_deseado = float(request.form.get('salario_deseado') or 15000)
            horas_semanales = float(request.form.get('horas_semanales') or 20)
        except ValueError:
            salario_deseado = 15000.0
            horas_semanales = 20.0

        modo_oscuro = True if request.form.get('modo_oscuro') else False
        inventario_activo = True if request.form.get('inventario_activo') else False
        ticket_bw = True if request.form.get('ticket_bw') else False
        mostrar_ayuda = True if request.form.get('mostrar_ayuda') else False

        tipo_identidad = request.form.get('tipo_identidad', 'emoji')
        icono_empresa = request.form.get('icono_empresa', '🎨')
        logo_url_final = request.form.get('current_logo', '') 

        if tipo_identidad == 'emoji':
            if logo_url_final and logo_url_final.startswith(PUBLIC_URL):
                try:
                    old_key = logo_url_final.replace(f"{PUBLIC_URL}/", "")
                    s3_client.delete_object(Bucket=BUCKET_NAME, Key=old_key)
                    current_app.logger.info(f"R2_CLEANUP: Logo borrado al cambiar a emoji por Usuario '{u_name}' (ID: {uid})")
                except Exception as e:
                    current_app.logger.warning(f"R2_DELETE_WARNING: Usuario '{u_name}' (ID: {uid}) fallo al borrar logo viejo {old_key} de R2 - {e}")
            
            logo_url_final = '' 
        
        elif tipo_identidad == 'logo':
            if 'logo_file' in request.files:
                file = request.files['logo_file']
                if file and file.filename != '' and allowed_file(file.filename):
                    
                    if logo_url_final and logo_url_final.startswith(PUBLIC_URL):
                        try:
                            old_key = logo_url_final.replace(f"{PUBLIC_URL}/", "")
                            s3_client.delete_object(Bucket=BUCKET_NAME, Key=old_key)
                        except: pass

                    base_filename = secure_filename(file.filename)
                    unique_filename = f"logos/{uid}/{uuid.uuid4().hex}_{base_filename}"
                    
                    try:
                        s3_client.upload_fileobj(
                            file,
                            BUCKET_NAME,
                            unique_filename,
                            ExtraArgs={'ContentType': file.content_type}
                        )
                        logo_url_final = f"{PUBLIC_URL}/{unique_filename}"
                        current_app.logger.info(f"R2_LOGO_UPLOAD_SUCCESS: Usuario '{u_name}' (ID: {uid}) subio su logo: {unique_filename}")
                    except Exception as e:
                        current_app.logger.error(f"R2_LOGO_UPLOAD_ERROR: Usuario '{u_name}' (ID: {uid}) - {e}")
                        if es_ajax:
                            return jsonify({"error": "Error al subir el logo a la nube."}), 500
                        flash("Error al subir el logo a la nube.", "danger")

        # --- ACTUALIZACIÓN EN BASE DE DATOS ---
        cursor.execute('UPDATE usuarios SET company_name=%s WHERE id=%s', (empresa, uid))

        cursor.execute('SELECT id FROM configuracion WHERE user_id=%s', (uid,))
        config_existente = cursor.fetchone()
        
        if config_existente:
            cursor.execute('''
                UPDATE configuracion
                SET margen_ganancia=%s, 
                    porcentaje_gastos_operativos=%s, 
                    nombre_empresa=%s, 
                    slogan=%s, 
                    website=%s, 
                    inventario_activo=%s, 
                    ticket_bw=%s, 
                    icono_empresa=%s, 
                    logo_empresa=%s,
                    mostrar_ayuda=%s, 
                    modo_oscuro=%s,
                    notas_ticket=%s,
                    labor_activa=%s,
                    salario_deseado=%s,
                    horas_semanales=%s
                WHERE user_id=%s
            ''', (margen, porcentaje_operativo, empresa, slogan, website, inventario_activo, ticket_bw, icono_empresa, logo_url_final, mostrar_ayuda, modo_oscuro, notas_ticket, labor_activa, salario_deseado, horas_semanales, uid))
        else:
            cursor.execute('''
                INSERT INTO configuracion (user_id, margen_ganancia, porcentaje_gastos_operativos, nombre_empresa, slogan, website, 
                                           inventario_activo, ticket_bw, icono_empresa, logo_empresa, mostrar_ayuda, modo_oscuro, notas_ticket, labor_activa, salario_deseado, horas_semanales)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ''', (uid, margen, porcentaje_operativo, empresa, slogan, website, inventario_activo, ticket_bw, icono_empresa, logo_url_final, mostrar_ayuda, modo_oscuro, notas_ticket, labor_activa, salario_deseado, horas_semanales))

        # --- REGISTRO ADMIN ---
        cursor.execute("INSERT INTO logs_actividad (user_id, accion, modulo) VALUES (%s, %s, %s)", 
                       (uid, "Actualizó las preferencias y diseño de su negocio", "Configuración"))

        conn.commit()
        
        current_app.logger.info(f"BUSINESS_UPDATED: Usuario '{u_name}' (ID: {uid}) actualizo los datos del negocio.")
        
        if es_ajax:
            return jsonify({"success": True, "message": "Datos del negocio guardados correctamente."})
        flash('Datos del negocio guardados correctamente.', 'success')

    except Exception as e:
        conn.rollback()
        current_app.logger.error(f"BUSINESS_UPDATE_ERROR: Usuario '{u_name}' (ID: {uid}) - {e}")
        if es_ajax:
            return jsonify({"error": "Error al guardar la configuración del negocio."}), 500
        flash('Error al guardar la configuración.', 'danger')
    finally:
        cursor.close()
        conn.close()

    return redirect(url_for('configuracion.configuracion') + '#list-negocio')

# ==============================================================================
# 5. SERVICIO: LOGÍSTICA (TARIFAS BASE)
# ==============================================================================
@config_bp.route('/configuracion/logistica/base', methods=['POST'])
@subscription_required
def actualizar_logistica_base():
    conn = get_db()
    cursor = conn.cursor()
    uid = session['user_id']
    u_name = session.get('username', 'Anonimo')
    es_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest' or 'application/json' in request.headers.get('Accept', '')
    
    # 1. Recibimos los datos del formulario primero
    origin_address = request.form.get('origin_address', '').strip()
    origin_lat = request.form.get('origin_lat')
    origin_lng = request.form.get('origin_lng')
    
    # Definimos estas variables aquí para que no den error de "not defined"
    try:
        local_base = float(request.form.get('local_base_rate') or 0)
        local_km = float(request.form.get('local_km_rate') or 0)
        safety_margin = int(request.form.get('safety_margin') or 10)
    except ValueError:
        if es_ajax:
            return jsonify({"error": "Los costos y márgenes de envío deben ser numéricos."}), 400
        flash('Los costos y márgenes de envío deben ser numéricos.', 'danger')
        return redirect(url_for('configuracion.configuracion') + '#list-envios')

    # 2. RESOLUCIÓN UNIVERSAL DEL PUNTO DE DESPACHO
    if origin_address:
        ubicacion = resolver_ubicacion(origin_address)
        if ubicacion.get("success"):
            origin_address = ubicacion["address"]
            origin_lat = ubicacion["lat"]
            origin_lng = ubicacion["lng"]
            current_app.logger.info(f"GEO_RESOLVE: Usuario '{u_name}' (ID: {uid}) resolvio ubicacion en {origin_lat}, {origin_lng}")
        elif not origin_lat or not origin_lng:
            mensaje = ubicacion.get("error", "No fue posible encontrar la ubicación.")
            if es_ajax:
                cursor.close()
                conn.close()
                return jsonify({"error": mensaje}), 400
            flash(mensaje, 'danger')
            cursor.close()
            conn.close()
            return redirect(url_for('configuracion.configuracion') + '#list-envios')

    # 3. GUARDADO EN BASE DE DATOS
    try:
        cursor.execute("SELECT id FROM shipping_configs WHERE user_id=%s", (uid,))
        existing = cursor.fetchone()

        if existing:
            cursor.execute("""
                UPDATE shipping_configs 
                SET origin_address=%s, origin_lat=%s, origin_lng=%s, 
                    local_base_rate=%s, local_km_rate=%s, safety_margin_percent=%s
                WHERE user_id=%s
            """, (origin_address, origin_lat, origin_lng, local_base, local_km, safety_margin, uid))
        else:
            cursor.execute("""
                INSERT INTO shipping_configs (user_id, origin_address, origin_lat, origin_lng, 
                                            local_base_rate, local_km_rate, safety_margin_percent)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
            """, (uid, origin_address, origin_lat, origin_lng, local_base, local_km, safety_margin))

        conn.commit()
        
        current_app.logger.info(f"SHIPPING_CONFIG_UPDATED: Usuario '{u_name}' (ID: {uid}) actualizo su logistica base.")
        
        if es_ajax:
            return jsonify({"success": True, "message": "Configuración de envíos actualizada con éxito."})
        flash('Configuración de envíos actualizada con éxito.', 'success')
    except Exception as e:
        conn.rollback()
        current_app.logger.error(f"SHIPPING_CONFIG_ERROR: Usuario '{u_name}' (ID: {uid}) - {e}")
        if es_ajax:
            return jsonify({"error": f"Error al guardar envíos: {str(e)}"}), 500
        flash(f'Error al guardar envíos: {e}', 'danger')
    finally:
        cursor.close()
        conn.close()

    return redirect(url_for('configuracion.configuracion') + '#list-envios')

# ==============================================================================
# 6. SERVICIOS: GESTIÓN DE ZONAS Y TARIFAS
# ==============================================================================
@config_bp.route('/configuracion/logistica/zona/crear', methods=['POST'])
@subscription_required
def crear_zona():
    conn = get_db()
    cursor = conn.cursor()
    uid = session['user_id']
    u_name = session.get('username', 'Anonimo')
    es_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest' or 'application/json' in request.headers.get('Accept', '')
    
    try:
        nombre = request.form.get('zone_name')
        estados_str = request.form.get('zone_states', '').upper()
        
        if 'TODOS' in estados_str or 'ALL' in estados_str:
            estados_json = json.dumps(['ALL'])
        else:
            estados_lista = [x.strip() for x in estados_str.split(',') if x.strip()]
            estados_json = json.dumps(estados_lista)

        cursor.execute("INSERT INTO shipping_zones (user_id, zone_name, states_included) VALUES (%s, %s, %s)",
                     (uid, nombre, estados_json))
                     
        # --- NUEVO: REGISTRO ADMIN ---
        cursor.execute("INSERT INTO logs_actividad (user_id, accion, modulo) VALUES (%s, %s, %s)", 
                       (uid, f"Creó la zona de envío '{nombre}'", "Logística"))
                       
        conn.commit()
        
        current_app.logger.info(f"SHIPPING_ZONE_CREATE: Usuario '{u_name}' (ID: {uid}) creo zona '{nombre}'.")
        
        if es_ajax:
            return jsonify({"success": True, "message": "Zona de envío creada con éxito."})
        flash('Zona de envío creada con éxito.', 'success')
    except Exception as e:
        conn.rollback()
        current_app.logger.error(f"SHIPPING_ZONE_ERROR: Usuario '{u_name}' (ID: {uid}) - {e}")
        if es_ajax:
            return jsonify({"error": "Error al crear la zona logística."}), 500
        flash('Error al crear zona.', 'danger')
    finally:
        cursor.close()
        conn.close()
    return redirect(url_for('configuracion.configuracion') + '#list-envios')

@config_bp.route('/configuracion/logistica/zona/eliminar', methods=['POST'])
@subscription_required
def eliminar_zona():
    conn = get_db()
    cursor = conn.cursor()
    uid = session['user_id']
    u_name = session.get('username', 'Anonimo')
    raw_zone_id = request.form.get('zone_id')
    es_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest' or 'application/json' in request.headers.get('Accept', '')
    
    if not raw_zone_id or not str(raw_zone_id).isdigit():
        if es_ajax: return jsonify({"error": "ID de zona inválido."}), 400
        flash("ID de zona inválido.", "danger")
        return redirect(url_for('configuracion.configuracion') + '#list-envios')
        
    try:
        zone_id = int(raw_zone_id)
        # Solo borra tarifas de zonas propias
        cursor.execute("DELETE FROM shipping_rates WHERE zone_id=%s AND zone_id IN (SELECT id FROM shipping_zones WHERE user_id=%s)", (zone_id, uid))
        cursor.execute("DELETE FROM shipping_zones WHERE id=%s AND user_id=%s", (zone_id, uid))
        conn.commit()
        current_app.logger.info(f"SHIPPING_ZONE_DELETE: Usuario '{u_name}' (ID: {uid}) borro zona ID {zone_id}.")
        
        if es_ajax: return jsonify({"success": True, "message": "Zona y sus tarifas eliminadas."})
        flash('Zona y sus tarifas eliminadas.', 'warning')
    except Exception as e:
        conn.rollback()
        current_app.logger.error(f"SHIPPING_ZONE_DELETE_ERROR: Usuario '{u_name}' (ID: {uid}) - {e}")
        if es_ajax: return jsonify({"error": "Error al eliminar zona."}), 500
        flash('Error al eliminar zona.', 'danger')
    finally:
        cursor.close()
        conn.close()
    return redirect(url_for('configuracion.configuracion') + '#list-envios')

@config_bp.route('/configuracion/logistica/tarifa/crear', methods=['POST'])
@subscription_required
def crear_tarifa():
    conn = get_db()
    cursor = conn.cursor()
    uid = session['user_id']
    u_name = session.get('username', 'Anonimo')
    raw_zone_id = request.form.get('zone_id')
    es_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest' or 'application/json' in request.headers.get('Accept', '')
    
    if not raw_zone_id or raw_zone_id == 'None':
        if es_ajax: return jsonify({"error": "El ID de la zona no se cargó correctamente."}), 400
        flash("El ID de la zona no se cargó correctamente.", "danger")
        return redirect(url_for('configuracion.configuracion') + '#list-envios')

    try:
        zone_id = int(raw_zone_id) 
        peso = float(request.form.get('max_weight') or 0)
        precio = float(request.form.get('price') or 0)
        
        cursor.execute("SELECT 1 FROM shipping_zones WHERE id=%s AND user_id=%s", (zone_id, uid))
        if not cursor.fetchone():
            if es_ajax: return jsonify({"error": "Zona no encontrada."}), 404
            flash("Zona no encontrada.", "danger")
            return redirect(url_for('configuracion.configuracion') + '#list-envios')

        cursor.execute("INSERT INTO shipping_rates (zone_id, max_weight_kg, price) VALUES (%s, %s, %s)",
                     (zone_id, peso, precio))
        conn.commit()
        current_app.logger.info(f"SHIPPING_RATE_CREATE: Usuario '{u_name}' (ID: {uid}) agrego tarifa de ${precio} a zona {zone_id}.")
        
        if es_ajax: return jsonify({"success": True, "message": "Tarifa agregada correctamente."})
        flash('Tarifa agregada correctamente.', 'success')
    except ValueError:
        if es_ajax: return jsonify({"error": "El peso y el precio deben ser numéricos."}), 400
        flash("El peso y el precio deben ser numéricos.", "danger")
    except Exception as e:
        conn.rollback()
        current_app.logger.error(f"SHIPPING_RATE_ERROR: Usuario '{u_name}' (ID: {uid}) - {e}")
        if es_ajax: return jsonify({"error": "No se pudo agregar la tarifa."}), 500
        flash('No se pudo agregar la tarifa.', 'danger')
    finally:
        cursor.close()
        conn.close()
    return redirect(url_for('configuracion.configuracion') + '#list-envios')

@config_bp.route('/configuracion/logistica/tarifa/eliminar', methods=['POST'])
@subscription_required
def eliminar_tarifa():
    conn = get_db()
    cursor = conn.cursor()
    uid = session['user_id']
    u_name = session.get('username', 'Anonimo')
    raw_rate_id = request.form.get('rate_id')
    es_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest' or 'application/json' in request.headers.get('Accept', '')
    
    if not raw_rate_id or not str(raw_rate_id).isdigit():
        if es_ajax: return jsonify({"error": "ID de tarifa inválido."}), 400
        flash("ID de tarifa inválido.", "danger")
        return redirect(url_for('configuracion.configuracion') + '#list-envios')
        
    try:
        rate_id = int(raw_rate_id) 
        cursor.execute("DELETE FROM shipping_rates WHERE id=%s AND zone_id IN (SELECT id FROM shipping_zones WHERE user_id=%s)", (rate_id, uid))
        conn.commit()
        current_app.logger.info(f"SHIPPING_RATE_DELETE: Usuario '{u_name}' (ID: {uid}) elimino tarifa ID {rate_id}.")
        
        if es_ajax: return jsonify({"success": True, "message": "Tarifa eliminada correctamente."})
        flash('Tarifa eliminada.', 'warning')
    except Exception as e:
        conn.rollback()
        current_app.logger.error(f"SHIPPING_RATE_DELETE_ERROR: Usuario '{u_name}' (ID: {uid}) - {e}")
        if es_ajax: return jsonify({"error": "Error al eliminar tarifa."}), 500
        flash('Error al eliminar tarifa.', 'danger')
    finally:
        cursor.close()
        conn.close()
    return redirect(url_for('configuracion.configuracion') + '#list-envios')

# ==============================================================================
# 7. SERVICIOS: GESTIÓN DE GASTOS FIJOS
# ==============================================================================
@config_bp.route('/configuracion/gastos_fijos/crear', methods=['POST'])
@subscription_required
def crear_gasto_fijo():
    conn = get_db()
    cursor = conn.cursor()
    uid = session['user_id']
    u_name = session.get('username', 'Anonimo')
    es_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest' or 'application/json' in request.headers.get('Accept', '')
    
    try:
        nombre = request.form.get('nombre_gasto', '').strip()
        monto = float(request.form.get('monto_mensual', 0))
        
        if not nombre:
            if es_ajax: return jsonify({"error": "El nombre del gasto es requerido"}), 400
            flash('El nombre del gasto es requerido', 'danger')
            return redirect(url_for('configuracion.configuracion') + '#list-negocio')
        
        cursor.execute("""
            INSERT INTO gastos_fijos (user_id, nombre, monto_mensual, activo) 
            VALUES (%s, %s, %s, TRUE)
        """, (uid, nombre, monto))
        
        cursor.execute("""
            INSERT INTO logs_actividad (user_id, accion, modulo) 
            VALUES (%s, %s, %s)
        """, (uid, f"Agregó gasto fijo: {nombre} (${monto:,.2f}/mes)", "Configuración"))
        
        conn.commit()
        current_app.logger.info(f"GASTO_FIJO_CREATE: Usuario '{u_name}' (ID: {uid}) creó gasto '{nombre}' por ${monto}")
        
        if es_ajax: return jsonify({"success": True, "message": "Gasto fijo agregado correctamente"})
        flash('Gasto fijo agregado correctamente', 'success')
    
    except ValueError:
        if es_ajax: return jsonify({"error": "El monto debe ser numérico"}), 400
        flash('El monto debe ser numérico', 'danger')
    except Exception as e:
        conn.rollback()
        current_app.logger.error(f"GASTO_FIJO_ERROR: Usuario '{u_name}' (ID: {uid}) - {e}")
        if es_ajax: return jsonify({"error": "Error al crear el gasto fijo"}), 500
        flash('Error al crear el gasto fijo', 'danger')
    finally:
        cursor.close()
        conn.close()
    
    return redirect(url_for('configuracion.configuracion') + '#list-negocio')


@config_bp.route('/configuracion/gastos_fijos/eliminar', methods=['POST'])
@subscription_required
def eliminar_gasto_fijo():
    conn = get_db()
    cursor = conn.cursor()
    uid = session['user_id']
    u_name = session.get('username', 'Anonimo')
    gasto_id = request.form.get('gasto_id')
    es_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest' or 'application/json' in request.headers.get('Accept', '')
    
    try:
        cursor.execute("DELETE FROM gastos_fijos WHERE id=%s AND user_id=%s", (gasto_id, uid))
        conn.commit()
        current_app.logger.info(f"GASTO_FIJO_DELETE: Usuario '{u_name}' (ID: {uid}) eliminó gasto ID {gasto_id}")
        
        if es_ajax: return jsonify({"success": True, "message": "Gasto eliminado"})
        flash('Gasto fijo eliminado', 'warning')
    except Exception as e:
        conn.rollback()
        current_app.logger.error(f"GASTO_FIJO_DELETE_ERROR: Usuario '{u_name}' (ID: {uid}) - {e}")
        if es_ajax: return jsonify({"error": "Error al eliminar"}), 500
        flash('Error al eliminar el gasto', 'danger')
    finally:
        cursor.close()
        conn.close()
    
    return redirect(url_for('configuracion.configuracion') + '#list-negocio')
