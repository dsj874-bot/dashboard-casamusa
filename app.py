from flask import Flask, render_template, request, redirect, url_for, session, jsonify, send_file
from functools import wraps
from datetime import date
import io
import json
import os
import shutil
import sys
import time
import pandas as pd
import data_loader
import data_loader_inventario
import data_loader_obligatorios
import data_loader_segunda_linea
import data_loader_exclusion_compra
import data_loader_nivel_servicio
import data_loader_inventario_foto
import data_loader_adquisiciones

if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "casamusa_dashboard_2026_secreto")


#  Version para cache-busting de archivos en static/ -- usar como
#  ?v={{ asset_v() }} en el <link>/<script>. OJO: NO se puede usar el
#  mtime del archivo (os.path.getmtime()) porque Vercel normaliza las
#  fechas de modificacion al empaquetar el deploy (Last-Modified queda
#  fijo en una fecha arbitraria de 2018 en TODOS los deploys) -- eso
#  hacia que el query string diera siempre el mismo valor en produccion
#  pese a que el archivo si habia cambiado, y el navegador seguia
#  usando la copia vieja cacheada indefinidamente. Se usa en cambio el
#  SHA del commit que Vercel expone automaticamente por deploy
#  (VERCEL_GIT_COMMIT_SHA), que si cambia en cada push; en dev local
#  (esa variable no existe) cae a la hora de arranque del proceso, que
#  cambia cada vez que se reinicia el servidor tras editar un archivo.
_ASSET_VERSION = os.environ.get("VERCEL_GIT_COMMIT_SHA", str(int(time.time())))[:12]


def _asset_v(ruta_relativa=None):
    return _ASSET_VERSION


app.jinja_env.globals["asset_v"] = _asset_v

# ══════════════════════════════════════════════════════
#  MIGRACION A POSTGRES (Fase 1, dominio Comercial)
#  Flag para poder volver a la version Excel sin deploy (ver plan de
#  migracion, seccion "Verificacion") -- default ON porque en Vercel
#  no existen los .xlsx locales, asi que la version Excel no
#  funcionaria ahi de todas formas. En desarrollo local, poner
#  USAR_POSTGRES_COMERCIAL=0 en .env para comparar contra la version
#  Excel original.
# ══════════════════════════════════════════════════════
USAR_POSTGRES_COMERCIAL = os.environ.get("USAR_POSTGRES_COMERCIAL", "1") == "1"
if USAR_POSTGRES_COMERCIAL:
    import data_loader_pg

# Mismo patron para el dominio Inventario (ver migrations/004_inventario.sql)
USAR_POSTGRES_INVENTARIO = os.environ.get("USAR_POSTGRES_INVENTARIO", "1") == "1"
if USAR_POSTGRES_INVENTARIO:
    import data_loader_inventario_pg
    import data_loader_obligatorios_pg

# Mismo patron para el dominio Adquisiciones (ver migrations/009_adquisiciones.sql)
USAR_POSTGRES_ADQUISICIONES = os.environ.get("USAR_POSTGRES_ADQUISICIONES", "1") == "1"
if USAR_POSTGRES_ADQUISICIONES:
    import data_loader_adquisiciones_pg

# Clasificacion de productos y Sugerido de Compra (Forecast), solo Postgres (ver migrations/016)
import data_loader_clasificacion_pg
import data_loader_sugerido_pg
# Compra de prioritarios (Forecast > Plan de compra), reglas del 2026-11-30 (migracion 030)
import data_loader_compra_prioritarios_pg
# Logistica: lee en vivo la planilla de despachos de Google Sheets
import data_loader_logistica
import data_loader_despachos_pg
import data_loader_resumen_gerencia
# Solicitudes de Control de Inventario (migracion 017)
import data_loader_solicitudes_pg
# Cotizaciones del ERP: embudo, seguimiento, perdidas y no creados (migracion 018)
import data_loader_cotizaciones_pg
# Finanzas > Proveedores: programa de pagos a proveedores (migracion 026)
import data_loader_finanzas_pg
# Ultima Linea (area propia, 2026-11-25): estado de resultado por sucursal
import data_loader_ultima_linea_pg
# CRM de proyectos (migracion 027, piloto San Isidro)
import data_loader_crm_pg
# CRM: mirada de clientes (migracion 029)
import data_loader_crm_clientes_pg
# Cotizador (migracion 028, demo solo dsepulveda)
import data_loader_cotizador_pg
# Analista IA (Gemini + herramientas de ventas y compras, migracion 020)
import agente_ia

# ══════════════════════════════════════════════════════
#  GERENTES AUTORIZADOS
#  Para agregar un gerente: agregar una línea aquí
#  "email": {"password": "clave", "nombre": "Nombre", "admin": True/False,
#            "sucursal": "MT"}
#  "admin" controla quien ve/puede usar "Actualizar datos". Por
#  defecto (sin la clave, o en False) NO tiene el boton.
#  "sucursal" (opcional) hace de este usuario un "Jefe de Sucursal": ve
#  todo el dashboard, pero acotado SOLO a esa sucursal (SUCURSAL_LOGICA) —
#  el filtro se fuerza en el servidor en cada endpoint, no solo en la
#  interfaz, para que no se pueda ver otra sucursal cambiando el filtro.
#  "sucursal" tambien puede ser una LISTA (ej. ["CH","MP"]) para perfiles
#  que combinan varias sucursales bajo un mismo nombre (ej. "Express").
# ══════════════════════════════════════════════════════
# Canales de venta (tipo_venta) que conforman "E-commerce" para el
# perfil de Elennys Perez -- definido a mano con el usuario, no se
# deduce de ningun patron (ver tipo_venta real en ventas: NORMAL,
# MERCADO LIBRE CM/SC/LB, CASAMUSA.CL, VENTA ASISTIDA, SODIMAC/LEGRAND,
# SPAZIO BTICINO, MKT PLACE). Deja fuera NORMAL y SPAZIO BTICINO.
# MERCADO LIBRE LB agregado 2026-08-29 -- canal nuevo, activo recien
# desde agosto 2026 (no existe en meses anteriores). Probablemente
# ligado a la bodega "Mercado Libre Full" ya existente en Inventario
# (ver data_loader_inventario.py) -- confirmado con el usuario.
CANALES_ECOMMERCE = ["CASAMUSA.CL", "MERCADO LIBRE CM", "MERCADO LIBRE SC", "MERCADO LIBRE LB", "MKT PLACE", "VENTA ASISTIDA", "SODIMAC/LEGRAND"]

GERENTES = {
    "dsepulveda@casamusa.cl": {"password": "Admin2026",         "nombre": "Administrador", "admin": True},
    "emusa@casamusa.cl":      {"password": "GGeneral2026",      "nombre": "G. General", "admin": True},
    "fmusa@casamusa.cl":      {"password": "Importaciones2026", "nombre": "Importaciones"},
    "malvarado@casamusa.cl":  {"password": "Finanzas2026",      "nombre": "Finanzas"},
    "jsantana@casamusa.cl":   {"password": "Comercial2026",     "nombre": "Comercial", "admin": True},
    "gcarrasco@casamusa.cl":  {"password": "MT2026",            "nombre": "MT", "sucursal": "MT"},
    "sarjona@casamusa.cl":    {"password": "LC2026",            "nombre": "LC", "sucursal": "LC"},
    "evalera@casamusa.cl":    {"password": "MR2026",            "nombre": "MR", "sucursal": "MR"},
    "jvillegas@casamusa.cl":  {"password": "Express2026",       "nombre": "Express", "sucursal": ["CH", "MP"]},
    # Comercial completo (2026-12-15): toda la empresa, con margen. Sin admin ni gerencia,
    # asi que solo ve el area Comercial (ver USUARIOS_GERENCIA).
    "pnavea@casamusa.cl":     {"password": "Musa3655t",         "nombre": "Pedro Navea"},
    # sucursal_ne (distinto de "sucursal"): Elennys es vendedora propia
    # bajo "CANAL DIGITAL" en vendedor_home, asi que su fila de NE x
    # Facturar vive ahi -- pero NO se le puede poner "sucursal" a secas
    # (eso restringiria TODOS sus reportes de Comercial a solo esa
    # sucursal, rompiendo el filtro de canal que la deja ver e-commerce
    # de toda la empresa). sucursal_ne solo se usa para /cargar_ne.
    "eperez@casamusa.cl":     {"password": "Ecommerce2026",     "nombre": "E-commerce", "canal": CANALES_ECOMMERCE, "sucursal_ne": "CANAL DIGITAL"},
    # admin_inventario/admin_adquisiciones (distinto de "admin"): dan
    # permiso de subir/gestionar datos SOLO en esa area especifica (ver
    # admin_area_requerido) -- no heredan el admin global, que tambien
    # desbloquea subir ventas, cargar metas y gestionar vendedores de
    # Comercial.
    "adquisiciones@casamusa.cl": {"password": "Adquisiciones2026", "nombre": "Adquisiciones", "admin_adquisiciones": True},
    "caliaga@casamusa.cl":       {"password": "Inventario2026",    "nombre": "C. Aliaga",      "admin_inventario": True},
    # Vendedores (2026-10-08: Maipu, Chicureo, Matta, MR, LC, San Isidro, CMD): "vendedor" es el
    # nombre tal cual viene en ventas.vendedor. Solo ven Vta del Mes
    # (con su acumulado), filtrada a su propia venta y sin margen -- ver
    # PREFIJOS_PERMITIDOS_VENDEDOR y _vendedor_forzado().
    # Director (2026-12-19): Enrique Musa padre. Ve lo mismo que la gerencia
    # (sin admin: no sube datos ni aprueba) y el resumen diario al entrar.
    "director@casamusa.cl": {"password": "Musa2095f", "nombre": "Director"},
    # Asistente de venta San Isidro (2026-12-18): Comercial de San Isidro
    # (SE + CMD) + Logistica (agendar y ver los despachos de SI). Clave
    # definida 18-12-2026.
    "asistentedeventas@casamusa.cl": {"password": "Musa5077t", "nombre": "Asistente de Ventas SI", "sucursal": ["SE", "CMD"]},
    "mgatica.mp":   {"password": "Musa7863j", "nombre": "Marcelo Gatica",   "vendedor": "MARCELO GATICA"},
    "mescalona.mp": {"password": "Musa4978s", "nombre": "Marlene Escalona", "vendedor": "MARLENE ESCALONA"},
    "fcorrea.ch":   {"password": "Musa8529x", "nombre": "Francisca Correa", "vendedor": "FRANCISCA CORREA"},
    "pyanez.mt":    {"password": "Musa6838h", "nombre": "Patricio Yañez",   "vendedor": "PATRICIO YAÑEZ MACHUCA"},
    "jhidalgo.mt":  {"password": "Musa6925m", "nombre": "Juan Hidalgo",     "vendedor": "JUAN HIDALGO NUÑEZ"},
    "jreyes.mt":    {"password": "Musa5374y", "nombre": "Juan Reyes",       "vendedor": "JUAN REYES AVILA"},
    "dtorres.mt":   {"password": "Musa2382a", "nombre": "Darllelis Torres", "vendedor": "DARLLELIS TORRES VELASQUEZ"},
    "gzambrano.mr":   {"password": "Musa5792v", "nombre": "Gedeon Zambrano",   "vendedor": "GEDEON ZAMBRANO MEZA"},
    "icolmenarez.mr": {"password": "Musa4893t", "nombre": "Ilen Colmenarez",   "vendedor": "ILEN COLMENAREZ"},
    "msanchez.mr":    {"password": "Musa6239y", "nombre": "Milangela Sanchez", "vendedor": "MILANGELA SANCHEZ"},
    "pcastillo.lc":   {"password": "Musa7777e", "nombre": "Pedro Castillo",    "vendedor": "PEDRO CASTILLO GONZALEZ"},
    "povalle.lc":     {"password": "Musa6436n", "nombre": "Patricio Ovalle",   "vendedor": "PATRICIO OVALLE QUEZADA"},
    "nrivero.lc":     {"password": "Musa2379d", "nombre": "Nelida Rivero",     "vendedor": "NELIDA RIVERO OCHOA"},
    "asepulveda.si":  {"password": "Musa2563v", "nombre": "Andres Sepulveda",  "vendedor": "ANDRES SEPULVEDA URRUTIA"},
    "ygonzalez.si":   {"password": "Musa9885x", "nombre": "Yanette Gonzalez",  "vendedor": "YANETTE GONZALEZ MARCANO"},
    "fflores.si":     {"password": "Musa3383t", "nombre": "Freddy Flores",     "vendedor": "FREDDY FLORES MIX"},
    "jlizama.cmd":    {"password": "Musa7354n", "nombre": "Javier Lizama",     "vendedor": "JAVIER LIZAMA CORNEJO"},
    "mguedeney.cmd":  {"password": "Musa5979v", "nombre": "Marcel Guedeney",   "vendedor": "MARCEL GUEDENEY ALLENDE"},
}

# ══════════════════════════════════════════════════════
#  DECORADOR: exige login para ver páginas
# ══════════════════════════════════════════════════════
def login_requerido(f):
    @wraps(f)
    def decorado(*args, **kwargs):
        if "usuario" not in session:
            return redirect(url_for("login"))
        if session["usuario"] not in GERENTES:
            # Cuenta eliminada de GERENTES (ej. alguien que se fue de la
            # empresa) -- cierra cualquier sesion ya abierta de inmediato,
            # en vez de esperar a que la cookie expire sola.
            session.clear()
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorado


# ══════════════════════════════════════════════════════
#  DECORADOR: exige que el usuario sea admin (ej. Actualizar datos)
# ══════════════════════════════════════════════════════
def admin_requerido(f):
    @wraps(f)
    def decorado(*args, **kwargs):
        if "usuario" not in session:
            return redirect(url_for("login"))
        if session["usuario"] not in GERENTES:
            session.clear()
            return redirect(url_for("login"))
        if not session.get("admin"):
            return jsonify({"ok": False, "msg": "No tienes permiso para esta accion."}), 403
        return f(*args, **kwargs)
    return decorado


# ══════════════════════════════════════════════════════
#  DECORADOR: admin de UN AREA especifica (Inventario o Adquisiciones)
#  -- permite que una cuenta con admin_inventario/admin_adquisiciones
#  (ver GERENTES) suba/gestione datos SOLO de su propia area, sin
#  heredar el admin global (que ademas desbloquea subir ventas, cargar
#  metas y gestionar vendedores de Comercial). Un admin global
#  (admin=True) sigue pudiendo usar estas rutas en cualquier area.
# ══════════════════════════════════════════════════════
def admin_area_requerido(area):
    def decorador(f):
        @wraps(f)
        def decorado(*args, **kwargs):
            if "usuario" not in session:
                return redirect(url_for("login"))
            if session["usuario"] not in GERENTES:
                session.clear()
                return redirect(url_for("login"))
            if not session.get("admin") and not session.get(f"admin_{area}"):
                return jsonify({"ok": False, "msg": "No tienes permiso para esta accion."}), 403
            return f(*args, **kwargs)
        return decorado
    return decorador


admin_inventario_requerido = admin_area_requerido("inventario")
admin_adquisiciones_requerido = admin_area_requerido("adquisiciones")


# ══════════════════════════════════════════════════════
#  DECORADOR: admin, o Jefe de Sucursal (ej. NE x Facturar -- cada uno
#  carga solo lo suyo, el filtrado real por sucursal lo hace cada ruta)
# ══════════════════════════════════════════════════════
def admin_o_jefe_sucursal_requerido(f):
    @wraps(f)
    def decorado(*args, **kwargs):
        if "usuario" not in session:
            return redirect(url_for("login"))
        if session["usuario"] not in GERENTES:
            session.clear()
            return redirect(url_for("login"))
        if not session.get("admin") and not session.get("sucursal") and not session.get("sucursal_ne"):
            return jsonify({"ok": False, "msg": "No tienes permiso para esta accion."}), 403
        return f(*args, **kwargs)
    return decorado


# ══════════════════════════════════════════════════════
#  ACCESO RESTRINGIDO: Inventario y Adquisiciones -- cada area tiene su
#  propio set de usuarios autorizados (antes era un solo set combinado;
#  separado 2026-08-29 para poder dar acceso a UNA sola de las dos
#  areas, ej. una cuenta solo de Adquisiciones y otra solo de
#  Inventario, pedido explicito del usuario). Para agregar a alguien
#  mas a una de las dos areas, sumarlo al set correspondiente -- no
#  hace falta tocar ninguna ruta individual.
# ══════════════════════════════════════════════════════
USUARIOS_INVENTARIO = {"dsepulveda@casamusa.cl", "caliaga@casamusa.cl"}
# 2026-09-11: se suma la gerencia (Enrique Musa, Mauricio Alvarado,
# Jorge Santana, Fernando Musa) a Adquisiciones y Forecast, pedido
# explicito del usuario.
USUARIOS_ADQUISICIONES = {
    "dsepulveda@casamusa.cl", "adquisiciones@casamusa.cl",
    "emusa@casamusa.cl", "malvarado@casamusa.cl",
    "jsantana@casamusa.cl", "fmusa@casamusa.cl",
    "director@casamusa.cl",
}
# Plan de Compra y Nivel de Servicio viven en Forecast y hasta el
# 2026-09-11 eran solo para dsepulveda; ahora los ve toda la gerencia.
# Forecast en si ya es de gerencia (ver PREFIJOS_SOLO_GERENCIA); este
# set es la restriccion adicional sobre esas pantallas, y se mantiene
# separado de USUARIOS_GERENCIA a proposito para poder volver a
# acotarlo sin tocar que areas ve cada uno.
USUARIOS_FORECAST = {
    "dsepulveda@casamusa.cl",
    "emusa@casamusa.cl", "malvarado@casamusa.cl",
    "jsantana@casamusa.cl", "fmusa@casamusa.cl",
    "director@casamusa.cl",
}

PREFIJOS_RESTRINGIDOS_INVENTARIO = (
    "/inventario", "/api/inventario",
    "/subir_inventario", "/api/subir_inventario",
    "/subir_datos_duros", "/api/subir_datos_duros",
    "/gestionar_productos_compra", "/api/gestionar_productos_compra",
    "/gestionar_prioridad", "/api/gestionar_prioridad",
    "/admin/actualizar_inventario",
)
PREFIJOS_RESTRINGIDOS_ADQUISICIONES = (
    "/adquisiciones", "/api/adquisiciones",
    "/subir_compras", "/api/subir_compras", "/api/subir_recepciones",
)
# Solicitudes de Control de Inventario: por ahora solo dsepulveda las prueba
# en musa360.cl (decision del usuario 2026-10-10). Para abrirlas, sumar aqui
# a C. Aliaga (ECI) y a los jefes de sucursal.
# 2026-10-13: se suma Catalina Aliaga (ECI), pedido del usuario.
# 2026-10-15: se suman E. Musa y F. Musa, que dan la aprobacion final (migracion 019).
USUARIOS_SOLICITUDES = {"dsepulveda@casamusa.cl", "caliaga@casamusa.cl", "emusa@casamusa.cl", "fmusa@casamusa.cl"}

# Logistica: la gerencia y Catalina Aliaga (pedido del usuario 2026-10-13).
# Antes estaba en PREFIJOS_SOLO_GERENCIA; ahora tiene su propio set, igual
# que Inventario/Adquisiciones.
USUARIOS_LOGISTICA = {
    "dsepulveda@casamusa.cl", "emusa@casamusa.cl", "fmusa@casamusa.cl",
    "malvarado@casamusa.cl", "jsantana@casamusa.cl", "caliaga@casamusa.cl",
    "director@casamusa.cl",
}
PREFIJOS_RESTRINGIDOS_LOGISTICA = ("/logistica", "/api/logistica")
# Editar los datos de una tarjeta de despacho (2026-12-21): Catalina Aliaga y David.
USUARIOS_DESPACHO_EDITAR = {"dsepulveda@casamusa.cl", "caliaga@casamusa.cl"}
PREFIJOS_RESTRINGIDOS_SOLICITUDES = ("/solicitudes", "/api/solicitudes")

# Cotizaciones (2026-10-13): por ahora solo la gerencia. Despues se abre a
# los vendedores (cada uno ve las suyas en Seguimiento).
USUARIOS_COTIZACIONES = {
    "dsepulveda@casamusa.cl", "emusa@casamusa.cl", "fmusa@casamusa.cl",
    "malvarado@casamusa.cl", "jsantana@casamusa.cl",
    "director@casamusa.cl",
}
PREFIJOS_RESTRINGIDOS_COTIZACIONES = (
    "/cotizaciones", "/api/cotizaciones", "/subir_cotizaciones", "/api/subir_cotizaciones",
)

# Analista IA (2026-10-16): partio solo con dsepulveda; desde 2026-10-23
# toda la gerencia (pedido del usuario). Misma lista que USUARIOS_GERENCIA.
USUARIOS_AGENTE = {
    "dsepulveda@casamusa.cl", "emusa@casamusa.cl", "fmusa@casamusa.cl",
    "malvarado@casamusa.cl", "jsantana@casamusa.cl",
    "director@casamusa.cl",
}
PREFIJOS_RESTRINGIDOS_AGENTE = ("/agente", "/api/agente")

# Finanzas > Proveedores (programa de pagos, migracion 026): por ahora solo
# dsepulveda (decision del usuario 2026-11-17). Para abrirla, sumar aqui.
USUARIOS_FINANZAS = {"dsepulveda@casamusa.cl"}
# Con "/" final a proposito: /finanzas a secas lo resuelve la ruta (al resto
# de la gerencia le sigue mostrando "en construccion").
PREFIJOS_RESTRINGIDOS_FINANZAS = ("/finanzas/", "/api/finanzas/")

# Ultima Linea (area propia, 2026-11-25): estado de resultado por sucursal con
# los sueldos del GG. Partio con dsepulveda y emusa; desde 2026-11-26 toda la
# gerencia (pedido del usuario). Misma lista que USUARIOS_GERENCIA.
USUARIOS_ULTIMA_LINEA = {
    "dsepulveda@casamusa.cl", "emusa@casamusa.cl", "fmusa@casamusa.cl",
    "malvarado@casamusa.cl", "jsantana@casamusa.cl",
    "director@casamusa.cl",
}
PREFIJOS_RESTRINGIDOS_ULTIMA_LINEA = ("/ultima_linea", "/api/ultima_linea")

# CRM de proyectos (migracion 027, 2026-11-26): piloto SOLO San Isidro
# (vendedores de CMD, SE y CANAL DIGITAL en vendedor_home, incluido Jorge
# Santana). La gerencia del CRM ve todo; cada vendedor del piloto ve solo
# lo suyo. Para abrirlo a otra sucursal: SUCURSALES_PILOTO en
# data_loader_crm_pg (y sus jefes ya estan en JEFE_SUCURSAL).
# 2026-11-27: se suma Marcelo Gatica (reemplaza a Freddy Flores en San Isidro) con la misma vista
# que Jorge, "tal cual como esta, despues lo depuramos" (pedido del usuario).
USUARIOS_CRM_GERENCIA = {"dsepulveda@casamusa.cl", "emusa@casamusa.cl", "jsantana@casamusa.cl", "mgatica.mp"}
# Cuentas de gerencia/canal que ademas venden con su nombre en el ERP.
CRM_VENDEDOR_DE_CUENTA = {
    "jsantana@casamusa.cl": "JORGE SANTANA ANABALON",
    "fmusa@casamusa.cl": "FERNANDO MUSA BOZZO",
    "eperez@casamusa.cl": "ELENNYS PEREZ GUEDEZ",
    "dsepulveda@casamusa.cl": "DAVID SEPULVEDA JIMENEZ",
}
PREFIJOS_CRM = ("/crm", "/api/crm")

# Cotizador (migracion 028, 2026-11-26): demo SOLO para dsepulveda (pedido del usuario,
# "para mostrar como quedaria"). Para abrirlo, sumar aqui.
USUARIOS_COTIZADOR = {"dsepulveda@casamusa.cl"}
PREFIJOS_RESTRINGIDOS_COTIZADOR = ("/cotizador", "/api/cotizador")
data_loader_crm_pg.CUENTAS_VENDEDOR = {
    **{g["vendedor"]: u for u, g in GERENTES.items() if g.get("vendedor")},
    **{v: u for u, v in CRM_VENDEDOR_DE_CUENTA.items()},
}


def _crm_perfil():
    """Que puede ver el usuario en el CRM, o None si no entra (ver data_loader_crm_pg)."""
    u = session.get("usuario")
    if not u:
        return None
    if u in USUARIOS_CRM_GERENCIA:
        return {"usuario": u, "ver_todo": True, "vendedor": CRM_VENDEDOR_DE_CUENTA.get(u), "sucursales": set()}
    if not data_loader_crm_pg.ACCESO_VENDEDORES:
        return None      # por ahora solo la gerencia del CRM (Jorge) usa la pantalla
    vendedor = session.get("vendedor") or CRM_VENDEDOR_DE_CUENTA.get(u)
    suc = session.get("sucursal")
    sucursales = set(suc if isinstance(suc, list) else [suc] if suc else []) & data_loader_crm_pg.SUCURSALES_PILOTO
    try:
        en_piloto = bool(vendedor) and data_loader_crm_pg.vendedor_en_piloto(vendedor)
    except Exception:
        en_piloto = False
    if not en_piloto and not sucursales:
        return None
    return {"usuario": u, "ver_todo": False, "vendedor": vendedor if en_piloto else None, "sucursales": sucursales}

PREFIJOS_RESTRINGIDOS_FORECAST_DSEPULVEDA = (
    "/forecast/plan_compra", "/api/forecast/plan_compras", "/api/forecast/compra_prioritarios",
    "/forecast/nivel_servicio", "/api/forecast/nivel_servicio",
    "/forecast/clasificacion", "/api/forecast/clasificacion",
    "/forecast/sugerido", "/api/forecast/sugerido",
)


@app.before_request
def _restringir_inventario_adquisiciones():
    path = request.path
    if path.startswith(PREFIJOS_RESTRINGIDOS_INVENTARIO):
        permitidos = USUARIOS_INVENTARIO
    elif path.startswith(PREFIJOS_RESTRINGIDOS_ADQUISICIONES):
        permitidos = USUARIOS_ADQUISICIONES
    elif path.startswith(PREFIJOS_RESTRINGIDOS_FORECAST_DSEPULVEDA):
        permitidos = USUARIOS_FORECAST
    elif path.startswith(PREFIJOS_RESTRINGIDOS_SOLICITUDES):
        permitidos = USUARIOS_SOLICITUDES
    elif path.startswith(PREFIJOS_RESTRINGIDOS_LOGISTICA):
        permitidos = USUARIOS_LOGISTICA
    elif path.startswith(PREFIJOS_RESTRINGIDOS_COTIZACIONES):
        permitidos = USUARIOS_COTIZACIONES
    elif path.startswith(PREFIJOS_RESTRINGIDOS_AGENTE):
        permitidos = USUARIOS_AGENTE
    elif path.startswith(PREFIJOS_RESTRINGIDOS_FINANZAS):
        permitidos = USUARIOS_FINANZAS
    elif path.startswith(PREFIJOS_RESTRINGIDOS_ULTIMA_LINEA):
        permitidos = USUARIOS_ULTIMA_LINEA
    elif path.startswith(PREFIJOS_RESTRINGIDOS_COTIZADOR):
        permitidos = USUARIOS_COTIZADOR
    else:
        return None
    if "usuario" not in session:
        return None  # el login_requerido/admin_requerido de la ruta se encarga del redirect a /login
    if session["usuario"] in permitidos:
        return None
    if path.startswith("/api/"):
        return jsonify({"ok": False, "msg": "No tienes acceso a esta sección."}), 403
    return redirect(url_for("inicio"))


# Seguimiento Metas/Ppto comparan venta real contra una meta/presupuesto
# fijado por vendedor o sucursal COMPLETOS -- para un perfil restringido
# solo por canal (ej. Elennys/E-commerce) eso compara "solo su venta de
# e-commerce" contra la meta de TODO el vendedor, mostrando practicamente
# siempre "100% atrasado" para cualquiera que no sea ella misma (y ella ni
# siquiera tiene meta propia cargada) -- probado en la practica, no una
# suposicion. Se oculta para cualquier cuenta con "canal" en sesion.
PREFIJOS_RESTRINGIDOS_CANAL = ("/metas", "/api/metas", "/ppto", "/api/ppto")


@app.before_request
def _restringir_metas_ppto_canal():
    if not request.path.startswith(PREFIJOS_RESTRINGIDOS_CANAL):
        return None
    if "usuario" not in session or not session.get("canal"):
        return None
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "msg": "No disponible para este perfil."}), 403
    return redirect(url_for("inicio"))


# Gerencia (pedido explicito del usuario, NO es lo mismo que
# admin=True -- fmusa y malvarado son gerencia pero no admin, y no hay
# ninguna cuenta admin=True que no sea gerencia): estas 5 ven todas las
# areas. Cualquier otra cuenta (Jefe de Sucursal, E-commerce, etc) solo
# ve Comercial -- ni siquiera las areas "en construccion" (Finanzas/
# Logistica/Bodega/Forecast/Tareas). Adquisiciones e Inventario tienen
# ademas su propio set mas arriba (USUARIOS_ADQUISICIONES/
# USUARIOS_INVENTARIO): estar en gerencia no basta para entrar ahi.
USUARIOS_GERENCIA = {
    "dsepulveda@casamusa.cl", "emusa@casamusa.cl", "fmusa@casamusa.cl",
    "malvarado@casamusa.cl", "jsantana@casamusa.cl",
    "director@casamusa.cl",
}

PREFIJOS_SOLO_GERENCIA = ("/finanzas", "/bodega", "/forecast", "/api/forecast")

# Resumen diario (2026-12-19): lo ve toda la gerencia (y el Director) al
# entrar, el mismo para todos y con montos de compras (pedido del usuario).
USUARIOS_RESUMEN_DIARIO = set(USUARIOS_GERENCIA)
PREFIJOS_RESUMEN_DIARIO = ("/gerencia/resumen", "/api/gerencia/resumen")


# Cuenta de vendedor: solo estas rutas, todo lo demas redirige a su Vta
# del Mes (su pantalla de inicio). Lista blanca (no negra) a proposito: una pantalla nueva del
# dashboard queda cerrada para el vendedor hasta que se agregue aqui.
PREFIJOS_PERMITIDOS_VENDEDOR = (
    # /api/filtros_vta_acum: las opciones de filtro de Vta del Mes salen
    # de ahi; la pantalla Vta Acumulada en si NO esta permitida.
    "/api/filtros_vta_acum",
    "/vta_mes_mg", "/api/vta_mes_mg",
    "/api/fecha_corte", "/api/estado_datos", "/api/ping",
    "/login", "/logout", "/static/",
    # CRM de proyectos: la ruta misma revisa que el vendedor este en el piloto.
    "/crm", "/api/crm",
    # Agendar despachos (2026-12-18): cada vendedor agenda y ve los suyos.
    "/despachos", "/api/despachos",
)


# Categorias de Vta del Mes que el vendedor no ve (Proveedor sale como
# codigo de proveedor, no le sirve).
CATEGORIAS_OCULTAS_VENDEDOR = ("proveedor",)


@app.before_request
def _restringir_vendedor():
    if "usuario" not in session or not session.get("vendedor"):
        return None
    if request.path.startswith(PREFIJOS_PERMITIDOS_VENDEDOR):
        return None
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "msg": "No disponible para este perfil."}), 403
    return redirect(url_for("vta_mes_mg"))


@app.before_request
def _restringir_areas_no_comercial():
    if not request.path.startswith(PREFIJOS_SOLO_GERENCIA):
        return None
    if "usuario" not in session or session["usuario"] in USUARIOS_GERENCIA:
        return None
    return redirect(url_for("inicio"))


# ══════════════════════════════════════════════════════
#  Variables disponibles en todos los templates
# ══════════════════════════════════════════════════════
@app.context_processor
def inject_es_admin():
    suc = session.get("sucursal")
    # Si son varias sucursales combinadas (ej. Express = ["CH","MP"]),
    # el badge muestra el nombre del perfil, no la lista cruda.
    suc_label = session.get("nombre") if isinstance(suc, list) else suc
    canal_label = session.get("nombre") if session.get("canal") else None
    return {
        "es_admin": session.get("admin", False),
        # OR con el admin global -- una cuenta admin=True (dsepulveda,
        # emusa, jsantana) sigue viendo los botones de gestion de datos
        # de cualquier area, ademas de las cuentas admin_inventario/
        # admin_adquisiciones especificas de esa area.
        "es_admin_inventario":    session.get("admin", False) or session.get("admin_inventario", False),
        "es_admin_adquisiciones": session.get("admin", False) or session.get("admin_adquisiciones", False),
        # Selector "Datos al" (fecha de corte) solo tiene sentido en
        # Comercial -- Inventario/Adquisiciones/Finanzas/Logistica/
        # Bodega/Forecast/Tareas no usan este mecanismo. Cualquier ruta
        # que NO caiga en esos prefijos ya restringidos es Comercial.
        "es_pantalla_comercial": not request.path.startswith(
            PREFIJOS_RESTRINGIDOS_INVENTARIO + PREFIJOS_RESTRINGIDOS_ADQUISICIONES + PREFIJOS_SOLO_GERENCIA
            + PREFIJOS_RESTRINGIDOS_SOLICITUDES + PREFIJOS_RESTRINGIDOS_LOGISTICA
            + PREFIJOS_RESTRINGIDOS_COTIZACIONES + PREFIJOS_RESTRINGIDOS_AGENTE
            + PREFIJOS_RESTRINGIDOS_FINANZAS + PREFIJOS_RESTRINGIDOS_ULTIMA_LINEA + PREFIJOS_CRM
            + PREFIJOS_RESTRINGIDOS_COTIZADOR + ("/despachos",) + PREFIJOS_RESUMEN_DIARIO
        ),
        # Resumen de Adquisiciones tiene su propio "Datos al", separado
        # del de Ventas (ver _fecha_corte_adq_sesion()).
        "es_pantalla_fecha_adq": request.path == "/adquisiciones",
        # Distinto de es_admin_inventario: ese es "puede gestionar datos
        # del area", este es "puede ejecutar /admin/actualizar_inventario",
        # que exige estar en USUARIOS_INVENTARIO. Una cuenta admin global
        # sin Inventario (ej. la gerencia con acceso a Forecast) veia el
        # boton "Actualizar Inventario" del Plan de Compra y recibia 403
        # al apretarlo.
        "puede_actualizar_inventario": session.get("usuario") in USUARIOS_INVENTARIO,
        "sucursal_sesion": suc_label,
        "canal_sesion": canal_label,
        # Jefe de Sucursal real, o un perfil sin sucursal general que
        # de todos modos tiene su propia fila de NE (ej. Elennys/
        # E-commerce bajo "CANAL DIGITAL") -- ver _sucursal_ne_forzada().
        "puede_cargar_ne": bool(session.get("sucursal") or session.get("sucursal_ne")),
        # Cuenta de vendedor: menu con solo sus dos pantallas, sin
        # filtros de sucursal/vendedor y sin columnas de margen.
        "es_vendedor": bool(session.get("vendedor")),
        # Logistica completa (agendar + gestion + indicadores); el resto
        # solo ve agendar + sus despachos (ver _logistica_sidebar.html).
        "es_logistica": session.get("usuario") in USUARIOS_LOGISTICA,
        "puede_ver_cotizaciones": session.get("usuario") in USUARIOS_COTIZACIONES,
        "puede_ver_agente": session.get("usuario") in USUARIOS_AGENTE,
        "puede_ver_crm": _crm_perfil() is not None,
    }


def _sucursal_forzada():
    """Sucursal a la que esta atado el usuario logueado (Jefe de Sucursal),
    o None si ve todo el dashboard sin restriccion."""
    return session.get("sucursal")


def _canal_forzado():
    """Canales de venta (tipo_venta) a los que esta atado el usuario
    logueado (ej. E-commerce), o None si ve todos los canales sin
    restriccion. Mismo mecanismo que _sucursal_forzada()."""
    return session.get("canal")


def _vendedor_forzado():
    """Vendedor al que esta atada una cuenta de vendedor (ver GERENTES),
    o None. Solo ve su propia venta, en todas las sucursales donde haya
    vendido -- por eso NO se combina con _sucursal_forzada()."""
    return session.get("vendedor")


def _sin_margen(datos):
    """Quita del JSON todo dato de margen (mg_*, pct_mg*, utilidad*)
    para las cuentas de vendedor -- no basta con esconder la columna en
    pantalla, el dato no debe llegar al navegador."""
    if isinstance(datos, dict):
        return {k: _sin_margen(v) for k, v in datos.items()
                if not (k.startswith(("mg", "pct_mg", "utilidad")))}
    if isinstance(datos, list):
        return [_sin_margen(v) for v in datos]
    return datos


def _sucursal_ne_forzada():
    """Sucursal a usar SOLO para NE x Facturar -- session["sucursal"]
    para un Jefe de Sucursal real, o session["sucursal_ne"] para un
    perfil sin sucursal general (ej. Elennys/E-commerce, cuya fila de
    NE vive bajo "CANAL DIGITAL" en vendedor_home aunque sus reportes
    de Comercial no esten restringidos por sucursal)."""
    return session.get("sucursal") or session.get("sucursal_ne")


def _fecha_corte_adq_sesion():
    """Fecha de corte del selector "Datos al" de Adquisiciones, o None.
    Separada de la de Ventas a proposito (pedido del usuario 2026-10-10):
    mover una no mueve la otra."""
    valor = session.get("fecha_corte_adq")
    return date.fromisoformat(valor) if valor else None


def _fecha_corte_sesion():
    """Fecha de corte manual elegida por el usuario (selector "Datos al"),
    o None si no eligio ninguna -- en ese caso cada get_*_pg cae en su
    comportamiento normal (ultima fecha real cargada). Mismo mecanismo
    de override por sesion que _sucursal_forzada()/_canal_forzado(),
    pedido explicito del usuario 2026-09-02 para poder ver el dashboard
    "como se veia" en una fecha anterior a la ultima carga (ej. seguir
    viendo el 31-08 aunque ya se haya subido el 01-09)."""
    valor = session.get("fecha_corte")
    return date.fromisoformat(valor) if valor else None


# ══════════════════════════════════════════════════════
#  HEALTHCHECK (Fase 0 Vercel+Supabase: prueba conexion a Postgres)
# ══════════════════════════════════════════════════════
@app.route("/api/ping", methods=["GET"])
def ping():
    try:
        import db
        resultado = db.query_one("SELECT now() AS hora_servidor")
        return jsonify({"ok": True, "hora_servidor": str(resultado["hora_servidor"])})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


# ══════════════════════════════════════════════════════
#  AUTENTICACIÓN
# ══════════════════════════════════════════════════════
@app.route("/", methods=["GET"])
def index():
    if "usuario" in session:
        return redirect(url_for("inicio"))
    return redirect(url_for("login"))


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        email    = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        gerente  = GERENTES.get(email)
        if gerente and gerente["password"] == password:
            session["usuario"]  = email
            session["nombre"]   = gerente["nombre"]
            session["admin"]    = gerente.get("admin", False)
            session["admin_inventario"]    = gerente.get("admin_inventario", False)
            session["admin_adquisiciones"] = gerente.get("admin_adquisiciones", False)
            session["sucursal"] = gerente.get("sucursal")
            session["canal"]    = gerente.get("canal")
            session["sucursal_ne"] = gerente.get("sucursal_ne")
            session["vendedor"] = gerente.get("vendedor")
            if session["vendedor"]:
                return redirect(url_for("vta_mes_mg"))
            if email in USUARIOS_RESUMEN_DIARIO:
                return redirect(url_for("gerencia_resumen"))
            return redirect(url_for("inicio"))
        error = "Correo o contraseña incorrectos."
    return render_template("login.html", error=error)


# ══════════════════════════════════════════════════════
#  AREAS — landing de todos los reportes de Casa Musa
#  Para agregar una nueva area con contenido real: crear sus rutas
#  propias y cambiar "activo" a True aqui.
# ══════════════════════════════════════════════════════
AREAS = [
    {"slug": "comercial",     "nombre": "Comercial",     "icono": "🛒", "url": "/resumen",       "activo": True},
    {"slug": "adquisiciones", "nombre": "Adquisiciones", "icono": "📦", "url": "/adquisiciones", "activo": True},
    {"slug": "finanzas",      "nombre": "Finanzas",      "icono": "💰", "url": "/finanzas",      "activo": False},
    {"slug": "inventario",    "nombre": "Inventario",    "icono": "🗄️", "url": "/inventario",    "activo": True},
    {"slug": "logistica",     "nombre": "Logística",     "icono": "🚚", "url": "/logistica/gestion", "activo": True},
    {"slug": "bodega",        "nombre": "Bodega",        "icono": "🏭", "url": "/bodega",        "activo": False},
    {"slug": "forecast",      "nombre": "Forecast",      "icono": "🔮", "url": "/forecast",      "activo": True},
    {"slug": "solicitudes",   "nombre": "Solicitudes de Inventario", "icono": "📝", "url": "/solicitudes",   "activo": True},
    {"slug": "ultima_linea",  "nombre": "Última Línea",  "icono": "📊", "url": "/ultima_linea",  "activo": True},
    # CRM de proyectos (2026-11-26): area propia, no dentro de Comercial (pedido del usuario).
    {"slug": "crm",           "nombre": "CRM Proyectos", "icono": "🤝", "url": "/crm",           "activo": True},
    {"slug": "cotizador",     "nombre": "Cotizador",     "icono": "🧾", "url": "/cotizador",     "activo": True},
]


@app.route("/inicio")
@login_requerido
def inicio():
    usuario = session.get("usuario")
    puede_crm = _crm_perfil() is not None
    if usuario not in USUARIOS_GERENCIA:
        # No es gerencia (Jefe de Sucursal, E-commerce, etc) -- ve
        # Comercial siempre, ni siquiera como tile deshabilitado
        # (pedido explicito), mas Inventario/Adquisiciones si tiene
        # acceso especifico a esa area (cuentas admin_inventario/
        # admin_adquisiciones, ver USUARIOS_INVENTARIO/USUARIOS_ADQUISICIONES).
        areas_visibles = [
            a for a in AREAS
            if a["slug"] in ("comercial", "logistica")
            or (a["slug"] == "solicitudes" and usuario in USUARIOS_SOLICITUDES)
            or (a["slug"] == "inventario" and usuario in USUARIOS_INVENTARIO)
            or (a["slug"] == "adquisiciones" and usuario in USUARIOS_ADQUISICIONES)
            or (a["slug"] == "ultima_linea" and usuario in USUARIOS_ULTIMA_LINEA)
            or (a["slug"] == "crm" and puede_crm)
            or (a["slug"] == "cotizador" and usuario in USUARIOS_COTIZADOR)
        ]
    else:
        areas_visibles = [
            a for a in AREAS
            if a["slug"] not in ("inventario", "adquisiciones", "forecast", "solicitudes", "logistica", "ultima_linea", "crm", "cotizador")
            or (a["slug"] == "solicitudes" and usuario in USUARIOS_SOLICITUDES)
            or (a["slug"] == "logistica" and usuario in USUARIOS_LOGISTICA)
            or (a["slug"] == "inventario" and usuario in USUARIOS_INVENTARIO)
            or (a["slug"] == "adquisiciones" and usuario in USUARIOS_ADQUISICIONES)
            or (a["slug"] == "forecast" and usuario in USUARIOS_FORECAST)
            or (a["slug"] == "ultima_linea" and usuario in USUARIOS_ULTIMA_LINEA)
            or (a["slug"] == "crm" and puede_crm)
            or (a["slug"] == "cotizador" and usuario in USUARIOS_COTIZADOR)
        ]
    # Finanzas: activa solo para USUARIOS_FINANZAS; el resto de la gerencia
    # la sigue viendo como "en construccion".
    if usuario in USUARIOS_FINANZAS:
        areas_visibles = [dict(a, activo=True) if a["slug"] == "finanzas" else a for a in areas_visibles]
    # Logistica (2026-12-18): todos entran a agendar despachos; solo
    # USUARIOS_LOGISTICA ve ademas Gestion e Indicadores.
    if usuario not in USUARIOS_LOGISTICA:
        areas_visibles = [dict(a, url="/despachos/agendar") if a["slug"] == "logistica" else a for a in areas_visibles]
    return render_template("inicio.html", areas=areas_visibles, session_nombre=session.get("nombre"),
                           ver_resumen_diario=usuario in USUARIOS_RESUMEN_DIARIO)


# ══════════════════════════════════════════════════════
#  RESUMEN DIARIO DE LA GERENCIA (2026-12-19)
#  Lo primero que ve la gerencia al entrar. Ver data_loader_resumen_gerencia.
# ══════════════════════════════════════════════════════
@app.route("/gerencia/resumen")
@login_requerido
def gerencia_resumen():
    if session.get("usuario") not in USUARIOS_RESUMEN_DIARIO:
        return redirect(url_for("inicio"))
    return render_template("gerencia_resumen.html", active="gerencia_resumen",
                           session_nombre=session.get("nombre"),
                           puede_recalcular=session.get("usuario") == "dsepulveda@casamusa.cl")


@app.route("/api/gerencia/resumen")
@login_requerido
def api_gerencia_resumen():
    if session.get("usuario") not in USUARIOS_RESUMEN_DIARIO:
        return jsonify({"error": "Sin acceso"}), 403
    forzar = request.args.get("forzar") == "1" and session.get("usuario") == "dsepulveda@casamusa.cl"
    try:
        return app.response_class(
            json.dumps(data_loader_resumen_gerencia.obtener(forzar=forzar), default=str, ensure_ascii=False),
            mimetype="application/json")
    except Exception as e:
        app.logger.exception("resumen gerencia")
        return jsonify({"error": f"No se pudo armar el resumen: {e}"}), 500


def _area_en_construccion(slug):
    area = next(a for a in AREAS if a["slug"] == slug)
    return render_template("area_construccion.html", area_nombre=area["nombre"], area_icono=area["icono"])


@app.route("/adquisiciones")
@login_requerido
def adquisiciones():
    return render_template("adquisiciones_resumen.html",
                           active="adquisiciones_resumen",
                           session_nombre=session.get("nombre"))


@app.route("/api/adquisiciones/resumen")
@login_requerido
def api_adquisiciones_resumen():
    try:
        tipo = request.args.get("tipo", "") or None
        if USAR_POSTGRES_ADQUISICIONES:
            return jsonify(data_loader_adquisiciones_pg.get_resumen_combinado_pg(tipo, fecha_corte=_fecha_corte_adq_sesion()))
        return jsonify(data_loader_adquisiciones.get_resumen(tipo))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/adquisiciones/por_mes")
@login_requerido
def api_adquisiciones_por_mes():
    try:
        tipo = request.args.get("tipo", "") or None
        if USAR_POSTGRES_ADQUISICIONES:
            return jsonify(data_loader_adquisiciones_pg.get_por_mes_combinado_pg(tipo, fecha_corte=_fecha_corte_adq_sesion()))
        return jsonify(data_loader_adquisiciones.get_compras_por_mes(tipo))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/adquisiciones/abastecimiento")
@login_requerido
def api_adquisiciones_abastecimiento():
    """Costo de venta vs Comprado vs Recibido por proveedor -- el KPI de
    sobreabastecimiento. Solo Postgres: cruza ventas con compras y
    recepciones, y los Excel locales del modo antiguo no tienen las
    tres fuentes juntas."""
    if not USAR_POSTGRES_ADQUISICIONES:
        return jsonify({"error": "Este indicador necesita Postgres (USAR_POSTGRES_ADQUISICIONES=1)."}), 503
    try:
        datos = data_loader_adquisiciones_pg.get_abastecimiento_proveedor_pg(fecha_corte=_fecha_corte_adq_sesion())
        # El inventario por sucursal viaja en la misma respuesta: es la
        # comprobacion independiente del mismo fenomeno y se muestra en
        # la misma pantalla, no vale la pena un segundo viaje a Oregon.
        datos["inventario"] = data_loader_adquisiciones_pg.get_inventario_por_sucursal_pg()
        return jsonify(datos)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/adquisiciones/stock_detenido")
@login_requerido
def adquisiciones_stock_detenido():
    return render_template("adquisiciones_stock_detenido.html",
                           active="adquisiciones_stock_detenido",
                           session_nombre=session.get("nombre"))


@app.route("/api/adquisiciones/stock_detenido")
@login_requerido
def api_adquisiciones_stock_detenido():
    """Productos con stock parado, para gestionar devoluciones. Solo
    Postgres: cruza inventario con ventas y el maestro de productos, y
    los Excel locales del modo antiguo no tienen las tres cosas."""
    if not USAR_POSTGRES_ADQUISICIONES:
        return jsonify({"error": "Este indicador necesita Postgres (USAR_POSTGRES_ADQUISICIONES=1)."}), 503
    try:
        meses = request.args.get("meses", type=int) or data_loader_adquisiciones_pg.MESES_COBERTURA_DETENIDO
        proveedor = request.args.get("proveedor", "") or None
        return jsonify(data_loader_adquisiciones_pg.get_stock_detenido_pg(meses, proveedor))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/adquisiciones/stock_detenido/exportar")
@login_requerido
def api_adquisiciones_stock_detenido_exportar():
    """El Excel es el entregable: es lo que se lleva a la reunion con el
    proveedor."""
    if not USAR_POSTGRES_ADQUISICIONES:
        return jsonify({"error": "Este indicador necesita Postgres."}), 503
    try:
        meses = request.args.get("meses", type=int) or data_loader_adquisiciones_pg.MESES_COBERTURA_DETENIDO
        proveedor = request.args.get("proveedor", "") or None
        buffer = data_loader_adquisiciones_pg.exportar_stock_detenido_excel_pg(meses, proveedor)
        nombre = f"Stock_Detenido_{meses}m.xlsx"
        return send_file(
            buffer,
            as_attachment=True,
            download_name=nombre,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/adquisiciones/pedidos_sin_vender")
@login_requerido
def adquisiciones_pedidos_sin_vender():
    return render_template("adquisiciones_pedidos_sin_vender.html",
                           active="adquisiciones_pedidos_sin_vender",
                           session_nombre=session.get("nombre"))


def _params_pedidos_sin_vender():
    """Los tres parametros de la pantalla, leidos igual para los datos y
    para el Excel -- si se leyeran distinto, el archivo no coincidiria
    con lo que se esta viendo."""
    dias = request.args.get("dias", type=int) or data_loader_adquisiciones_pg.DIAS_RECEPCION_RECIENTE
    umbral = (request.args.get("umbral", type=float) or 0.0) / 100.0
    tipo = request.args.get("tipo", "PEDIDO") or None
    proveedor = request.args.get("proveedor", "") or None
    sucursal = request.args.get("sucursal", "") or None
    return dias, umbral, tipo, proveedor, sucursal


@app.route("/api/adquisiciones/pedidos_sin_vender")
@login_requerido
def api_adquisiciones_pedidos_sin_vender():
    if not USAR_POSTGRES_ADQUISICIONES:
        return jsonify({"error": "Este indicador necesita Postgres (USAR_POSTGRES_ADQUISICIONES=1)."}), 503
    try:
        return jsonify(data_loader_adquisiciones_pg.get_pedidos_sin_vender_pg(*_params_pedidos_sin_vender()))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/adquisiciones/pedidos_sin_vender/exportar")
@login_requerido
def api_adquisiciones_pedidos_sin_vender_exportar():
    if not USAR_POSTGRES_ADQUISICIONES:
        return jsonify({"error": "Este indicador necesita Postgres."}), 503
    try:
        dias, umbral, tipo, proveedor, sucursal = _params_pedidos_sin_vender()
        buffer = data_loader_adquisiciones_pg.exportar_pedidos_sin_vender_excel_pg(
            dias, umbral, tipo, proveedor, sucursal)
        nombre = f"Pedidos_Sin_Vender_{tipo or 'Todos'}_{dias}d.xlsx"
        return send_file(
            buffer,
            as_attachment=True,
            download_name=nombre,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/adquisiciones/proveedores")
@login_requerido
def adquisiciones_proveedores():
    return render_template("adquisiciones_proveedores.html",
                           active="adquisiciones_proveedores",
                           session_nombre=session.get("nombre"))


@app.route("/api/adquisiciones/por_proveedor")
@login_requerido
def api_adquisiciones_por_proveedor():
    try:
        tipo = request.args.get("tipo", "") or None
        if USAR_POSTGRES_ADQUISICIONES:
            return jsonify(data_loader_adquisiciones_pg.get_por_proveedor_combinado_pg(tipo))
        return jsonify(data_loader_adquisiciones.get_compras_por_proveedor(tipo))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/adquisiciones/pedido")
@login_requerido
def adquisiciones_pedido():
    return render_template("adquisiciones_por_tipo.html",
                           active="adquisiciones_pedido",
                           tipo_compra="PEDIDO",
                           titulo="Compras a Pedido",
                           session_nombre=session.get("nombre"))


@app.route("/adquisiciones/stock")
@login_requerido
def adquisiciones_stock():
    return render_template("adquisiciones_por_tipo.html",
                           active="adquisiciones_stock",
                           tipo_compra="STOCK",
                           titulo="Compras para Stock",
                           session_nombre=session.get("nombre"))


@app.route("/adquisiciones/lead_time")
@login_requerido
def adquisiciones_lead_time():
    return render_template("adquisiciones_lead_time.html",
                           active="adquisiciones_lead_time",
                           session_nombre=session.get("nombre"))


@app.route("/api/adquisiciones/lead_time")
@login_requerido
def api_adquisiciones_lead_time():
    try:
        if USAR_POSTGRES_ADQUISICIONES:
            return jsonify(data_loader_adquisiciones_pg.get_lead_time_combinado_pg())
        return jsonify(data_loader_adquisiciones.get_lead_time_por_proveedor())
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/adquisiciones/otif")
@login_requerido
def adquisiciones_otif():
    return render_template("adquisiciones_otif.html",
                           active="adquisiciones_otif",
                           session_nombre=session.get("nombre"))


@app.route("/api/adquisiciones/otif")
@login_requerido
def api_adquisiciones_otif():
    try:
        if USAR_POSTGRES_ADQUISICIONES:
            return jsonify(data_loader_adquisiciones_pg.get_cumplimiento_combinado_pg())
        return jsonify(data_loader_adquisiciones.get_cumplimiento_por_proveedor())
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/finanzas")
@login_requerido
def finanzas():
    if session.get("usuario") not in USUARIOS_FINANZAS:
        return _area_en_construccion("finanzas")
    return redirect(url_for("finanzas_proveedores"))


# ══════════════════════════════════════════════════════
#  FINANZAS > PROVEEDORES — programa de pagos (migracion 026)
#  Fuente: informe SAP "Pago a Proveedores", subido desde la pantalla.
# ══════════════════════════════════════════════════════
@app.route("/finanzas/proveedores")
@login_requerido
def finanzas_proveedores():
    return render_template("finanzas_proveedores.html", active="finanzas_proveedores",
                           columnas=data_loader_finanzas_pg.COLUMNAS_SAP,
                           session_nombre=session.get("nombre"))


@app.route("/ultima_linea")
@login_requerido
def ultima_linea():
    return render_template("ultima_linea.html", active="ultima_linea_panel",
                           session_nombre=session.get("nombre"))


@app.route("/api/ultima_linea")
@login_requerido
def api_ultima_linea():
    try:
        return jsonify({"ok": True, **data_loader_ultima_linea_pg.get_panel(
            escenario=request.args.get("escenario") or "real",
            periodo=request.args.get("periodo") or "prom",
            reparto=request.args.get("reparto") or "margen",
            con_ne=request.args.get("ne", "1") != "0")})
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)}), 500


# ══════════════════════════════════════════════════════
#  CRM DE PROYECTOS (migracion 027, piloto San Isidro)
# ══════════════════════════════════════════════════════
def _crm_requerido(f):
    @wraps(f)
    def decorado(*args, **kwargs):
        perfil = _crm_perfil()
        if perfil is None:
            if request.path.startswith("/api/"):
                return jsonify({"ok": False, "msg": "No tienes acceso al CRM."}), 403
            return redirect(url_for("vta_mes_mg" if session.get("vendedor") else "inicio"))
        return f(perfil, *args, **kwargs)
    return decorado


def _crm_json(funcion, *args, **kwargs):
    try:
        return jsonify({"ok": True, **funcion(*args, **kwargs)})
    except PermissionError as e:
        return jsonify({"ok": False, "msg": str(e)}), 403
    except ValueError as e:
        return jsonify({"ok": False, "msg": str(e)}), 400
    except Exception as e:
        app.logger.exception("CRM fallo")
        return jsonify({"ok": False, "msg": f"Error: {e}"}), 500


@app.route("/crm")
@login_requerido
@_crm_requerido
def crm(perfil):
    return render_template("crm.html", active="crm", session_nombre=session.get("nombre"),
                           crm_gerencia=perfil["ver_todo"], crm_vendedor=perfil.get("vendedor"))


@app.route("/api/crm/oportunidades")
@login_requerido
@_crm_requerido
def api_crm_oportunidades(perfil):
    return _crm_json(data_loader_crm_pg.listar_pg, perfil)


@app.route("/api/crm/oportunidad/<int:op_id>", methods=["GET", "POST"])
@login_requerido
@_crm_requerido
def api_crm_oportunidad(perfil, op_id):
    if request.method == "POST":
        return _crm_json(data_loader_crm_pg.actualizar_pg, op_id, perfil,
                         request.get_json(silent=True) or {}, session.get("usuario"))
    d = data_loader_crm_pg.detalle_pg(op_id, perfil)
    if d is None:
        return jsonify({"ok": False, "msg": "No existe o no tienes acceso."}), 404
    return jsonify({"ok": True, "oportunidad": d})


@app.route("/api/crm/oportunidad/<int:op_id>/gestion", methods=["POST"])
@login_requerido
@_crm_requerido
def api_crm_gestion(perfil, op_id):
    return _crm_json(data_loader_crm_pg.registrar_gestion_pg, op_id, perfil,
                     request.get_json(silent=True) or {}, session.get("usuario"))


@app.route("/api/crm/alertas")
@login_requerido
@_crm_requerido
def api_crm_alertas(perfil):
    return _crm_json(lambda: {"alertas": data_loader_crm_pg.alertas_pg(perfil),
                              "alertas_clientes": data_loader_crm_clientes_pg.alertas_pg(perfil)})


@app.route("/api/crm/alertas/conteo")
@login_requerido
@_crm_requerido
def api_crm_alertas_conteo(perfil):
    def contar():
        n = data_loader_crm_pg.conteo_alertas_pg(perfil)
        try:
            # De clientes la campana cuenta solo lo escalado (nivel 1+) y los compromisos vencidos;
            # el resto (cientos de "dejo de comprar" nivel 0) se ve en la pestaña Alertas.
            n += sum(1 for a in data_loader_crm_clientes_pg.alertas_pg(perfil)
                     if a["para_mi"] and (a["nivel"] >= 1 or a["motivo"] == "compromiso_vencido"))
        except Exception as e:      # la campana nunca debe romper la pagina
            app.logger.warning("CRM clientes: conteo fallo: %s", e)
        return {"n": n}
    return _crm_json(contar)


# ── CRM: mirada de clientes (migracion 029). La de cotizaciones sigue igual. ──
@app.route("/api/crm/clientes")
@login_requerido
@_crm_requerido
def api_crm_clientes(perfil):
    return _crm_json(data_loader_crm_clientes_pg.listar_pg, perfil)


@app.route("/api/crm/cliente/<cc>", methods=["GET", "POST"])
@login_requerido
@_crm_requerido
def api_crm_cliente(perfil, cc):
    if request.method == "POST":
        return _crm_json(data_loader_crm_clientes_pg.actualizar_pg, cc[:40], perfil,
                         request.get_json(silent=True) or {}, session.get("usuario"))
    d = data_loader_crm_clientes_pg.ficha_pg(cc[:40], perfil)
    if d is None:
        return jsonify({"ok": False, "msg": "Cliente fuera de la cartera o sin acceso."}), 404
    return jsonify({"ok": True, "cliente": d})


@app.route("/api/crm/cliente/<cc>/gestion", methods=["POST"])
@login_requerido
@_crm_requerido
def api_crm_cliente_gestion(perfil, cc):
    return _crm_json(data_loader_crm_clientes_pg.registrar_gestion_pg, cc[:40], perfil,
                     request.get_json(silent=True) or {}, session.get("usuario"))


@app.route("/api/crm/resumen")
@login_requerido
@_crm_requerido
def api_crm_resumen(perfil):
    if not perfil["ver_todo"]:
        return jsonify({"ok": False, "msg": "Solo para la gerencia."}), 403
    return _crm_json(data_loader_crm_pg.resumen_pg, perfil)


@app.route("/api/crm/sincronizar", methods=["POST"])
@admin_requerido
def api_crm_sincronizar():
    return _crm_json(data_loader_crm_pg.sincronizar_pg)


# ══════════════════════════════════════════════════════
#  COTIZADOR (migracion 028, demo solo dsepulveda)
# ══════════════════════════════════════════════════════
def _cotizador_sucursal():
    """Bodega cuyo stock ve primero el usuario: la de su sucursal (jefe) o la de vendedor_home
    (vendedor); None = todas (gerencia)."""
    suc = session.get("sucursal")
    if isinstance(suc, list):
        suc = suc[0] if suc else None
    if not suc and session.get("usuario") in USUARIOS_GERENCIA:
        return None      # la gerencia parte viendo todas las sucursales (puede elegir una)
    if not suc and (session.get("vendedor") or CRM_VENDEDOR_DE_CUENTA.get(session.get("usuario"))):
        v = session.get("vendedor") or CRM_VENDEDOR_DE_CUENTA.get(session.get("usuario"))
        try:
            suc = data_loader_crm_pg.sucursales_vendedores().get(v)
        except Exception:
            suc = None
    return data_loader_cotizador_pg.BODEGA_DE_SUCURSAL.get(suc) if suc else None


@app.route("/cotizador")
@login_requerido
def cotizador():
    return render_template("cotizador.html", active="cotizador", session_nombre=session.get("nombre"),
                           listas=data_loader_cotizador_pg.LISTAS, lista_defecto=data_loader_cotizador_pg.LISTA_DEFECTO,
                           sucursales=data_loader_cotizador_pg.SUCURSALES_STOCK, sucursal_defecto=_cotizador_sucursal())


@app.route("/api/cotizador/reconocer", methods=["POST"])
@login_requerido
def api_cotizador_reconocer():
    d = request.get_json(silent=True) or {}
    texto = (d.get("texto") or "")[:60000]
    # Pantallazo o PDF del pedido (2026-12-02): llega en base64, ya achicado en el navegador.
    imagen, mime = None, (d.get("mime") or "").lower()
    if d.get("imagen"):
        import base64
        try:
            imagen = base64.b64decode(d["imagen"].split(",")[-1], validate=True)
        except Exception:
            return jsonify({"ok": False, "msg": "No se pudo leer la imagen. Vuelve a pegarla."}), 400
        if len(imagen) > 4_000_000:
            return jsonify({"ok": False, "msg": "La imagen pesa más de 4 MB. Recórtala o pega solo la parte del pedido."}), 400
        if mime not in data_loader_cotizador_pg.MIMES_IMAGEN:
            return jsonify({"ok": False, "msg": "Formato no soportado: usa PNG, JPG, WEBP o PDF."}), 400
    if not texto.strip() and not imagen:
        return jsonify({"ok": False, "msg": "Pega el pantallazo, la lista o el correo del cliente."}), 400
    try:
        modelo, aviso_ia = None, None
        if imagen or d.get("ia"):
            try:
                lineas, modelo = data_loader_cotizador_pg.interpretar_con_ia(texto, imagen, mime)
            except RuntimeError as e:
                if imagen:
                    raise RuntimeError(f"La IA no pudo leer la imagen ({e}). Intenta de nuevo en un rato o pega el pedido como texto.")
                # Texto sin cuota de IA: se lee con reglas, sin perder el pedido
                lineas = data_loader_cotizador_pg.heredar_color_continuacion(
                    data_loader_cotizador_pg.separar_lineas(texto))
                aviso_ia = "La IA no respondió: el pedido se leyó con reglas. Revisa las cantidades."
            else:
                # Solo cuando la IA partio una frase en varios productos: si el vendedor pego lineas
                # separadas, cada linea dice su propio color y no se le agrega uno ajeno.
                lineas = data_loader_cotizador_pg.heredar_color(texto, lineas)
        else:
            lineas = data_loader_cotizador_pg.heredar_color_continuacion(
                data_loader_cotizador_pg.separar_lineas(texto))
        if not lineas:
            return jsonify({"ok": False, "msg": "No encontré productos en lo que pegaste."}), 400
        return jsonify({"ok": True, "modelo_ia": modelo, "aviso_ia": aviso_ia,
                        **data_loader_cotizador_pg.reconocer(lineas, d.get("lista"), d.get("sucursal"))})
    except ValueError as e:
        return jsonify({"ok": False, "msg": str(e)}), 400
    except RuntimeError as e:
        return jsonify({"ok": False, "msg": str(e)}), 502
    except Exception as e:
        app.logger.exception("Cotizador fallo")
        return jsonify({"ok": False, "msg": f"Error: {e}"}), 500


@app.route("/api/cotizador/buscar")
@login_requerido
def api_cotizador_buscar():
    q = (request.args.get("q") or "").strip()
    if len(q) < 2:
        return jsonify({"ok": True, "resultados": []})
    return jsonify({"ok": True, **data_loader_cotizador_pg.buscar_manual(q[:200], request.args.get("lista"),
                                                                         request.args.get("sucursal"))})


@app.route("/api/cotizador/filtros")
@login_requerido
def api_cotizador_filtros():
    return jsonify({"ok": True, **data_loader_cotizador_pg.filtros_catalogo()})


@app.route("/api/cotizador/catalogo")
@login_requerido
def api_cotizador_catalogo():
    a = request.args
    return jsonify({"ok": True, **data_loader_cotizador_pg.listar_catalogo(
        q=(a.get("q") or "")[:200], familia=a.get("familia") or "", subfamilia=a.get("subfamilia") or "",
        marca=a.get("marca") or "", solo_stock=a.get("solo_stock") == "1", sucursal=a.get("sucursal"),
        lista=a.get("lista"))})


@app.route("/api/cotizador/excel", methods=["POST"])
@login_requerido
def api_cotizador_excel():
    d = request.get_json(silent=True) or {}
    lineas = [l for l in (d.get("lineas") or []) if l.get("codigo")][:500]
    if not lineas:
        return jsonify({"ok": False, "msg": "No hay líneas con producto elegido."}), 400
    try:
        # Solo lo que el vendedor eligio a mano (ver cotizador.html: "tocada").
        data_loader_cotizador_pg.aprender([{"texto": l.get("texto"), "codigo": l["codigo"]}
                                           for l in lineas if l.get("aprender")], session.get("usuario"))
    except Exception as e:
        app.logger.warning("Cotizador: no se pudo guardar lo aprendido: %s", e)
    buf = data_loader_cotizador_pg.excel(lineas, (d.get("cliente") or "")[:120])
    return send_file(buf, as_attachment=True, download_name="cotizacion_musa360.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.route("/api/cotizador/aprender", methods=["POST"])
@login_requerido
def api_cotizador_aprender():
    d = request.get_json(silent=True) or {}
    try:
        return jsonify({"ok": True, **data_loader_cotizador_pg.aprender(d.get("pares"), session.get("usuario"))})
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)}), 500


@app.route("/api/cron/crm_alertas")
def api_cron_crm_alertas():
    """Cron diario del CRM (vercel.json, dias habiles 8:30 de Chile en
    horario de verano): sincroniza oportunidades con las cotizaciones,
    sube de nivel las alertas y manda el resumen por correo. Sin
    @login_requerido: lo invoca Vercel con CRON_SECRET (igual que los otros crons)."""
    secreto_esperado = os.environ.get("CRON_SECRET")
    if secreto_esperado and request.headers.get("Authorization", "") != f"Bearer {secreto_esperado}":
        return jsonify({"ok": False, "msg": "No autorizado."}), 401
    resultado = {"ok": True}
    try:
        resultado["cartera_clientes"] = data_loader_crm_clientes_pg.refrescar_cartera_pg()
    except Exception as e:
        app.logger.warning("CRM clientes: la cartera no se pudo recalcular en el cron: %s", e)
        resultado["cartera_clientes"] = {"error": str(e)}
    try:
        resultado["sincronizacion"] = data_loader_crm_pg.sincronizar_pg()
    except Exception as e:
        app.logger.warning("CRM: sincronizacion fallo en el cron: %s", e)
        resultado["sincronizacion"] = {"error": str(e)}
    try:
        resultado["alertas"] = data_loader_crm_pg.registrar_alertas_pg()
    except Exception as e:
        app.logger.exception("CRM: alertas fallaron en el cron")
        return jsonify({"ok": False, "msg": str(e), **resultado}), 500
    return jsonify(resultado)


def _filtros_finanzas():
    return {"proveedores": [p for p in request.args.getlist("proveedor") if p] or None,
            "estado": request.args.get("estado") or None,
            "desde": request.args.get("desde") or None,
            "hasta": request.args.get("hasta") or None}


@app.route("/api/finanzas/proveedores")
@login_requerido
def api_finanzas_proveedores():
    try:
        return jsonify({"ok": True, **data_loader_finanzas_pg.get_panel(**_filtros_finanzas())})
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)}), 500


@app.route("/api/finanzas/proveedores/exportar")
@login_requerido
def api_finanzas_proveedores_exportar():
    try:
        buf = data_loader_finanzas_pg.exportar_excel(**_filtros_finanzas())
        return send_file(buf, as_attachment=True, download_name=f"Programa_pagos_proveedores_{date.today().isoformat()}.xlsx",
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)}), 500


@app.route("/api/finanzas/plazos", methods=["POST", "DELETE"])
@login_requerido
def api_finanzas_plazos():
    d = request.get_json(silent=True) or {}
    codigo = (d.get("codigo_proveedor") or "").strip()
    if not codigo:
        return jsonify({"ok": False, "msg": "Falta el código del proveedor."}), 400
    try:
        if request.method == "DELETE":
            data_loader_finanzas_pg.borrar_plazo(codigo)
        else:
            data_loader_finanzas_pg.guardar_plazo(codigo, d.get("nombre"), d.get("dias"), d.get("sin_vinculo"), session.get("usuario"))
    except ValueError as e:
        return jsonify({"ok": False, "msg": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "msg": f"Error al guardar: {e}"}), 500
    return jsonify({"ok": True})


@app.route("/api/finanzas/subir_pagos/inicio", methods=["POST"])
@login_requerido
def api_finanzas_subir_inicio():
    d = request.get_json(silent=True) or {}
    try:
        return jsonify({"ok": True, "carga_id": data_loader_finanzas_pg.iniciar_carga(d.get("archivo"), session.get("usuario"))})
    except Exception as e:
        return jsonify({"ok": False, "msg": f"Error: {e}"}), 500


@app.route("/api/finanzas/subir_pagos", methods=["POST"])
@login_requerido
def api_finanzas_subir_parte():
    """Una parte del informe (el navegador lee el Excel y lo manda en partes:
    Vercel corta los cuerpos sobre 4,5 MB)."""
    d = request.get_json(silent=True) or {}
    filas, carga_id = d.get("filas") or [], d.get("carga_id")
    if not filas or not carga_id:
        return jsonify({"ok": False, "msg": "La parte no trae filas."}), 400
    try:
        filas = data_loader_finanzas_pg.normalizar_filas(filas)
    except ValueError as e:
        return jsonify({"ok": False, "msg": str(e)}), 400
    try:
        return jsonify({"ok": True, "filas": data_loader_finanzas_pg.cargar_parte(int(carga_id), filas)})
    except Exception as e:
        return jsonify({"ok": False, "msg": f"Error al guardar: {e}"}), 500


@app.route("/api/finanzas/subir_pagos/fin", methods=["POST"])
@login_requerido
def api_finanzas_subir_fin():
    d = request.get_json(silent=True) or {}
    try:
        n = data_loader_finanzas_pg.terminar_carga(int(d.get("carga_id") or 0), int(d.get("filas") or 0))
    except ValueError as e:
        return jsonify({"ok": False, "msg": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "msg": f"Error: {e}"}), 500
    return jsonify({"ok": True, "filas": n})


@app.route("/inventario")
@login_requerido
def inventario():
    return render_template("inventario_resumen.html",
                           active="inventario_resumen",
                           session_nombre=session.get("nombre"))


@app.route("/inventario/bodegas")
@login_requerido
def inventario_bodegas():
    return render_template("inventario_bodegas.html",
                           active="inventario_bodegas",
                           session_nombre=session.get("nombre"))


@app.route("/inventario/clasificacion")
@login_requerido
def inventario_clasificacion():
    return render_template("inventario_clasificacion.html",
                           active="inventario_clasificacion",
                           session_nombre=session.get("nombre"))


@app.route("/inventario/procedencia")
@login_requerido
def inventario_procedencia():
    return render_template("inventario_procedencia.html",
                           active="inventario_procedencia",
                           session_nombre=session.get("nombre"))


@app.route("/inventario/familia")
@login_requerido
def inventario_familia():
    return render_template("inventario_familia.html",
                           active="inventario_familia",
                           session_nombre=session.get("nombre"))


@app.route("/inventario/marca")
@login_requerido
def inventario_marca():
    return render_template("inventario_marca.html",
                           active="inventario_marca",
                           session_nombre=session.get("nombre"))


@app.route("/inventario/alertas")
@login_requerido
def inventario_alertas():
    return render_template("inventario_alertas.html",
                           active="inventario_alertas",
                           session_nombre=session.get("nombre"))


@app.route("/api/inventario/alertas_familias")
@login_requerido
def api_inventario_alertas_familias():
    try:
        if USAR_POSTGRES_INVENTARIO:
            return jsonify(data_loader_obligatorios_pg.get_familias_obligatorios_pg())
        return jsonify(data_loader_obligatorios.get_familias_obligatorios())
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/inventario/alertas_quiebre")
@login_requerido
def api_inventario_alertas_quiebre():
    try:
        familia = request.args.get("familia", "") or None
        if USAR_POSTGRES_INVENTARIO:
            return jsonify(data_loader_obligatorios_pg.get_alertas_quiebre_critico_pg(familia))
        return jsonify(data_loader_obligatorios.get_alertas_quiebre_critico(familia))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/inventario/alertas_quiebre/exportar")
@login_requerido
def api_inventario_alertas_quiebre_exportar():
    try:
        familia = request.args.get("familia", "") or None
        if USAR_POSTGRES_INVENTARIO:
            buffer = data_loader_obligatorios_pg.exportar_alertas_excel_pg(familia)
        else:
            buffer = data_loader_obligatorios.exportar_alertas_excel(familia)
        nombre = f"Alertas_Quiebre_{familia or 'Todas'}.xlsx".replace(" ", "_")
        return send_file(
            buffer,
            as_attachment=True,
            download_name=nombre,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/inventario/distribucion")
@login_requerido
def inventario_distribucion():
    return render_template("inventario_distribucion.html",
                           active="inventario_distribucion",
                           session_nombre=session.get("nombre"))


@app.route("/api/inventario/distribucion")
@login_requerido
def api_inventario_distribucion():
    try:
        familia = request.args.get("familia", "") or None
        if USAR_POSTGRES_INVENTARIO:
            return jsonify(data_loader_obligatorios_pg.get_distribucion_desde_san_isidro_pg(familia))
        return jsonify(data_loader_obligatorios.get_distribucion_desde_san_isidro(familia))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/inventario/distribucion/exportar")
@login_requerido
def api_inventario_distribucion_exportar():
    try:
        familia = request.args.get("familia", "") or None
        if USAR_POSTGRES_INVENTARIO:
            buffer = data_loader_obligatorios_pg.exportar_distribucion_excel_pg(familia)
        else:
            buffer = data_loader_obligatorios.exportar_distribucion_excel(familia)
        nombre = f"Distribucion_San_Isidro_{familia or 'Todas'}.xlsx".replace(" ", "_")
        return send_file(
            buffer,
            as_attachment=True,
            download_name=nombre,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# Quien puede reemplazar las llegadas programadas (plan Ascable) desde la pantalla
USUARIOS_PLAN_LLEGADAS = {"dsepulveda@casamusa.cl"}


@app.route("/forecast/plan_compra")
@login_requerido
def forecast_plan_compra():
    """Plan de compra a nivel empresa con meses objetivo y valorizacion a
    1 / 1,5 / 2 meses. El 2026-12-02 el usuario pidio volver a esta pantalla."""
    return render_template("forecast_plan_compra.html",
                           active="forecast_plan_compra",
                           session_nombre=session.get("nombre"))


@app.route("/forecast/plan_compra_anterior")
@login_requerido
def forecast_plan_compra_anterior():
    return redirect("/forecast/plan_compra")


@app.route("/forecast/plan_compra_prioritarios")
@login_requerido
def forecast_plan_compra_prioritarios():
    """Compra de prioritarios con las reglas del 2026-11-30 (todo a San
    Isidro, llegadas de Ascable, huecos por sucursal). Fuera del menu desde
    el 2026-12-02; se deja por consulta."""
    return render_template("forecast_compra_prioritarios.html",
                           active="forecast_plan_compra",
                           puede_subir_llegadas=session.get("usuario") in USUARIOS_PLAN_LLEGADAS,
                           session_nombre=session.get("nombre"))


@app.route("/api/forecast/compra_prioritarios")
@login_requerido
def api_forecast_compra_prioritarios():
    try:
        return jsonify(data_loader_compra_prioritarios_pg.get_compra_prioritarios_pg())
    except Exception as e:
        app.logger.exception("compra de prioritarios")
        return jsonify({"error": str(e)}), 500


@app.route("/api/forecast/compra_prioritarios/exportar")
@login_requerido
def api_forecast_compra_prioritarios_exportar():
    try:
        buffer = data_loader_compra_prioritarios_pg.exportar_excel_pg()
        nombre = "Compra_prioritarios_%s.xlsx" % date.today().strftime("%Y-%m-%d")
        return send_file(buffer, as_attachment=True, download_name=nombre,
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    except Exception as e:
        app.logger.exception("exportar compra de prioritarios")
        return jsonify({"error": str(e)}), 500


@app.route("/api/forecast/compra_prioritarios/llegadas", methods=["POST"])
@login_requerido
def api_forecast_compra_prioritarios_llegadas():
    if session.get("usuario") not in USUARIOS_PLAN_LLEGADAS:
        return jsonify({"error": "Sin permiso para cambiar las llegadas programadas."}), 403
    archivo = request.files.get("archivo")
    proveedor = (request.form.get("proveedor") or "").strip().upper()
    if not archivo or not proveedor:
        return jsonify({"error": "Falta el archivo o el proveedor."}), 400
    try:
        return jsonify(data_loader_compra_prioritarios_pg.guardar_llegadas_excel(archivo, proveedor, session.get("usuario")))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        app.logger.exception("subir llegadas programadas")
        return jsonify({"error": str(e)}), 500


def _familias_param():
    """Familias elegidas en Plan de Compra. Llegan repetidas en la URL
    (?familia=A&familia=B) desde el selector con casillas; sin ninguna
    es "todas". Devuelve lista o None."""
    vals = [f for f in request.args.getlist("familia") if f]
    return vals or None


def _nombre_familias(familias):
    """Para el nombre del Excel exportado."""
    if not familias:
        return "Todas"
    return familias[0] if len(familias) == 1 else "%d_familias" % len(familias)


@app.route("/api/forecast/plan_compras")
@login_requerido
def api_forecast_plan_compras():
    try:
        familia = _familias_param()
        meses = request.args.get("meses", type=float)
        if USAR_POSTGRES_INVENTARIO:
            return jsonify(data_loader_obligatorios_pg.get_plan_compra_reposicion_pg(familia, meses))
        unica = familia[0] if familia and len(familia) == 1 else None
        return jsonify(data_loader_obligatorios.get_plan_compra_reposicion(unica, meses))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/forecast/plan_compras/familias")
@login_requerido
def api_forecast_plan_compras_familias():
    """Misma lista que /api/inventario/alertas_familias, pero bajo el
    prefijo de Forecast. La pantalla de Plan de Compra vive en Forecast
    y llamaba al endpoint de Inventario para llenar su filtro de
    familia: para quien tiene Forecast pero no Inventario eso devolvia
    403 y la pantalla quedaba cargando para siempre."""
    try:
        if USAR_POSTGRES_INVENTARIO:
            return jsonify(data_loader_obligatorios_pg.get_familias_obligatorios_pg())
        return jsonify(data_loader_obligatorios.get_familias_obligatorios())
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/forecast/plan_compras_2da_linea/familias")
@login_requerido
def api_forecast_plan_compras_2l_familias():
    """Equivalente de la anterior para Segunda Linea."""
    try:
        return jsonify(data_loader_segunda_linea.get_familias_segunda_linea())
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/forecast/plan_compras/resumen_valor")
@login_requerido
def api_forecast_plan_compras_resumen_valor():
    try:
        familia = _familias_param()
        if USAR_POSTGRES_INVENTARIO:
            return jsonify(data_loader_obligatorios_pg.get_resumen_valor_compra_pg(familia))
        unica = familia[0] if familia and len(familia) == 1 else None
        return jsonify(data_loader_obligatorios.get_resumen_valor_compra(unica))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/forecast/plan_compras/exportar")
@login_requerido
def api_forecast_plan_compras_exportar():
    try:
        familia = _familias_param()
        meses = request.args.get("meses", type=float)
        if USAR_POSTGRES_INVENTARIO:
            buffer = data_loader_obligatorios_pg.exportar_plan_compras_excel_pg(familia, meses)
        else:
            unica = familia[0] if familia and len(familia) == 1 else None
            buffer = data_loader_obligatorios.exportar_plan_compras_excel(unica, meses)
        nombre = f"Plan_de_Compra_{_nombre_familias(familia)}.xlsx".replace(" ", "_")
        return send_file(
            buffer,
            as_attachment=True,
            download_name=nombre,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ══════════════════════════════════════════════════════
#  SEGUNDA LINEA -- productos AAA/M05 fuera de Obligatorios (ver
#  data_loader_segunda_linea.py). Sin version Excel: se calcula 100%
#  desde Postgres, no requiere ningun archivo nuevo.
# ══════════════════════════════════════════════════════
@app.route("/inventario/alertas_segunda_linea")
@login_requerido
def inventario_alertas_segunda_linea():
    return render_template("inventario_alertas_2l.html",
                           active="inventario_alertas_2l",
                           session_nombre=session.get("nombre"))


@app.route("/inventario/distribucion_segunda_linea")
@login_requerido
def inventario_distribucion_segunda_linea():
    return render_template("inventario_distribucion_2l.html",
                           active="inventario_distribucion_2l",
                           session_nombre=session.get("nombre"))


@app.route("/api/inventario/segunda_linea/familias")
@login_requerido
def api_segunda_linea_familias():
    try:
        return jsonify(data_loader_segunda_linea.get_familias_segunda_linea())
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/inventario/segunda_linea/alertas")
@login_requerido
def api_segunda_linea_alertas():
    try:
        familia = request.args.get("familia", "") or None
        return jsonify(data_loader_segunda_linea.get_alertas_quiebre_segunda_linea(familia))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/inventario/segunda_linea/alertas/exportar")
@login_requerido
def api_segunda_linea_alertas_exportar():
    try:
        familia = request.args.get("familia", "") or None
        buffer = data_loader_segunda_linea.exportar_alertas_excel(familia)
        nombre = f"Alertas_Segunda_Linea_{familia or 'Todas'}.xlsx".replace(" ", "_")
        return send_file(
            buffer,
            as_attachment=True,
            download_name=nombre,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/inventario/segunda_linea/distribucion")
@login_requerido
def api_segunda_linea_distribucion():
    try:
        familia = request.args.get("familia", "") or None
        return jsonify(data_loader_segunda_linea.get_distribucion_segunda_linea(familia))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/inventario/segunda_linea/distribucion/exportar")
@login_requerido
def api_segunda_linea_distribucion_exportar():
    try:
        familia = request.args.get("familia", "") or None
        buffer = data_loader_segunda_linea.exportar_distribucion_excel(familia)
        nombre = f"Distribucion_Segunda_Linea_{familia or 'Todas'}.xlsx".replace(" ", "_")
        return send_file(
            buffer,
            as_attachment=True,
            download_name=nombre,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/forecast/plan_compra_2da_linea")
@login_requerido
def forecast_plan_compra_2l():
    return render_template("forecast_plan_compra_2l.html",
                           active="forecast_plan_compra_2l",
                           session_nombre=session.get("nombre"))


@app.route("/api/forecast/plan_compras_2da_linea")
@login_requerido
def api_forecast_plan_compras_2l():
    try:
        familia = _familias_param()
        meses = request.args.get("meses", type=float)
        return jsonify(data_loader_segunda_linea.get_plan_compra_segunda_linea(familia, meses))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/forecast/plan_compras_2da_linea/resumen_valor")
@login_requerido
def api_forecast_plan_compras_2l_resumen_valor():
    try:
        familia = _familias_param()
        return jsonify(data_loader_segunda_linea.get_resumen_valor_compra_segunda_linea(familia))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/forecast/plan_compras_2da_linea/exportar")
@login_requerido
def api_forecast_plan_compras_2l_exportar():
    try:
        familia = _familias_param()
        meses = request.args.get("meses", type=float)
        buffer = data_loader_segunda_linea.exportar_plan_compras_excel(familia, meses)
        nombre = f"Plan_de_Compra_Segunda_Linea_{_nombre_familias(familia)}.xlsx".replace(" ", "_")
        return send_file(
            buffer,
            as_attachment=True,
            download_name=nombre,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ══════════════════════════════════════════════════════
#  NIVEL DE SERVICIO -- mide si el stock actual alcanza para cubrir la
#  demanda, general y por sucursal, sobre Productos Prioritarios (ver
#  data_loader_nivel_servicio.py).
# ══════════════════════════════════════════════════════
@app.route("/forecast/nivel_servicio")
@login_requerido
def forecast_nivel_servicio():
    return render_template("forecast_nivel_servicio.html",
                           active="forecast_nivel_servicio",
                           session_nombre=session.get("nombre"))


@app.route("/api/forecast/nivel_servicio")
@login_requerido
def api_forecast_nivel_servicio():
    try:
        return jsonify(data_loader_nivel_servicio.get_nivel_servicio_pg())
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/forecast/nivel_servicio/historico")
@login_requerido
def api_forecast_nivel_servicio_historico():
    """Serie historica para el grafico de tendencia. Cae bajo el prefijo
    /api/forecast/nivel_servicio, asi que hereda la restriccion a
    USUARIOS_FORECAST sin necesidad de nada extra."""
    try:
        dias = request.args.get("dias", 30, type=int)
        dias = max(1, min(dias, 365))
        return jsonify(data_loader_nivel_servicio.get_nivel_servicio_historico_pg(dias))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/estado_datos")
@login_requerido
def api_estado_datos():
    """Estado de frescura de los datos de Comercial, para la banda de
    aviso de base.html. Se consulta por fetch y no por context
    processor a proposito: un context processor correria esta consulta
    en CADA render de CADA pantalla, y aca solo cuesta cuando el
    navegador ya dibujo la pagina."""
    if not USAR_POSTGRES_COMERCIAL:
        return jsonify({"ok": False, "alerta": False, "mensaje": ""})
    try:
        return jsonify(data_loader_pg.estado_datos_pg())
    except Exception as e:
        # Un fallo aca no puede romper la pantalla: se calla y listo.
        app.logger.warning("estado_datos fallo: %s", e)
        return jsonify({"ok": False, "alerta": False, "mensaje": ""})


@app.route("/api/cron/confirmar_fecha")
def api_cron_confirmar_fecha():
    """Avanza la fecha de corte de Comercial (control_datos) sin depender
    del PC de la oficina.

    Hasta ahora esto lo hacia SOLO actualizar_diario.py, la Tarea
    Programada de Windows de las 19:00. Si ese equipo esta apagado, el
    corte de "Datos al" se queda pegado en el ultimo dia CON ventas
    cargadas -- y los domingos/feriados, que el export de SAP omite en
    vez de traer en $0, no lo avanzan nunca.

    Convive sin problema con la tarea del PC mientras siga existiendo:
    confirmar_fecha_pg hace el upsert con GREATEST, asi que solo avanza
    y da lo mismo quien llegue primero. No hay que apagar nada para
    poner esto.

    OJO ZONA HORARIA: en Vercel datetime.now() devuelve UTC, no hora de
    Chile. La regla de las 19:00 es horaria de Chile (ver
    confirmar_dia_sin_ventas en data_loader.py), asi que aca la fecha se
    calcula explicitamente en America/Santiago. Sin eso, un cron de
    madrugada UTC confirmaria el dia equivocado.

    Se protege con CRON_SECRET igual que el snapshot de nivel de
    servicio, y por lo mismo NO lleva @login_requerido: lo invoca
    Vercel, no un usuario."""
    secreto_esperado = os.environ.get("CRON_SECRET")
    if secreto_esperado:
        auth = request.headers.get("Authorization", "")
        if auth != f"Bearer {secreto_esperado}":
            return jsonify({"ok": False, "msg": "No autorizado."}), 401
    if not USAR_POSTGRES_COMERCIAL:
        return jsonify({"ok": False, "msg": "Requiere Postgres (USAR_POSTGRES_COMERCIAL=1)."}), 400

    from datetime import datetime as _dt, timedelta as _td
    from zoneinfo import ZoneInfo

    try:
        ahora = _dt.now(ZoneInfo("America/Santiago"))
        # Siempre el dia anterior (27-12-2026): corre a la 1:00 de Chile y
        # deja "Datos al" en ayer, para el mes y el año.
        dia = ahora.date() - _td(days=1)
        data_loader_pg.confirmar_fecha_pg(dia, updated_by="cron_vercel")
        # El corte vigente puede ser MAYOR que el dia confirmado: si ya
        # hay ventas cargadas de un dia posterior, manda ese. Se devuelve
        # el que quedo de verdad y no el que se pidio, para que el log
        # del cron no mienta.
        # Se incluye el estado de frescura para que quede en el log
        # del cron en Vercel: es el unico lugar donde hoy queda
        # constancia diaria de que los datos se estan cargando.
        try:
            estado = data_loader_pg.estado_datos_pg()
        except Exception as e:
            app.logger.warning("estado_datos fallo dentro del cron: %s", e)
            estado = {"mensaje": "no se pudo calcular"}
        if estado.get("alerta"):
            app.logger.warning("DATOS ATRASADOS: %s", estado.get("mensaje"))
        # Venta sin proyectos del Plan de Compra de Prioritarios: se
        # precalcula aca para que la pantalla no recorra v_ventas en cada
        # carga (2026-10-20). Si falla, la pantalla la recalcula sola.
        try:
            venta_plan = data_loader_obligatorios_pg.recalcular_venta_sin_proyectos_pg()
        except Exception as e:
            app.logger.warning("venta sin proyectos fallo dentro del cron: %s", e)
            venta_plan = {"error": str(e)}
        # Venta por sucursal de la Compra de Prioritarios (migracion 030)
        try:
            venta_plan = {"empresa": venta_plan, "sucursales": data_loader_compra_prioritarios_pg.recalcular_venta_pg()}
        except Exception as e:
            app.logger.warning("venta por sucursal de prioritarios fallo dentro del cron: %s", e)
        return jsonify({
            "ok": True,
            "hora_chile": ahora.strftime("%Y-%m-%d %H:%M"),
            "dia_confirmado": dia.isoformat(),
            "corte_vigente": data_loader_pg.fecha_datos_real_pg().isoformat(),
            "estado_datos": estado,
            "venta_sin_proyectos": venta_plan,
        })
    except Exception as e:
        app.logger.exception("Cron confirmar_fecha fallo")
        return jsonify({"ok": False, "msg": str(e)}), 500


@app.route("/api/cron/nivel_servicio_snapshot")
def api_cron_nivel_servicio_snapshot():
    """Guarda el snapshot diario de Nivel de Servicio (nivel_servicio_historico) --
    llamado por el cron de Vercel (ver vercel.json), no por un usuario
    logeado -- por eso NO lleva @login_requerido. Se protege con
    CRON_SECRET en su lugar: Vercel manda automaticamente
    "Authorization: Bearer <CRON_SECRET>" en cada invocacion de cron
    cuando esa variable de entorno esta seteada en el proyecto (ver
    https://vercel.com/docs/cron-jobs/manage-cron-jobs#securing-cron-jobs).
    Si CRON_SECRET no esta seteado (ej. dev local), no se exige --
    para poder probar el endpoint a mano sin configurar nada."""
    secreto_esperado = os.environ.get("CRON_SECRET")
    if secreto_esperado:
        auth = request.headers.get("Authorization", "")
        if auth != f"Bearer {secreto_esperado}":
            return jsonify({"ok": False, "msg": "No autorizado."}), 401
    try:
        resultado = {"ok": True, **data_loader_nivel_servicio.guardar_snapshot_diario_pg()}
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)}), 500
    # De paso, la clasificacion de productos: se recalcula sola cuando
    # cerro un mes nuevo (si no, no hace nada). Si falla, el snapshot ya
    # quedo guardado igual.
    try:
        resultado["clasificacion"] = data_loader_clasificacion_pg.recalcular_si_corresponde_pg()
    except Exception as e:
        app.logger.warning("clasificacion fallo dentro del cron: %s", e)
        resultado["clasificacion"] = {"error": str(e)}
    # Foto del inventario por producto (migracion 024): cada lunes y fin de mes
    try:
        resultado["foto_inventario"] = data_loader_inventario_foto.guardar_foto_si_corresponde_pg()
    except Exception as e:
        app.logger.warning("foto de inventario fallo dentro del cron: %s", e)
        resultado["foto_inventario"] = {"error": str(e)}
    return jsonify(resultado)


@app.route("/api/inventario/resumen")
@login_requerido
def api_inventario_resumen():
    try:
        if USAR_POSTGRES_INVENTARIO:
            return jsonify(data_loader_inventario_pg.get_resumen_inventario_pg())
        return jsonify(data_loader_inventario.get_resumen_inventario())
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/inventario/bodegas")
@login_requerido
def api_inventario_bodegas():
    try:
        if USAR_POSTGRES_INVENTARIO:
            return jsonify(data_loader_inventario_pg.get_inventario_por_bodega_pg())
        return jsonify(data_loader_inventario.get_inventario_por_bodega())
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/inventario/clasificacion")
@login_requerido
def api_inventario_clasificacion():
    try:
        if USAR_POSTGRES_INVENTARIO:
            return jsonify(data_loader_inventario_pg.get_inventario_por_clasificacion_pg())
        return jsonify(data_loader_inventario.get_inventario_por_clasificacion())
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/inventario/procedencia")
@login_requerido
def api_inventario_procedencia():
    try:
        if USAR_POSTGRES_INVENTARIO:
            return jsonify(data_loader_inventario_pg.get_inventario_por_procedencia_pg())
        return jsonify(data_loader_inventario.get_inventario_por_procedencia())
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/inventario/familia")
@login_requerido
def api_inventario_familia():
    try:
        if USAR_POSTGRES_INVENTARIO:
            return jsonify(data_loader_inventario_pg.get_inventario_por_familia_pg())
        return jsonify(data_loader_inventario.get_inventario_por_familia())
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/inventario/bodegas_lista")
@login_requerido
def api_inventario_bodegas_lista():
    try:
        if USAR_POSTGRES_INVENTARIO:
            return jsonify(data_loader_inventario_pg.get_bodegas_disponibles_pg())
        return jsonify(data_loader_inventario.get_bodegas_disponibles())
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/inventario/marca_subfamilia")
@login_requerido
def api_inventario_marca_subfamilia():
    try:
        bodega = request.args.get("bodega", "")
        procedencia = request.args.get("procedencia", "todas")
        if USAR_POSTGRES_INVENTARIO:
            return jsonify(data_loader_inventario_pg.get_inventario_por_marca_subfamilia_pg(bodega, procedencia))
        return jsonify(data_loader_inventario.get_inventario_por_marca_subfamilia(bodega, procedencia))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/logistica")
@login_requerido
def logistica():
    return render_template("logistica.html",
                           active="logistica_panel",
                           session_nombre=session.get("nombre"))


@app.route("/api/logistica")
@login_requerido
def api_logistica():
    """Panel de despachos y retiros, leido en vivo desde la planilla de
    Google Sheets del equipo de logistica (ver data_loader_logistica.py)."""
    try:
        return jsonify(data_loader_logistica.get_panel_logistica(
            desde=request.args.get("desde") or None,
            hasta=request.args.get("hasta") or None,
            sucursal=request.args.getlist("sucursal") or None,
            chofer=request.args.getlist("chofer") or None,
            tipo=request.args.getlist("tipo") or None,
            forzar=request.args.get("forzar") == "1",
        ))
    except Exception as e:
        return jsonify({"error": f"No se pudo leer la planilla de logística: {e}"}), 500


# ══════════════════════════════════════════════════════
#  AGENDAR DESPACHOS (2026-12-18) -- reemplaza el formulario de Google.
#  Abierto a todas las cuentas. Alcance de la lista: Logistica/gerencia ve
#  todo; jefe de sucursal, su(s) sucursal(es); el resto, lo que agendo.
# ══════════════════════════════════════════════════════
# Vendedor de la venta en cada despacho (migracion 036, 2026-12-23): cuentas
# de Musa360 que venden. Con cuenta, el vendedor ve y sigue el despacho en
# "Mis despachos" aunque lo agende otra persona. Sin cuenta se escribe el nombre.
_SUFIJO_SUC_VENDEDOR = {"mp": "MP", "ch": "CH", "mt": "MT", "mr": "MR", "lc": "LC", "si": "SI", "cmd": "SI"}
# Jefes de sucursal que tambien venden (su cuenta no tiene "vendedor").
_JEFES_QUE_VENDEN = {
    "gcarrasco@casamusa.cl": ("Germán Carrasco", ["MT"]),
    "sarjona@casamusa.cl":   ("Steve Arjona", ["LC"]),
    "evalera@casamusa.cl":   ("Elismar Valera", ["MR"]),
    "jvillegas@casamusa.cl": ("José Villegas", ["CH", "MP"]),
}
# Renunciaron (nov-2026) pero la cuenta sigue en GERENTES.
_NO_VENDEN_YA = {"fflores.si"}


def _vendedores_despacho():
    out = {}
    for u, g in GERENTES.items():
        if g.get("vendedor") and u not in _NO_VENDEN_YA:
            suc = _SUFIJO_SUC_VENDEDOR.get(u.rsplit(".", 1)[-1].lower())
            out[u] = {"nombre": g["nombre"], "sucursales": [suc] if suc else []}
    for u, (nombre, sucs) in _JEFES_QUE_VENDEN.items():
        if u in GERENTES:
            out[u] = {"nombre": nombre, "sucursales": sucs}
    return out


def _desp_alcance():
    if session.get("usuario") in USUARIOS_LOGISTICA:
        return "todos", None
    suc = session.get("sucursal")
    if suc and not session.get("vendedor"):
        sucs = suc if isinstance(suc, list) else [suc]
        # En ventas San Isidro son SE/CMD/CANAL DIGITAL/OF; en despachos es "SI".
        return "sucursal", sorted({"SI" if x in ("SE", "CMD", "CANAL DIGITAL", "OF") else x for x in sucs})
    return "propios", None


@app.route("/despachos")
@login_requerido
def despachos_inicio():
    return redirect(url_for("despachos_agendar"))


@app.route("/despachos/agendar")
@login_requerido
def despachos_agendar():
    return render_template("despacho_agendar.html", active="despachos_agendar", alcance=_desp_alcance()[0],
                           session_nombre=session.get("nombre"))


@app.route("/despachos/mis_despachos")
@login_requerido
def despachos_lista():
    alcance, _ = _desp_alcance()
    return render_template("despachos_lista.html", active="despachos_lista", alcance=alcance,
                           session_nombre=session.get("nombre"))


@app.route("/api/despachos/config")
@login_requerido
def api_despachos_config():
    alcance, sucs = _desp_alcance()
    return jsonify(data_loader_despachos_pg.config(
        session.get("usuario"), sucs[0] if alcance == "sucursal" and len(sucs) == 1 else session.get("sucursal"),
        _vendedores_despacho()))


@app.route("/api/despachos", methods=["GET", "POST"])
@login_requerido
def api_despachos():
    if request.method == "GET":
        try:
            alcance, sucs = _desp_alcance()
            return jsonify(data_loader_despachos_pg.listar(
                session.get("usuario"), alcance, sucs,
                desde=request.args.get("desde") or None,
                hasta=request.args.get("hasta") or None,
                estado=request.args.get("estado") or None,
            ))
        except Exception as e:
            return jsonify({"error": str(e)}), 500
    try:
        datos = request.get_json(silent=True) or {}
        did, numero = data_loader_despachos_pg.crear(datos, session.get("usuario"), session.get("nombre"),
                                                     _vendedores_despacho())
        return jsonify({"ok": True, "id": did, "numero": numero,
                        "msg": f"Despacho {numero} agendado. Logística ya lo ve."})
    except ValueError as e:
        return jsonify({"ok": False, "msg": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "msg": f"No se pudo agendar el despacho: {e}"}), 500


@app.route("/logistica/gestion")
@login_requerido
def logistica_gestion():
    return render_template("logistica_gestion.html", active="logistica_gestion",
                           session_nombre=session.get("nombre"))


@app.route("/api/logistica/gestion")
@login_requerido
def api_logistica_gestion():
    import datetime as _d
    try:
        f = request.args.get("fecha")
        fecha = _d.date.fromisoformat(f) if f else data_loader_despachos_pg.hoy()
        return jsonify({**data_loader_despachos_pg.panel(fecha, _vendedores_despacho()),
                        "puede_editar": session.get("usuario") in USUARIOS_DESPACHO_EDITAR})
    except ValueError:
        return jsonify({"error": "Fecha no válida."}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def _ruta_params():
    import datetime as _d
    f = request.args.get("fecha")
    fecha = _d.date.fromisoformat(f) if f else data_loader_despachos_pg.hoy()
    return fecha, (request.args.get("chofer") or "").strip()[:60] or None


@app.route("/logistica/gestion/ruta")
@login_requerido
def logistica_gestion_ruta():
    """Hoja de ruta imprimible (Imprimir / Guardar como PDF) de un chofer o de todos."""
    try:
        fecha, chofer = _ruta_params()
    except ValueError:
        return "Fecha no válida.", 400
    return render_template("logistica_ruta.html", r=data_loader_despachos_pg.ruta(fecha, chofer),
                           fecha=fecha, chofer=chofer)


@app.route("/logistica/gestion/ruta.xlsx")
@login_requerido
def logistica_gestion_ruta_excel():
    try:
        fecha, chofer = _ruta_params()
    except ValueError:
        return "Fecha no válida.", 400
    import re as _re
    nombre = _re.sub(r"[^A-Za-z0-9]+", "_", chofer if chofer and chofer != data_loader_despachos_pg.SIN_CHOFER
                    else ("sin_chofer" if chofer else "todos")).strip("_") or "chofer"
    return send_file(data_loader_despachos_pg.ruta_excel(fecha, chofer), as_attachment=True,
                     download_name=f"Ruta_{nombre}_{fecha.isoformat()}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.route("/api/logistica/gestion/<int:did>")
@login_requerido
def api_logistica_gestion_detalle(did):
    try:
        return jsonify(data_loader_despachos_pg.historial(did))
    except ValueError as e:
        return jsonify({"error": str(e)}), 404


@app.route("/api/logistica/gestion/<int:did>/<accion>", methods=["POST"])
@login_requerido
def api_logistica_gestion_accion(did, accion):
    if accion == "editar" and session.get("usuario") not in USUARIOS_DESPACHO_EDITAR:
        return jsonify({"ok": False, "msg": "No tienes permiso para editar los datos del despacho."}), 403
    try:
        fila = data_loader_despachos_pg.gestionar(did, accion, session.get("usuario"), request.get_json(silent=True) or {},
                                                  _vendedores_despacho())
        return jsonify({"ok": True, "despacho": fila})
    except ValueError as e:
        return jsonify({"ok": False, "msg": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "msg": f"No se pudo guardar: {e}"}), 500


@app.route("/api/despachos/<int:did>/cancelar", methods=["POST"])
@login_requerido
def api_despacho_cancelar(did):
    try:
        data_loader_despachos_pg.cancelar(did, session.get("usuario"),
                                          (request.get_json(silent=True) or {}).get("motivo"))
        return jsonify({"ok": True, "msg": "Despacho cancelado."})
    except ValueError as e:
        return jsonify({"ok": False, "msg": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "msg": f"No se pudo cancelar: {e}"}), 500


@app.route("/bodega")
@login_requerido
def bodega():
    return _area_en_construccion("bodega")


@app.route("/forecast/clasificacion")
@login_requerido
def forecast_clasificacion():
    return render_template("forecast_clasificacion.html",
                           active="forecast_clasificacion",
                           session_nombre=session.get("nombre"))


@app.route("/api/forecast/clasificacion")
@login_requerido
def api_forecast_clasificacion():
    try:
        return jsonify(data_loader_clasificacion_pg.get_clasificacion_pg(
            alcance=request.args.get("alcance", "EMPRESA"),
            marca=request.args.getlist("marca") or None,
            familia=request.args.getlist("familia") or None,
            proveedor=request.args.getlist("proveedor") or None,
            celda=request.args.get("celda") or None,
        ))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/forecast/clasificacion/recalcular", methods=["POST"])
@login_requerido
def api_forecast_clasificacion_recalcular():
    try:
        r = data_loader_clasificacion_pg.calcular_clasificacion_pg(calculado_por=session.get("usuario"))
        return jsonify({"ok": True, **r})
    except Exception as e:
        return jsonify({"ok": False, "msg": f"No se pudo recalcular: {e}"}), 500


@app.route("/forecast/sugerido")
@login_requerido
def forecast_sugerido():
    return render_template("forecast_sugerido.html",
                           active="forecast_sugerido",
                           session_nombre=session.get("nombre"))


@app.route("/api/forecast/sugerido")
@login_requerido
def api_forecast_sugerido():
    try:
        return jsonify(data_loader_sugerido_pg.get_sugerido_compra_pg(
            proveedor=request.args.getlist("proveedor") or None,
            marca=request.args.getlist("marca") or None,
            familia=request.args.getlist("familia") or None,
            clase=request.args.getlist("clase") or None,
            sucursal=request.args.getlist("sucursal") or None,
            solo_prioritarios=request.args.get("prioritarios") == "1",
        ))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ══════════════════════════════════════════════════════
#  SOLICITUDES DE CONTROL DE INVENTARIO (etapa 1: registrar)
# ══════════════════════════════════════════════════════
def _sol_ve_todas():
    """Gerencia, admin y el ECI (admin_inventario) ven todas las solicitudes."""
    return bool(session.get("admin") or session.get("admin_inventario")
                or session.get("usuario") in USUARIOS_GERENCIA)


def _sol_sucursales_usuario():
    """Sucursales de un jefe de sucursal (lista), o None si no tiene."""
    suc = session.get("sucursal")
    if not suc:
        return None
    return list(suc) if isinstance(suc, (list, tuple)) else [suc]


@app.route("/solicitudes")
@login_requerido
def solicitudes():
    return render_template("solicitudes.html", active="solicitudes_lista",
                           session_nombre=session.get("nombre"))


@app.route("/solicitudes/nueva")
@login_requerido
def solicitud_nueva():
    return render_template("solicitud_nueva.html", active="solicitudes_nueva",
                           session_nombre=session.get("nombre"))


@app.route("/api/solicitudes/config")
@login_requerido
def api_solicitudes_config():
    sucs = _sol_sucursales_usuario()
    permitidas = sucs if sucs and not _sol_ve_todas() else list(data_loader_solicitudes_pg.SUCURSALES)
    return jsonify({
        "tipos": data_loader_solicitudes_pg.TIPOS,
        # jsonify ordena las claves: el orden de los botones va aparte
        "orden_tipos": list(data_loader_solicitudes_pg.TIPOS),
        "sucursales": [{"codigo": c, "nombre": data_loader_solicitudes_pg.SUCURSALES[c]} for c in permitidas],
        "todas_sucursales": [{"codigo": c, "nombre": n} for c, n in data_loader_solicitudes_pg.SUCURSALES.items()],
        "estados": data_loader_solicitudes_pg.ESTADOS,
        "orden_estados": list(data_loader_solicitudes_pg.ESTADOS),
        "dictamenes": data_loader_solicitudes_pg.DICTAMENES,
        "max_fotos": data_loader_solicitudes_pg.MAX_FOTOS,
    })


@app.route("/api/solicitudes/productos")
@login_requerido
def api_solicitudes_productos():
    try:
        return jsonify(data_loader_solicitudes_pg.buscar_productos(request.args.get("q"), request.args.get("sucursal")))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/solicitudes/documento")
@login_requerido
def api_solicitudes_documento():
    try:
        docs = data_loader_solicitudes_pg.buscar_documento(request.args.get("n"))
        if not docs:
            return jsonify({"ok": False, "msg": "No encontré esa boleta o factura en las ventas cargadas."})
        return jsonify({"ok": True, "documentos": docs})
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)}), 500


@app.route("/api/solicitudes", methods=["GET", "POST"])
@login_requerido
def api_solicitudes():
    if request.method == "GET":
        try:
            lista = data_loader_solicitudes_pg.listar_solicitudes(
                session.get("usuario"), _sol_ve_todas(), _sol_sucursales_usuario(),
                estado=request.args.getlist("estado") or None,
                tipo=request.args.getlist("tipo") or None,
                sucursal=request.args.getlist("sucursal") or None,
            )
            for x in lista:
                x["te_toca"] = data_loader_solicitudes_pg.le_toca(x["estado"], session.get("usuario"))
            return jsonify(lista)
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    import json as _json
    try:
        datos = {k: request.form.get(k) for k in
                 ("tipo", "subtipo", "sucursal", "sucursal_destino", "explicacion", "documento", "tercero")}
        sucs = _sol_sucursales_usuario()
        if sucs and not _sol_ve_todas() and datos.get("sucursal") not in sucs:
            return jsonify({"ok": False, "msg": "Solo puedes crear solicitudes de tu sucursal."}), 403
        lineas = _json.loads(request.form.get("lineas") or "[]")
        fotos = [(f.filename, f.mimetype, f.read()) for f in request.files.getlist("fotos") if f and f.filename]
        sid, numero = data_loader_solicitudes_pg.crear_solicitud(
            datos, lineas, fotos, session.get("usuario"), session.get("nombre"))
        return jsonify({"ok": True, "id": sid, "numero": numero, "msg": f"Solicitud {numero} creada."})
    except ValueError as e:
        return jsonify({"ok": False, "msg": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "msg": f"No se pudo crear la solicitud: {e}"}), 500


def _sol_puede_ver(s):
    if _sol_ve_todas():
        return True
    sucs = _sol_sucursales_usuario() or []
    return s["solicitante"] == session.get("usuario") or s["sucursal"] in sucs


@app.route("/api/solicitudes/<int:sid>")
@login_requerido
def api_solicitud_detalle(sid):
    s = data_loader_solicitudes_pg.get_solicitud(sid)
    if not s or not _sol_puede_ver(s):
        return jsonify({"error": "Solicitud no encontrada."}), 404
    s["acciones"] = data_loader_solicitudes_pg.acciones_para(s["estado"], session.get("usuario"))
    return jsonify(s)


@app.route("/api/solicitudes/<int:sid>/accion", methods=["POST"])
@login_requerido
def api_solicitud_accion(sid):
    """Aprobar, rechazar, enviar a aprobacion (ECI) o marcar ejecutada (migracion 019)."""
    s = data_loader_solicitudes_pg.get_solicitud(sid)
    if not s or not _sol_puede_ver(s):
        return jsonify({"ok": False, "msg": "Solicitud no encontrada."}), 404
    d = request.get_json(silent=True) or {}
    try:
        nuevo = data_loader_solicitudes_pg.ejecutar_accion(
            sid, d.get("accion"), session.get("usuario"), comentario=d.get("comentario"),
            dictamen=d.get("dictamen"), documento=d.get("documento"))
    except PermissionError as e:
        return jsonify({"ok": False, "msg": str(e)}), 403
    except ValueError as e:
        return jsonify({"ok": False, "msg": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "msg": f"No se pudo guardar: {e}"}), 500
    return jsonify({"ok": True, "estado": nuevo,
                    "estado_nombre": data_loader_solicitudes_pg.ESTADOS.get(nuevo, nuevo)})


@app.route("/api/solicitudes/foto/<int:fid>")
@login_requerido
def api_solicitud_foto(fid):
    f = data_loader_solicitudes_pg.get_foto(fid)
    if not f or not _sol_puede_ver(f):
        return jsonify({"error": "Foto no encontrada."}), 404
    from flask import Response
    return Response(bytes(f["datos"]), mimetype=f["mime"] or "image/jpeg",
                    headers={"Cache-Control": "private, max-age=86400"})


@app.route("/forecast")
@login_requerido
def forecast():
    return redirect(url_for("forecast_nivel_servicio"))




@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ══════════════════════════════════════════════════════
#  PÁGINAS (por ahora solo estructura, datos después)
# ══════════════════════════════════════════════════════
@app.route("/resumen")
@login_requerido
def resumen():
    return render_template("resumen.html",
                           active="resumen",
                           session_nombre=session.get("nombre"))


@app.route("/proyeccion")
@login_requerido
def proyeccion():
    return render_template("proyeccion.html",
                           active="proyeccion",
                           session_nombre=session.get("nombre"))


@app.route("/metas")
@login_requerido
def metas():
    return render_template("metas.html",
                           active="metas",
                           session_nombre=session.get("nombre"))


@app.route("/sucursales")
@login_requerido
def sucursales():
    return render_template("sucursales.html",
                           active="sucursales",
                           session_nombre=session.get("nombre"))


@app.route("/vendedores")
@login_requerido
def vendedores():
    return render_template("vendedores.html",
                           active="vendedores",
                           session_nombre=session.get("nombre"))


@app.route("/api/ventas_por_vendedor")
@login_requerido
def api_ventas_por_vendedor():
    try:
        if USAR_POSTGRES_COMERCIAL:
            return jsonify(data_loader_pg.get_ventas_por_vendedor_pg(filtro_sucursal=_sucursal_forzada(), filtro_canal=_canal_forzado(), fecha_corte=_fecha_corte_sesion()))
        return jsonify(data_loader.get_ventas_por_vendedor(filtro_sucursal=_sucursal_forzada()))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/canal")
@login_requerido
def canal():
    return render_template("canal.html",
                           active="canal",
                           session_nombre=session.get("nombre"))


@app.route("/api/ventas_por_canal")
@login_requerido
def api_ventas_por_canal():
    try:
        if USAR_POSTGRES_COMERCIAL:
            return jsonify(data_loader_pg.get_ventas_por_canal_pg(filtro_sucursal=_sucursal_forzada(), filtro_canal=_canal_forzado(), fecha_corte=_fecha_corte_sesion()))
        return jsonify(data_loader.get_ventas_por_canal(filtro_sucursal=_sucursal_forzada()))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/familia")
@login_requerido
def familia():
    return render_template("familia.html",
                           active="familia",
                           session_nombre=session.get("nombre"))


@app.route("/api/ventas_por_familia")
@login_requerido
def api_ventas_por_familia():
    try:
        agrupar_por = request.args.get("agrupar_por", "familia")
        if USAR_POSTGRES_COMERCIAL:
            return jsonify(data_loader_pg.get_ventas_por_familia_pg(agrupar_por, filtro_sucursal=_sucursal_forzada(), filtro_canal=_canal_forzado(), fecha_corte=_fecha_corte_sesion()))
        return jsonify(data_loader.get_ventas_por_familia(agrupar_por, filtro_sucursal=_sucursal_forzada()))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/procedencia")
@login_requerido
def procedencia():
    return render_template("procedencia.html",
                           active="procedencia",
                           session_nombre=session.get("nombre"))


@app.route("/api/ventas_por_procedencia")
@login_requerido
def api_ventas_por_procedencia():
    try:
        if USAR_POSTGRES_COMERCIAL:
            return jsonify(data_loader_pg.get_ventas_por_procedencia_pg(filtro_sucursal=_sucursal_forzada(), filtro_canal=_canal_forzado(), fecha_corte=_fecha_corte_sesion()))
        return jsonify(data_loader.get_ventas_por_procedencia(filtro_sucursal=_sucursal_forzada()))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/clientes")
@login_requerido
def clientes():
    return render_template("clientes.html",
                           active="clientes",
                           session_nombre=session.get("nombre"))


@app.route("/api/ventas_por_cliente")
@login_requerido
def api_ventas_por_cliente():
    try:
        if USAR_POSTGRES_COMERCIAL:
            return jsonify(data_loader_pg.get_ventas_por_cliente_pg(filtro_sucursal=_sucursal_forzada(), filtro_canal=_canal_forzado(), fecha_corte=_fecha_corte_sesion()))
        return jsonify(data_loader.get_ventas_por_cliente(filtro_sucursal=_sucursal_forzada()))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/productos")
@login_requerido
def productos():
    return render_template("productos.html",
                           active="productos",
                           session_nombre=session.get("nombre"))


@app.route("/api/ventas_por_producto")
@login_requerido
def api_ventas_por_producto():
    try:
        if USAR_POSTGRES_COMERCIAL:
            return jsonify(data_loader_pg.get_ventas_por_producto_pg(filtro_sucursal=_sucursal_forzada(), filtro_canal=_canal_forzado(), fecha_corte=_fecha_corte_sesion()))
        return jsonify(data_loader.get_ventas_por_producto(filtro_sucursal=_sucursal_forzada()))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/datos")
@login_requerido
def datos():
    return render_template("en_construccion.html",
                           active="datos",
                           session_nombre=session.get("nombre"),
                           pagina="Vista de Datos")


# ══════════════════════════════════════════════════════
#  ACTUALIZACION DE DATOS (archivo mensual YYMM_Vtas.xlsx)
# ══════════════════════════════════════════════════════
@app.route("/admin/actualizar", methods=["POST"])
@admin_requerido
def admin_actualizar():
    try:
        on_nuevo = data_loader_pg.sincronizar_ventas_pg if USAR_POSTGRES_COMERCIAL else None
        resultado = data_loader.actualizar_desde_archivo_mensual(on_nuevo=on_nuevo)
        if resultado.get("pg_sync_error"):
            resultado["msg"] += f" (aviso: sync Postgres fallo: {resultado['pg_sync_error']})"

        # Siempre, no solo cuando no hay archivo -- mismo fix que
        # actualizar_diario.py: un archivo puede consolidarse bien y
        # aun asi no traer fila para un dia sin actividad real (el
        # export de SAP omite los dias en $0), dejando el corte de
        # "Datos al" atrasado. confirmar_dia_sin_ventas() es
        # idempotente, no tiene efecto si el archivo ya cubre el dia
        # de ayer.
        on_confirmado = data_loader_pg.confirmar_fecha_pg if USAR_POSTGRES_COMERCIAL else None
        confirmacion = data_loader.confirmar_dia_sin_ventas(on_confirmado=on_confirmado)
        if confirmacion.get("pg_sync_error"):
            resultado["msg"] += f" (aviso: sync Postgres fecha_confirmada fallo: {confirmacion['pg_sync_error']})"

        return jsonify(resultado)
    except Exception as e:
        return jsonify({"ok": False, "msg": f"Error: {str(e)}"}), 500


# ══════════════════════════════════════════════════════
#  SUBIR VENTAS POR WEB (directo a Postgres, sin depender de esta
#  maquina) -- pensado para que el Gerente Comercial/G. General suban
#  el export mensual de SAP desde cualquier lugar, arrastrando el
#  archivo en el navegador. No toca el Excel/cache local en absoluto
#  (por diseño -- ver CLAUDE.md): Postgres queda como la fuente real
#  de lo subido por esta via.
# ══════════════════════════════════════════════════════
COLUMNAS_SAP_REQUERIDAS = [
    "DOC_SAP", "FOLIO", "TIPO_DOC", "FECHA_CONTA", "FECHA_DOC",
    "CODIGO_CLIENTE", "NOMBRE_CLIENTE", "PROCEDENCIA", "SUCURSAL",
    "CODIGO_CM", "ID_PROCEDENCIA", "CODIGO_PROVEEDOR", "DESCRIPCION",
    "MARCA", "UNIDAD_MEDIDA", "FAMILIA", "SUBFAMILIA", "GRUPO",
    "CANTIDAD", "COSTO_CUP", "COSTO_TOTAL", "PRECIO_UNITARIO", "TOTAL",
    "UTILIDAD_BRUTA", "MG_BRUTO", "VENDEDOR", "COND_PAGO", "EMPRESA",
    "PROVEEDOR_POR_DEFECTO", "LIQUIDAR", "ESTATUS_SKU",
]


@app.route("/clientes_distribucion")
@admin_requerido
def clientes_distribucion():
    return render_template("clientes_distribucion.html",
                           active="clientes_distribucion",
                           session_nombre=session.get("nombre"))


@app.route("/api/clientes_distribucion")
@admin_requerido
def api_clientes_distribucion():
    try:
        return jsonify({"ok": True, "filas": data_loader_pg.get_clientes_distribucion_pg()})
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)}), 500


@app.route("/api/clientes_distribucion", methods=["POST"])
@admin_requerido
def api_subir_clientes_distribucion():
    """Reemplaza la lista completa de clientes de Distribucion con la
    del Excel que sube el usuario (export de SAP con los clientes de
    lista de precios 53 / distribuidor)."""
    archivo = request.files.get("archivo")
    if not archivo or not archivo.filename:
        return jsonify({"ok": False, "msg": "No se recibio ningun archivo."}), 400
    if not archivo.filename.lower().endswith(".xlsx"):
        return jsonify({"ok": False, "msg": "El archivo debe ser .xlsx."}), 400

    try:
        df = pd.read_excel(io.BytesIO(archivo.read()))
    except Exception as e:
        return jsonify({"ok": False, "msg": f"No se pudo leer el Excel: {e}"}), 400

    try:
        r = data_loader_pg.cargar_clientes_distribucion_pg(df, session.get("usuario", "admin"))
    except ValueError as e:
        return jsonify({"ok": False, "msg": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "msg": f"Error al guardar: {e}"}), 500

    msg = f"Lista actualizada: {r['guardados']} clientes."
    if r["sin_ventas"]:
        msg += (f" {r['con_ventas']} tienen ventas cargadas y {r['sin_ventas']} todavia no"
                " (quedan marcados para cuando compren).")
    return jsonify({"ok": True, "msg": msg, **r})


@app.route("/subir_ventas")
@admin_requerido
def subir_ventas():
    return render_template("subir_ventas.html",
                           active="subir_ventas",
                           session_nombre=session.get("nombre"))


@app.route("/api/subir_ventas", methods=["POST"])
@admin_requerido
def api_subir_ventas():
    if not USAR_POSTGRES_COMERCIAL:
        return jsonify({"ok": False, "msg": "Esta funcion requiere Postgres (USAR_POSTGRES_COMERCIAL=1)."}), 400

    archivo = request.files.get("archivo")
    if not archivo or not archivo.filename:
        return jsonify({"ok": False, "msg": "No se recibio ningun archivo."}), 400
    if not archivo.filename.lower().endswith(".xlsx"):
        return jsonify({"ok": False, "msg": "El archivo debe ser .xlsx (export directo de SAP, sin convertir)."}), 400

    try:
        df = pd.read_excel(io.BytesIO(archivo.read()))
    except Exception as e:
        return jsonify({"ok": False, "msg": f"No se pudo leer el Excel: {e}"}), 400

    if "TIPO VENTA" in df.columns:
        df = df.rename(columns={"TIPO VENTA": "TIPO_VENTA"})
    faltantes = [c for c in COLUMNAS_SAP_REQUERIDAS if c not in df.columns]
    if faltantes:
        return jsonify({
            "ok": False,
            "msg": f"El archivo no tiene el formato esperado del export de SAP. Faltan columnas: {', '.join(faltantes)}",
        }), 400
    if len(df) == 0:
        return jsonify({"ok": False, "msg": "El archivo esta vacio (0 filas)."}), 400

    try:
        df = data_loader._normalizar_df(df)
        df = data_loader._aplicar_sucursal_logica(df)
        fechas = df["FECHA_CONTA"].dt.date.unique().tolist()
        data_loader_pg.sincronizar_ventas_pg(df, fechas, recalcular_erp=False)
    except Exception as e:
        return jsonify({"ok": False, "msg": f"Error al procesar/subir el archivo: {e}"}), 500

    # La venta recargada cambia el costo de esos meses: se recalcula el
    # ajuste al reporte de margen del ERP (migracion 015) para que el
    # margen siga cuadrando. Si falla, la venta ya quedo cargada igual.
    aviso_margen = ""
    try:
        for ano in sorted({f.year for f in fechas}):
            data_loader_pg.recalcular_ajuste_margen_erp_pg(ano)
    except Exception as e:
        aviso_margen = f" Ojo: no se pudo recalcular el ajuste de margen del ERP ({e})."

    n_filas   = len(df)
    vta_total = round(float(df["TOTAL"].sum()), 0)
    f_min, f_max = min(fechas), max(fechas)
    rango = f_min.strftime("%d/%m/%Y") if f_min == f_max else f"{f_min.strftime('%d/%m/%Y')} - {f_max.strftime('%d/%m/%Y')}"
    filas_fmt = f"{n_filas:,}".replace(",", ".")
    vta_fmt   = data_loader.fmt_clp(vta_total)
    return jsonify({
        "ok": True,
        "filas": n_filas,
        "vta": vta_total,
        "rango": rango,
        "msg": f"OK: {filas_fmt} filas cargadas ({vta_fmt}), {rango}." + aviso_margen,
    })


# ══════════════════════════════════════════════════════
#  MARGEN ERP — sube el reporte "Margen por vendedor" del ERP, que pasa a
#  ser el margen oficial por vendedor y mes (ver migracion 015)
# ══════════════════════════════════════════════════════
def _anos_margen_erp():
    hoy = date.today()
    return [hoy.year - 1, hoy.year]


@app.route("/subir_margen_erp")
@admin_requerido
def subir_margen_erp():
    return render_template("subir_margen_erp.html",
                           active="subir_margen_erp",
                           anos=_anos_margen_erp(),
                           session_nombre=session.get("nombre"))


@app.route("/api/margen_erp/estado")
@admin_requerido
def api_margen_erp_estado():
    try:
        ano = int(request.args.get("ano") or date.today().year)
        return jsonify({"ok": True, **data_loader_pg.estado_margen_erp_pg(ano)})
    except Exception as e:
        return jsonify({"ok": False, "msg": f"Error: {e}"}), 500


@app.route("/api/subir_margen_erp", methods=["POST"])
@admin_requerido
def api_subir_margen_erp():
    archivo = request.files.get("archivo")
    ano = request.form.get("ano")
    if not archivo or not archivo.filename:
        return jsonify({"ok": False, "msg": "No se recibio ningun archivo."}), 400
    if ano not in [str(a) for a in _anos_margen_erp()]:
        return jsonify({"ok": False, "msg": "Elige el año del reporte."}), 400
    if not archivo.filename.lower().endswith(".xlsx"):
        return jsonify({"ok": False, "msg": "El archivo debe ser .xlsx (el reporte tal como sale del ERP)."}), 400
    ano = int(ano)

    tmp_path = _leer_archivo_subido(archivo)
    try:
        filas = data_loader_pg.leer_margen_erp_excel(tmp_path)
    except ValueError as e:
        return jsonify({"ok": False, "msg": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "msg": f"No se pudo leer el Excel: {e}"}), 400
    finally:
        os.remove(tmp_path)
    if not filas:
        return jsonify({"ok": False, "msg": "El reporte no trae ningun mes con datos."}), 400

    try:
        r = data_loader_pg.cargar_margen_erp_pg(filas, ano, cargado_por=session.get("usuario"))
    except Exception as e:
        return jsonify({"ok": False, "msg": f"Error al cargar el reporte: {e}"}), 500

    meses = sorted({f[0] for f in filas})
    rango = data_loader.MESES.get(meses[0], meses[0]) if len(meses) == 1 else \
        f"{data_loader.MESES.get(meses[0], meses[0])} a {data_loader.MESES.get(meses[-1], meses[-1])}"
    vendedores = len({f[1] for f in filas})
    return jsonify({
        "ok": True,
        "msg": f"OK: reporte {ano} cargado ({rango}, {vendedores} vendedores). "
               f"Margen ajustado en {r['ajustados']} combinaciones de vendedor y mes.",
    })


# ══════════════════════════════════════════════════════
#  ANALISTA IA — preguntas en lenguaje natural sobre ventas y compras
#  (agente_ia.py + agente_herramientas.py, migracion 020)
# ══════════════════════════════════════════════════════
@app.route("/agente")
@login_requerido
def agente():
    return render_template("agente.html", active="agente", session_nombre=session.get("nombre"))


@app.route("/api/agente/preguntar", methods=["POST"])
@login_requerido
def api_agente_preguntar():
    d = request.get_json(silent=True) or {}
    try:
        r = agente_ia.responder(d.get("pregunta"), d.get("historial") or [], session.get("usuario"))
        return jsonify({"ok": True, **r})
    except agente_ia.AgenteError as e:
        return jsonify({"ok": False, "msg": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "msg": f"Error inesperado: {e}"}), 500


@app.route("/api/agente/historial")
@login_requerido
def api_agente_historial():
    try:
        return jsonify({"ok": True, "items": agente_ia.historial_usuario(session.get("usuario"))})
    except Exception as e:
        return jsonify({"ok": False, "msg": f"Error: {e}"}), 500


# ══════════════════════════════════════════════════════
#  COTIZACIONES — reporte de cotizaciones del ERP (migracion 018): embudo,
#  seguimiento de las recientes, perdidas y productos no creados
# ══════════════════════════════════════════════════════
def _periodo_cotizaciones():
    hasta = request.args.get("hasta")
    desde = request.args.get("desde")
    hasta = date.fromisoformat(hasta) if hasta else date.today()
    desde = date.fromisoformat(desde) if desde else date(hasta.year, 1, 1)
    return desde, hasta


def _json_cotizaciones(funcion, *args, **kwargs):
    try:
        return jsonify({"ok": True, **data_loader_cotizaciones_pg.a_json(funcion(*args, **kwargs))})
    except Exception as e:
        return jsonify({"ok": False, "msg": f"Error: {e}"}), 500


@app.route("/cotizaciones")
@login_requerido
def cotizaciones():
    return render_template("cotizaciones.html", active="cotizaciones",
                           session_nombre=session.get("nombre"))


@app.route("/api/cotizaciones/opciones")
@login_requerido
def api_cotizaciones_opciones():
    return _json_cotizaciones(data_loader_cotizaciones_pg.opciones)


@app.route("/api/cotizaciones/embudo")
@login_requerido
def api_cotizaciones_embudo():
    desde, hasta = _periodo_cotizaciones()
    return _json_cotizaciones(data_loader_cotizaciones_pg.get_embudo, desde, hasta,
                              request.args.getlist("sucursal"), request.args.getlist("vendedor"))


@app.route("/api/cotizaciones/seguimiento")
@login_requerido
def api_cotizaciones_seguimiento():
    return _json_cotizaciones(data_loader_cotizaciones_pg.get_seguimiento,
                              request.args.getlist("sucursal"), request.args.getlist("vendedor"))


@app.route("/api/cotizaciones/detalle/<int:nro>")
@login_requerido
def api_cotizaciones_detalle(nro):
    return _json_cotizaciones(lambda: {"lineas": data_loader_cotizaciones_pg.get_detalle(nro)})


@app.route("/api/cotizaciones/perdidas")
@login_requerido
def api_cotizaciones_perdidas():
    desde, hasta = _periodo_cotizaciones()
    return _json_cotizaciones(data_loader_cotizaciones_pg.get_perdidas, desde, hasta,
                              request.args.getlist("sucursal"), request.args.getlist("vendedor"))


@app.route("/api/cotizaciones/no_creados")
@login_requerido
def api_cotizaciones_no_creados():
    desde, hasta = _periodo_cotizaciones()
    return _json_cotizaciones(data_loader_cotizaciones_pg.get_no_creados, desde, hasta,
                              request.args.getlist("sucursal"), request.args.getlist("vendedor"))


@app.route("/subir_cotizaciones")
@admin_requerido
def subir_cotizaciones():
    return render_template("subir_cotizaciones.html", active="subir_cotizaciones",
                           columnas=data_loader_cotizaciones_pg.COLUMNAS_ERP,
                           session_nombre=session.get("nombre"))


@app.route("/api/cotizaciones/estado_cargas")
@admin_requerido
def api_cotizaciones_estado_cargas():
    return _json_cotizaciones(data_loader_cotizaciones_pg.estado_cargas)


@app.route("/api/subir_cotizaciones", methods=["POST"])
@admin_requerido
def api_subir_cotizaciones():
    """Recibe UNA parte del reporte (el navegador lee el Excel y lo manda en
    partes de cotizaciones completas: Vercel corta los cuerpos sobre 4,5 MB)."""
    datos = request.get_json(silent=True) or {}
    filas = datos.get("filas") or []
    if not filas:
        return jsonify({"ok": False, "msg": "La parte no trae filas."}), 400
    try:
        filas = data_loader_cotizaciones_pg.normalizar_filas(filas)
    except ValueError as e:
        return jsonify({"ok": False, "msg": str(e)}), 400
    try:
        n = data_loader_cotizaciones_pg.cargar_parte(filas)
    except Exception as e:
        return jsonify({"ok": False, "msg": f"Error al guardar: {e}"}), 500
    fechas = [f[1] for f in filas]
    return jsonify({"ok": True, "filas": len(filas), "cotizaciones": n,
                    "fecha_min": min(fechas).isoformat(), "fecha_max": max(fechas).isoformat()})


@app.route("/api/subir_cotizaciones/fin", methods=["POST"])
@admin_requerido
def api_subir_cotizaciones_fin():
    d = request.get_json(silent=True) or {}
    try:
        data_loader_cotizaciones_pg.registrar_carga(
            (d.get("archivo") or "")[:200], int(d.get("filas") or 0), int(d.get("cotizaciones") or 0),
            d.get("fecha_min"), d.get("fecha_max"), session.get("usuario"))
    except Exception as e:
        return jsonify({"ok": False, "msg": f"Error: {e}"}), 500
    # CRM: las cotizaciones nuevas entran a sus oportunidades y las que ya
    # tienen pedido/factura pasan a ganadas. Si falla, la carga ya quedo.
    try:
        crm = data_loader_crm_pg.sincronizar_pg()
    except Exception as e:
        app.logger.warning("CRM: sincronizacion fallo tras subir cotizaciones: %s", e)
        crm = {"error": str(e)}
    return jsonify({"ok": True, "crm": crm})


# ══════════════════════════════════════════════════════
#  NE X FACTURAR — tabla web (reemplaza el Excel de columnas
#  bloqueadas: el roster sale de vendedor_home, el monto se edita y
#  guarda directo en Postgres)
# ══════════════════════════════════════════════════════
@app.route("/cargar_ne")
@admin_o_jefe_sucursal_requerido
def cargar_ne():
    return render_template("cargar_ne.html",
                           active="cargar_ne",
                           session_nombre=session.get("nombre"))


@app.route("/api/cargar_ne", methods=["GET", "POST"])
@admin_o_jefe_sucursal_requerido
def api_cargar_ne():
    if not USAR_POSTGRES_COMERCIAL:
        return jsonify({"ok": False, "msg": "Esta funcion requiere Postgres (USAR_POSTGRES_COMERCIAL=1)."}), 400
    try:
        if request.method == "GET":
            return jsonify({"ok": True, "filas": data_loader_pg.get_ne_x_facturar_pg(filtro_sucursal=_sucursal_ne_forzada())})

        body = request.get_json(silent=True) or {}
        filas = body.get("filas", [])
        n_guardadas = data_loader_pg.guardar_ne_x_facturar_pg(
            filas, updated_by=session.get("usuario", "admin"), sucursales_permitidas=_sucursal_ne_forzada(),
        )
        return jsonify({"ok": True, "msg": f"Guardado: {n_guardadas} filas de NE x Facturar."})
    except Exception as e:
        return jsonify({"ok": False, "msg": f"Error: {e}"}), 500


# ══════════════════════════════════════════════════════
#  METAS — tabla web (reemplaza metas.xlsx; roster desde
#  vendedor_home, una meta por vendedor/mes/año)
# ══════════════════════════════════════════════════════
@app.route("/cargar_metas")
@admin_requerido
def cargar_metas():
    return render_template("cargar_metas.html",
                           active="cargar_metas",
                           session_nombre=session.get("nombre"))


@app.route("/api/cargar_metas", methods=["GET", "POST"])
@admin_requerido
def api_cargar_metas():
    if not USAR_POSTGRES_COMERCIAL:
        return jsonify({"ok": False, "msg": "Esta funcion requiere Postgres (USAR_POSTGRES_COMERCIAL=1)."}), 400
    try:
        if request.method == "GET":
            hoy = data_loader._hoy()
            ano = int(request.args.get("ano", hoy.year))
            mes = int(request.args.get("mes", hoy.month))
            return jsonify({"ok": True, "ano": ano, "mes": mes, "filas": data_loader_pg.get_metas_roster_pg(ano, mes)})

        body = request.get_json(silent=True) or {}
        ano   = int(body.get("ano"))
        mes   = int(body.get("mes"))
        filas = body.get("filas", [])
        data_loader_pg.guardar_metas_pg(ano, mes, filas)
        return jsonify({"ok": True, "msg": f"Guardado: {len(filas)} metas de {mes:02d}/{ano}."})
    except Exception as e:
        return jsonify({"ok": False, "msg": f"Error: {e}"}), 500


# ══════════════════════════════════════════════════════
#  GESTIONAR VENDEDORES — mover/sacar/reemplazar sin tocar codigo
#  (ver CLAUDE.md, seccion "En Postgres: cambiar de sucursal...")
# ══════════════════════════════════════════════════════
@app.route("/gestionar_vendedores")
@admin_requerido
def gestionar_vendedores():
    return render_template("gestionar_vendedores.html",
                           active="gestionar_vendedores",
                           session_nombre=session.get("nombre"))


@app.route("/api/gestionar_vendedores/datos")
@admin_requerido
def api_gestionar_vendedores_datos():
    if not USAR_POSTGRES_COMERCIAL:
        return jsonify({"ok": False, "msg": "Esta funcion requiere Postgres (USAR_POSTGRES_COMERCIAL=1)."}), 400
    try:
        return jsonify({
            "ok": True,
            "roster": data_loader_pg.get_roster_vendedor_home_pg(),
            "vendedores": data_loader_pg.get_vendedores_con_venta_pg(),
            "sucursales": data_loader.ORDEN_SUCURSALES,
        })
    except Exception as e:
        return jsonify({"ok": False, "msg": f"Error: {e}"}), 500


@app.route("/api/gestionar_vendedores", methods=["POST"])
@admin_requerido
def api_gestionar_vendedores():
    if not USAR_POSTGRES_COMERCIAL:
        return jsonify({"ok": False, "msg": "Esta funcion requiere Postgres (USAR_POSTGRES_COMERCIAL=1)."}), 400
    body = request.get_json(silent=True) or {}
    accion = body.get("accion")
    quien = session.get("usuario", "admin")

    def _fecha(valor):
        return date.fromisoformat(valor) if valor else None

    try:
        if accion == "asignar":
            vendedor = (body.get("vendedor") or "").strip().upper()
            sucursal = body.get("sucursal")
            if not vendedor or not sucursal:
                return jsonify({"ok": False, "msg": "Falta el nombre del vendedor o la sucursal."}), 400
            data_loader_pg.asignar_vendedor_home(vendedor, sucursal, _fecha(body.get("vigente_desde")), updated_by=quien)
            return jsonify({"ok": True, "msg": f"{vendedor} asignado a {sucursal}."})

        if accion == "quitar":
            vendedor = (body.get("vendedor") or "").strip().upper()
            if not vendedor:
                return jsonify({"ok": False, "msg": "Falta el nombre del vendedor."}), 400
            data_loader_pg.quitar_vendedor_home(vendedor)
            return jsonify({"ok": True, "msg": f"{vendedor} sacado del equipo — su venta pasa a 'Otros'."})

        if accion == "reemplazar":
            viejo    = (body.get("nombre_viejo") or "").strip().upper()
            nuevo    = (body.get("nombre_nuevo") or "").strip().upper()
            sucursal = body.get("sucursal")
            if not viejo or not nuevo or not sucursal:
                return jsonify({"ok": False, "msg": "Falta el vendedor que se va, el que entra, o la sucursal."}), 400
            data_loader_pg.reemplazar_vendedor(viejo, nuevo, sucursal, _fecha(body.get("vigente_desde")), updated_by=quien)
            return jsonify({"ok": True, "msg": f"{nuevo} reemplaza a {viejo} en {sucursal} (metas/NE ya transferidas)."})

        return jsonify({"ok": False, "msg": "Accion no reconocida."}), 400
    except Exception as e:
        return jsonify({"ok": False, "msg": f"Error: {e}"}), 500


# ══════════════════════════════════════════════════════
#  GESTIONAR PRODUCTOS COMPRA -- marcar productos como "no se compra"
#  (afecta solo Plan de Compra, Obligatorios y Segunda Linea; el
#  producto sigue visible en Alertas/Distribucion con su stock real).
#  Reemplaza tener que pedir un filtro SQL nuevo cada vez.
# ══════════════════════════════════════════════════════
@app.route("/gestionar_productos_compra")
@admin_inventario_requerido
def gestionar_productos_compra():
    return render_template("gestionar_productos_compra.html",
                           active="gestionar_productos_compra",
                           session_nombre=session.get("nombre"))


@app.route("/api/gestionar_productos_compra/datos")
@admin_inventario_requerido
def api_gestionar_productos_compra_datos():
    try:
        return jsonify({"ok": True, "excluidos": data_loader_exclusion_compra.get_productos_no_comprar()})
    except Exception as e:
        return jsonify({"ok": False, "msg": f"Error: {e}"}), 500


@app.route("/api/gestionar_productos_compra/familias")
@admin_inventario_requerido
def api_gestionar_productos_compra_familias():
    try:
        return jsonify({"ok": True, "familias": data_loader_exclusion_compra.get_familias_productos()})
    except Exception as e:
        return jsonify({"ok": False, "msg": f"Error: {e}"}), 500


@app.route("/api/gestionar_productos_compra/buscar")
@admin_inventario_requerido
def api_gestionar_productos_compra_buscar():
    try:
        q = request.args.get("q", "")
        familia = request.args.get("familia", "") or None
        resultados, total = data_loader_exclusion_compra.buscar_productos(q, familia)
        return jsonify({"ok": True, "resultados": resultados, "total": total})
    except Exception as e:
        return jsonify({"ok": False, "msg": f"Error: {e}"}), 500


@app.route("/api/gestionar_productos_compra", methods=["POST"])
@admin_inventario_requerido
def api_gestionar_productos_compra():
    body = request.get_json(silent=True) or {}
    accion = body.get("accion")
    quien = session.get("usuario", "admin")

    try:
        if accion == "agregar":
            codigo = body.get("codigo")
            if not codigo:
                return jsonify({"ok": False, "msg": "Falta el código del producto."}), 400
            data_loader_exclusion_compra.agregar_no_comprar(int(codigo), motivo=body.get("motivo") or None, updated_by=quien)
            return jsonify({"ok": True, "msg": f"Código {codigo} marcado como 'no se compra'."})

        if accion == "quitar":
            codigo = body.get("codigo")
            if not codigo:
                return jsonify({"ok": False, "msg": "Falta el código del producto."}), 400
            data_loader_exclusion_compra.quitar_no_comprar(int(codigo))
            return jsonify({"ok": True, "msg": f"Código {codigo} vuelve a considerarse para compra."})

        return jsonify({"ok": False, "msg": "Accion no reconocida."}), 400
    except Exception as e:
        return jsonify({"ok": False, "msg": f"Error: {e}"}), 500


# ══════════════════════════════════════════════════════
#  GESTIONAR PRIORIDAD -- promover un producto (tipicamente de
#  Segunda Linea) a la lista curada de Obligatorios/Prioridad, o
#  quitarlo (vuelve solo a Segunda Linea si sigue siendo AAA/M05).
#  Reemplaza editar Productos_Obligatorios.xlsx a mano.
# ══════════════════════════════════════════════════════
@app.route("/gestionar_prioridad")
@admin_inventario_requerido
def gestionar_prioridad():
    return render_template("gestionar_prioridad.html",
                           active="gestionar_prioridad",
                           session_nombre=session.get("nombre"))


@app.route("/api/gestionar_prioridad/datos")
@admin_inventario_requerido
def api_gestionar_prioridad_datos():
    if not USAR_POSTGRES_INVENTARIO:
        return jsonify({"ok": False, "msg": "Esta funcion requiere Postgres (USAR_POSTGRES_INVENTARIO=1)."}), 400
    try:
        return jsonify({"ok": True, "prioridad": data_loader_obligatorios_pg.get_lista_prioridad()})
    except Exception as e:
        return jsonify({"ok": False, "msg": f"Error: {e}"}), 500


@app.route("/api/gestionar_prioridad/familias")
@admin_inventario_requerido
def api_gestionar_prioridad_familias():
    try:
        return jsonify({"ok": True, "familias": data_loader_exclusion_compra.get_familias_productos()})
    except Exception as e:
        return jsonify({"ok": False, "msg": f"Error: {e}"}), 500


@app.route("/api/gestionar_prioridad/buscar")
@admin_inventario_requerido
def api_gestionar_prioridad_buscar():
    try:
        q = request.args.get("q", "")
        familia = request.args.get("familia", "") or None
        # Solo excluye el digito 6 (no 3/7): promover un producto
        # Importado a Prioridad con su equivalente Nacional es
        # justamente la forma de resolverle su "sin injerencia de
        # compra" (ver data_loader_segunda_linea.py). excluir_sm0=True
        # porque no tiene sentido promover algo sin movimiento.
        resultados, total = data_loader_exclusion_compra.buscar_productos(
            q, familia, prefijos_excluidos=data_loader_exclusion_compra.PREFIJOS_FUERA_SEGUNDA_LINEA,
            excluir_sm0=True,
        )
        resultados = [
            {
                "codigo":      r["codigo"],
                "descripcion": r["descripcion"],
                "familia":     r["familia"],
                "subfamilia":  r["subfamilia"],
                "procedencia": "Importado" if r["id_procedencia"] in data_loader_inventario.IDS_IMPORTADO else "Nacional",
            }
            for r in resultados
        ]
        return jsonify({"ok": True, "resultados": resultados, "total": total})
    except Exception as e:
        return jsonify({"ok": False, "msg": f"Error: {e}"}), 500


@app.route("/api/gestionar_prioridad", methods=["POST"])
@admin_inventario_requerido
def api_gestionar_prioridad():
    if not USAR_POSTGRES_INVENTARIO:
        return jsonify({"ok": False, "msg": "Esta funcion requiere Postgres (USAR_POSTGRES_INVENTARIO=1)."}), 400
    body = request.get_json(silent=True) or {}
    accion = body.get("accion")
    quien = session.get("usuario", "admin")

    try:
        if accion == "promover":
            codigo = body.get("codigo")
            procedencia = body.get("procedencia")
            if not codigo or not procedencia:
                return jsonify({"ok": False, "msg": "Falta el código o la procedencia."}), 400
            codigo_equivalente = body.get("codigo_equivalente") or None
            data_loader_obligatorios_pg.promover_a_prioridad(
                int(codigo), procedencia,
                codigo_equivalente=int(codigo_equivalente) if codigo_equivalente else None,
                updated_by=quien,
            )
            return jsonify({"ok": True, "msg": f"Código {codigo} promovido a Prioridad."})

        if accion == "quitar":
            codigo = body.get("codigo")
            if not codigo:
                return jsonify({"ok": False, "msg": "Falta el código del producto."}), 400
            data_loader_obligatorios_pg.quitar_de_prioridad(int(codigo))
            return jsonify({"ok": True, "msg": f"Código {codigo} sacado de Prioridad."})

        return jsonify({"ok": False, "msg": "Accion no reconocida."}), 400
    except ValueError as e:
        return jsonify({"ok": False, "msg": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "msg": f"Error: {e}"}), 500


@app.route("/admin/actualizar_inventario", methods=["POST"])
@admin_inventario_requerido
def admin_actualizar_inventario():
    try:
        resultado = data_loader_inventario.actualizar_desde_archivo()
        return jsonify(resultado)
    except Exception as e:
        return jsonify({"ok": False, "msg": f"Error: {str(e)}"}), 500


# ══════════════════════════════════════════════════════
#  SUBIR INVENTARIO — self-service (reemplaza el flujo de dejar el
#  archivo en data/inventario/ + boton "Actualizar datos")
# ══════════════════════════════════════════════════════
@app.route("/subir_inventario")
@admin_inventario_requerido
def subir_inventario():
    return render_template("subir_inventario.html",
                           active="subir_inventario",
                           session_nombre=session.get("nombre"))


@app.route("/api/subir_inventario", methods=["POST"])
@admin_inventario_requerido
def api_subir_inventario():
    if not USAR_POSTGRES_INVENTARIO:
        return jsonify({"ok": False, "msg": "Esta funcion requiere Postgres (USAR_POSTGRES_INVENTARIO=1)."}), 400

    archivo = request.files.get("archivo")
    if not archivo or not archivo.filename:
        return jsonify({"ok": False, "msg": "No se recibio ningun archivo."}), 400
    if not archivo.filename.lower().endswith(".xlsx"):
        return jsonify({"ok": False, "msg": "El archivo debe ser .xlsx (export directo de SAP, sin convertir)."}), 400

    import tempfile
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False) as tmp:
            tmp.write(archivo.read())
            tmp_path = tmp.name
        df = data_loader_inventario._leer_hoja_con_datos(tmp_path, columnas_esperadas=["CODIGO", "CUP"])
    except Exception as e:
        return jsonify({"ok": False, "msg": f"No se pudo leer el Excel: {e}"}), 400
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)

    faltantes = [c for c in ("CODIGO", "CUP") if c not in df.columns]
    if faltantes:
        return jsonify({
            "ok": False,
            "msg": f"El archivo no tiene el formato esperado del export de SAP. Faltan columnas: {', '.join(faltantes)}",
        }), 400
    if len(df) == 0:
        return jsonify({"ok": False, "msg": "El archivo esta vacio (0 filas)."}), 400

    df["CUP"] = pd.to_numeric(df["CUP"], errors="coerce").fillna(0)
    # Fusiona Datos Duros (Familia/Subfamilia/Grupo/Venta Mensual) --
    # en Postgres desde datos_duros/datos_duros_venta_mensual (funciona
    # igual en Vercel que en local, ver migrations/010_datos_duros.sql);
    # en modo Excel, del archivo local (solo existe en esta maquina). Si
    # no hay nada cargado todavia, cargar_productos/cargar_stock
    # conservan FAMILIA/SUBFAMILIA/GRUPO/venta_mensual que ya estaban en
    # Postgres en vez de borrarlos (ver backfill_inventario.py).
    if USAR_POSTGRES_INVENTARIO:
        df = data_loader_inventario_pg.fusionar_datos_duros_pg(df)
    else:
        df = data_loader_inventario.fusionar_datos_duros(df)

    try:
        data_loader_inventario_pg.sincronizar_inventario_pg(df)
    except Exception as e:
        return jsonify({"ok": False, "msg": f"Error al procesar/subir el archivo: {e}"}), 500

    # Snapshot del inventario recien cargado, con la fecha de HOY.
    #
    # Antes esto solo lo hacia el cron de las 00:23, y quedaba corrido un
    # dia: el inventario se carga cerca de las 09:00, asi que la foto de
    # la madrugada capturaba SIEMPRE la carga del dia anterior. Ademas el
    # fin de semana, sin carga nueva, el cron repetia el mismo valor como
    # si fuera un dato nuevo -- 8 de los primeros 25 dias de la serie son
    # repeticiones (verificado 2026-09-21).
    #
    # Tomandolo aca, cada punto corresponde a un archivo de inventario
    # real y lleva la fecha en que se cargo. El UPSERT por (fecha,
    # sucursal) hace que pise lo que haya escrito el cron esa madrugada,
    # y que dos cargas el mismo dia dejen la ultima.
    #
    # Va en su propio try: si fallara, el inventario YA quedo cargado y
    # seria absurdo devolver error por el historico. Se avisa aparte.
    aviso_snapshot = ""
    try:
        data_loader_nivel_servicio.guardar_snapshot_diario_pg()
    except Exception as e:
        app.logger.warning("Inventario cargado pero fallo el snapshot historico: %s", e)
        aviso_snapshot = " (el historico de inventario no se pudo actualizar)"

    n_filas = len(df)
    filas_fmt = f"{n_filas:,}".replace(",", ".")
    return jsonify({
        "ok": True,
        "filas": n_filas,
        "msg": f"OK: inventario actualizado, {filas_fmt} productos.{aviso_snapshot}",
    })


# ══════════════════════════════════════════════════════
#  SUBIR DATOS DUROS — self-service (reemplaza dejar
#  Datos_Duros_Inventario.xlsx a mano en el servidor). Solo actualiza
#  el archivo en disco -- FAMILIA/SUBFAMILIA/GRUPO/venta_mensual
#  llegan a Postgres en la SIGUIENTE subida de /subir_inventario (que
#  ya fusiona contra este archivo), no hace falta duplicar esa logica
#  aqui.
# ══════════════════════════════════════════════════════
@app.route("/subir_datos_duros")
@admin_inventario_requerido
def subir_datos_duros():
    return render_template("subir_datos_duros.html",
                           active="subir_datos_duros",
                           session_nombre=session.get("nombre"))


@app.route("/api/subir_datos_duros", methods=["POST"])
@admin_inventario_requerido
def api_subir_datos_duros():
    archivo = request.files.get("archivo")
    if not archivo or not archivo.filename:
        return jsonify({"ok": False, "msg": "No se recibio ningun archivo."}), 400
    if not archivo.filename.lower().endswith(".xlsx"):
        return jsonify({"ok": False, "msg": "El archivo debe ser .xlsx."}), 400

    import tempfile
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False) as tmp:
            archivo.save(tmp.name)
            tmp_path = tmp.name
        dd = data_loader_inventario._leer_hoja_con_datos(
            tmp_path, columnas_esperadas=["CODIGO", "FAMILIA", "SUBFAMILIA"]
        )
    except Exception as e:
        return jsonify({"ok": False, "msg": f"No se pudo leer el Excel: {e}"}), 400

    faltantes = [c for c in ("CODIGO", "FAMILIA", "SUBFAMILIA", "GRUPO") if c not in dd.columns]
    if faltantes:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)
        return jsonify({
            "ok": False,
            "msg": f"El archivo no tiene el formato esperado de Datos Duros. Faltan columnas: {', '.join(faltantes)}",
        }), 400
    if len(dd) == 0:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)
        return jsonify({"ok": False, "msg": "El archivo esta vacio (0 filas)."}), 400

    cols_venta = [c for c in dd.columns if c.startswith("VENTA MENSUAL")]

    # Guarda tambien una copia local del Excel -- best-effort. En
    # Vercel el filesystem del proyecto es de solo lectura (Gotcha
    # grave en CLAUDE.md), asi que esto falla ahi; no debe abortar la
    # carga real a Postgres (datos_duros/datos_duros_venta_mensual,
    # ver migrations/010_datos_duros.sql), que es la fuente de verdad
    # en produccion desde 2026-08-27. En local (modo Excel,
    # USAR_POSTGRES_INVENTARIO=0) el archivo local SI es necesario.
    try:
        os.makedirs(data_loader_inventario.DATA_DIR_INVENTARIO, exist_ok=True)
        shutil.copy(tmp_path, data_loader_inventario.DATOS_DUROS_XLSX)
        data_loader_inventario._cache["mod_time_dd"] = None  # forzar relectura la proxima vez
    except OSError:
        pass
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)

    if USAR_POSTGRES_INVENTARIO:
        try:
            data_loader_inventario_pg.sincronizar_datos_duros_pg(dd)
        except Exception as e:
            return jsonify({"ok": False, "msg": f"Archivo leido, pero fallo la carga a Postgres: {e}"}), 500

    n_filas = len(dd)
    filas_fmt = f"{n_filas:,}".replace(",", ".")
    return jsonify({
        "ok": True,
        "filas": n_filas,
        "columnas_venta": cols_venta,
        "msg": (
            f"OK: Datos Duros actualizado, {filas_fmt} productos, "
            f"{len(cols_venta)} columnas de venta mensual detectadas "
            f"({', '.join(cols_venta)}). Se aplica a Postgres en la proxima subida de stock (/subir_inventario)."
        ),
    })


# ══════════════════════════════════════════════════════
#  SUBIR COMPRAS / RECEPCIONES — self-service (reemplaza dejar
#  Compras_20XX.xlsx / Recepciones_20XX.xlsx a mano en el servidor).
#  Cada carga reemplaza SOLO el año elegido (no el otro), tanto en el
#  archivo local (ground truth Excel, ver data_loader_adquisiciones.py)
#  como en Postgres.
# ══════════════════════════════════════════════════════
@app.route("/subir_compras")
@admin_adquisiciones_requerido
def subir_compras():
    return render_template("subir_compras.html",
                           active="subir_compras",
                           anos_subida=_anos_subida_adq(),
                           session_nombre=session.get("nombre"))


def _anos_subida_adq():
    """Años que se pueden subir en Compras/Recepciones: el actual y el
    anterior (antes fijo en 2025/2026; en enero 2027 pasa a 2026/2027)."""
    hoy = date.today()
    return [hoy.year - 1, hoy.year]


def _leer_archivo_subido(archivo, tmp_suffix=".xlsx"):
    import tempfile
    with tempfile.NamedTemporaryFile(suffix=tmp_suffix, delete=False) as tmp:
        archivo.save(tmp.name)
        return tmp.name


@app.route("/api/subir_compras", methods=["POST"])
@admin_adquisiciones_requerido
def api_subir_compras():
    if not USAR_POSTGRES_ADQUISICIONES:
        return jsonify({"ok": False, "msg": "Esta funcion requiere Postgres (USAR_POSTGRES_ADQUISICIONES=1)."}), 400

    archivo = request.files.get("archivo")
    ano = request.form.get("ano")
    if not archivo or not archivo.filename:
        return jsonify({"ok": False, "msg": "No se recibio ningun archivo."}), 400
    anos_ok = [str(a) for a in _anos_subida_adq()]
    if ano not in anos_ok:
        return jsonify({"ok": False, "msg": f"Falta indicar el año ({anos_ok[0]} o {anos_ok[1]})."}), 400
    if not archivo.filename.lower().endswith(".xlsx"):
        return jsonify({"ok": False, "msg": "El archivo debe ser .xlsx."}), 400
    ano = int(ano)

    tmp_path = None
    try:
        tmp_path = _leer_archivo_subido(archivo)
        xl = None
        try:
            try:
                xl = pd.ExcelFile(tmp_path, engine="calamine")
            except Exception:
                xl = pd.ExcelFile(tmp_path)
            df = data_loader_adquisiciones._hoja_con_datos(xl)
        finally:
            # Cerrar el handle ANTES de que el except de mas abajo intente
            # os.remove(tmp_path) -- un finally en el try/except externo
            # corre DESPUES del cuerpo del except (incluido su return), asi
            # que cerrar alla no alcanza a tiempo (bug real encontrado
            # 2026-08-26: PermissionError de Windows al intentar borrar un
            # archivo que ExcelFile todavia tenia abierto).
            if xl is not None:
                xl.close()
    except Exception as e:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)
        return jsonify({"ok": False, "msg": f"No se pudo leer el Excel: {e}"}), 400

    faltantes = [c for c in data_loader_adquisiciones.COLUMNAS_ESPERADAS if c not in df.columns]
    if faltantes:
        os.remove(tmp_path)
        return jsonify({"ok": False, "msg": f"Faltan columnas esperadas: {', '.join(sorted(faltantes))}"}), 400
    if len(df) == 0:
        os.remove(tmp_path)
        return jsonify({"ok": False, "msg": "El archivo esta vacio (0 filas)."}), 400

    df["FECHA_CREACION"] = pd.to_datetime(df["FECHA_CREACION"])
    df = df[~df["NOMBRE_PROVEEDOR"].isin(data_loader_adquisiciones.PROVEEDORES_EXCLUIDOS)]

    # Reemplaza el Excel local (ground truth) para este año -- mismo
    # nombre fijo que ya usa data_loader_adquisiciones.py. Best-effort:
    # en Vercel el filesystem del proyecto es de solo lectura (solo
    # /tmp es escribible), asi que esto falla ahi -- no debe abortar
    # la carga real a Postgres, que es la fuente de verdad en produccion.
    destino = data_loader_adquisiciones.ruta_compras_xlsx(ano)
    try:
        os.makedirs(data_loader_adquisiciones.DATA_DIR_ADQUISICIONES, exist_ok=True)
        shutil.copy(tmp_path, destino)
        data_loader_adquisiciones._cache_compras[ano] = {"df": None, "mod_time": None}
    except OSError:
        pass
    finally:
        os.remove(tmp_path)

    try:
        import scripts.backfill_adquisiciones as ba
        ba.cargar_compras(ano, df)
    except Exception as e:
        return jsonify({"ok": False, "msg": f"Archivo guardado, pero fallo la carga a Postgres: {e}"}), 500

    n_filas = len(df)
    return jsonify({
        "ok": True,
        "filas": n_filas,
        "msg": f"OK: Compras {ano} actualizado, {n_filas:,}".replace(",", ".") + " filas.",
    })


@app.route("/api/subir_recepciones", methods=["POST"])
@admin_adquisiciones_requerido
def api_subir_recepciones():
    if not USAR_POSTGRES_ADQUISICIONES:
        return jsonify({"ok": False, "msg": "Esta funcion requiere Postgres (USAR_POSTGRES_ADQUISICIONES=1)."}), 400

    archivo = request.files.get("archivo")
    ano = request.form.get("ano")
    if not archivo or not archivo.filename:
        return jsonify({"ok": False, "msg": "No se recibio ningun archivo."}), 400
    anos_ok = [str(a) for a in _anos_subida_adq()]
    if ano not in anos_ok:
        return jsonify({"ok": False, "msg": f"Falta indicar el año ({anos_ok[0]} o {anos_ok[1]})."}), 400
    if not archivo.filename.lower().endswith(".xlsx"):
        return jsonify({"ok": False, "msg": "El archivo debe ser .xlsx."}), 400
    ano = int(ano)

    tmp_path = None
    try:
        tmp_path = _leer_archivo_subido(archivo)
        try:
            df = pd.read_excel(tmp_path, engine="calamine")
        except Exception:
            df = pd.read_excel(tmp_path)
    except Exception as e:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)
        return jsonify({"ok": False, "msg": f"No se pudo leer el Excel: {e}"}), 400

    columnas_esperadas_recepciones = ["FECHA_RECEPCION", "N_OC", "TOTAL_CLP", "NOMBRE_PROVEEDOR"]
    faltantes = [c for c in columnas_esperadas_recepciones if c not in df.columns]
    if faltantes:
        os.remove(tmp_path)
        return jsonify({"ok": False, "msg": f"Faltan columnas esperadas: {', '.join(faltantes)}"}), 400
    if len(df) == 0:
        os.remove(tmp_path)
        return jsonify({"ok": False, "msg": "El archivo esta vacio (0 filas)."}), 400

    df["FECHA_RECEPCION"] = pd.to_datetime(df["FECHA_RECEPCION"])
    df = df[~df["NOMBRE_PROVEEDOR"].isin(data_loader_adquisiciones.PROVEEDORES_EXCLUIDOS)]

    # Best-effort -- ver comentario equivalente en /api/subir_compras.
    destino = data_loader_adquisiciones.ruta_recepciones_xlsx(ano)
    try:
        os.makedirs(data_loader_adquisiciones.DATA_DIR_ADQUISICIONES, exist_ok=True)
        shutil.copy(tmp_path, destino)
        data_loader_adquisiciones._cache_recepciones[ano] = {"df": None, "mod_time": None}
    except OSError:
        pass
    finally:
        os.remove(tmp_path)

    try:
        import scripts.backfill_adquisiciones as ba
        ba.cargar_recepciones(ano, df)
    except Exception as e:
        return jsonify({"ok": False, "msg": f"Archivo guardado, pero fallo la carga a Postgres: {e}"}), 500

    n_filas = len(df)
    return jsonify({
        "ok": True,
        "filas": n_filas,
        "msg": f"OK: Recepciones {ano} actualizado, {n_filas:,}".replace(",", ".") + " filas.",
    })


# ══════════════════════════════════════════════════════
#  FECHA DE CORTE ("Datos al") -- selector global para ver el
#  dashboard Comercial como se veia en una fecha anterior a la ultima
#  carga. Guardado en sesion (mismo mecanismo que _sucursal_forzada()/
#  _canal_forzado()), leido por cada get_*_pg via _fecha_corte_sesion().
#  Pedido explicito del usuario 2026-09-02.
# ══════════════════════════════════════════════════════
@app.route("/api/fecha_corte", methods=["GET", "POST"])
@login_requerido
def api_fecha_corte():
    if not USAR_POSTGRES_COMERCIAL:
        return jsonify({"ok": False, "msg": "Esta funcion requiere Postgres (USAR_POSTGRES_COMERCIAL=1)."}), 400
    body = (request.get_json(silent=True) or {}) if request.method == "POST" else {}
    # area=adquisiciones: fecha propia de Adquisiciones (otra clave de
    # sesion y otro tope: la ultima compra/recepcion, no la ultima venta).
    es_adq = (request.args.get("area") or body.get("area")) == "adquisiciones"
    clave = "fecha_corte_adq" if es_adq else "fecha_corte"
    try:
        if es_adq:
            fecha_real = data_loader_adquisiciones_pg.fecha_datos_real_adq_pg()
        else:
            fecha_real = data_loader_pg.fecha_datos_real_pg()
    except Exception as e:
        return jsonify({"ok": False, "msg": f"Error: {e}"}), 500

    if request.method == "GET":
        return jsonify({
            "ok": True,
            "fecha_real": fecha_real.isoformat(),
            "fecha_corte": session.get(clave),
        })

    valor = body.get("fecha_corte")
    if not valor:
        session.pop(clave, None)
        return jsonify({"ok": True, "fecha_real": fecha_real.isoformat(), "fecha_corte": None})

    try:
        elegida = date.fromisoformat(valor)
    except ValueError:
        return jsonify({"ok": False, "msg": "Fecha invalida."}), 400
    if elegida > fecha_real:
        return jsonify({"ok": False, "msg": f"No puedes elegir una fecha posterior a la ultima cargada ({fecha_real.strftime('%d/%m/%Y')})."}), 400

    session[clave] = elegida.isoformat()
    return jsonify({"ok": True, "fecha_real": fecha_real.isoformat(), "fecha_corte": session[clave]})


# ══════════════════════════════════════════════════════
#  API — DATOS REALES
# ══════════════════════════════════════════════════════
@app.route("/api/resumen")
@login_requerido
def api_resumen():
    try:
        if USAR_POSTGRES_COMERCIAL:
            return jsonify(data_loader_pg.get_resumen_pg(filtro_sucursal=_sucursal_forzada(), filtro_canal=_canal_forzado(), fecha_corte=_fecha_corte_sesion()))
        return jsonify(data_loader.get_resumen(filtro_sucursal=_sucursal_forzada()))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/ventas_por_mes")
@login_requerido
def api_ventas_por_mes():
    try:
        if USAR_POSTGRES_COMERCIAL:
            return jsonify(data_loader_pg.get_ventas_por_mes_pg(filtro_sucursal=_sucursal_forzada(), filtro_canal=_canal_forzado(), fecha_corte=_fecha_corte_sesion()))
        return jsonify(data_loader.get_ventas_por_mes(filtro_sucursal=_sucursal_forzada()))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/ventas_por_sucursal")
@login_requerido
def api_ventas_por_sucursal():
    try:
        if USAR_POSTGRES_COMERCIAL:
            return jsonify(data_loader_pg.get_ventas_por_sucursal_pg(filtro_sucursal=_sucursal_forzada(), filtro_canal=_canal_forzado(), fecha_corte=_fecha_corte_sesion()))
        return jsonify(data_loader.get_ventas_por_sucursal(filtro_sucursal=_sucursal_forzada()))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/filtros_proyeccion")
@login_requerido
def api_filtros_proyeccion():
    try:
        if USAR_POSTGRES_COMERCIAL:
            return jsonify(data_loader_pg.get_filtros_proyeccion_pg(filtro_sucursal=_sucursal_forzada(), filtro_canal=_canal_forzado(),
                                                                  fecha_corte=_fecha_corte_sesion()))
        return jsonify(data_loader.get_filtros_proyeccion(filtro_sucursal=_sucursal_forzada()))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/proyeccion", methods=["POST"])
@login_requerido
def api_proyeccion():
    try:
        filtros = request.get_json(silent=True) or {}
        if _sucursal_forzada():
            filtros["sucursal"] = _sucursal_forzada()
        if _canal_forzado():
            filtros["tipo_venta"] = _canal_forzado()
        if USAR_POSTGRES_COMERCIAL:
            return jsonify(data_loader_pg.get_proyeccion_pg(filtros, fecha_corte=_fecha_corte_sesion()))
        return jsonify(data_loader.get_proyeccion(filtros))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/metas", methods=["POST"])
@login_requerido
def api_metas():
    try:
        filtros = request.get_json(silent=True) or {}
        if _sucursal_forzada():
            filtros["sucursal"] = _sucursal_forzada()
        if _canal_forzado():
            filtros["tipo_venta"] = _canal_forzado()
        if USAR_POSTGRES_COMERCIAL:
            return jsonify(data_loader_pg.get_seguimiento_metas_pg(filtros, fecha_corte=_fecha_corte_sesion()))
        return jsonify(data_loader.get_seguimiento_metas(filtros))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/ppto")
@login_requerido
def ppto():
    return render_template("ppto.html",
                           active="ppto",
                           session_nombre=session.get("nombre"))


@app.route("/api/ppto", methods=["GET", "POST"])
@login_requerido
def api_ppto():
    try:
        if USAR_POSTGRES_COMERCIAL:
            return jsonify(data_loader_pg.get_seguimiento_ppto_pg(filtro_sucursal=_sucursal_forzada(), filtro_canal=_canal_forzado(), fecha_corte=_fecha_corte_sesion()))
        return jsonify(data_loader.get_seguimiento_ppto(filtro_sucursal=_sucursal_forzada()))
    except Exception as e:
        return jsonify({"error": str(e)}), 500



@app.route("/vta_acum")
@login_requerido
def vta_acum():
    return render_template("vta_acum.html",
                           active="vta_acum",
                           session_nombre=session.get("nombre"))


@app.route("/api/filtros_vta_acum")
@login_requerido
def api_filtros_vta_acum():
    try:
        if USAR_POSTGRES_COMERCIAL:
            datos = data_loader_pg.get_filtros_vta_acum_pg(filtro_sucursal=_sucursal_forzada(), filtro_canal=_canal_forzado(),
                                                           filtro_vendedor=_vendedor_forzado(), fecha_corte=_fecha_corte_sesion())
            if _vendedor_forzado():
                for cat in CATEGORIAS_OCULTAS_VENDEDOR:
                    datos["categorias"].pop(cat, None)
            return jsonify(datos)
        return jsonify(data_loader.get_filtros_vta_acum(filtro_sucursal=_sucursal_forzada()))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/vta_acum", methods=["POST"])
@login_requerido
def api_vta_acum():
    try:
        filtros = request.get_json(silent=True) or {}
        if _sucursal_forzada():
            filtros["sucursal"] = _sucursal_forzada()
        if _canal_forzado():
            filtros["tipo_venta"] = _canal_forzado()
        if _vendedor_forzado():
            filtros["vendedor"] = [_vendedor_forzado()]
        if USAR_POSTGRES_COMERCIAL:
            return jsonify(data_loader_pg.get_vta_acum_pg(filtros, fecha_corte=_fecha_corte_sesion()))
        return jsonify(data_loader.get_vta_acum(filtros))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/vta_mes_mg")
@login_requerido
def vta_mes_mg():
    return render_template("vta_mes_mg.html",
                           active="vta_mes_mg",
                           session_nombre=session.get("nombre"))


@app.route("/api/vta_mes_mg", methods=["POST"])
@login_requerido
def api_vta_mes_mg():
    try:
        filtros = request.get_json(silent=True) or {}
        if _sucursal_forzada():
            filtros["sucursal"] = _sucursal_forzada()
        if _canal_forzado():
            filtros["tipo_venta"] = _canal_forzado()
        if _vendedor_forzado():
            filtros["vendedor"] = [_vendedor_forzado()]
            if filtros.get("categoria") in CATEGORIAS_OCULTAS_VENDEDOR:
                filtros["categoria"] = "marca"
            return jsonify(_sin_margen(data_loader_pg.get_vta_mes_mg_acum_pg(filtros, fecha_corte=_fecha_corte_sesion())))
        if USAR_POSTGRES_COMERCIAL:
            return jsonify(data_loader_pg.get_vta_mes_mg_acum_pg(filtros, fecha_corte=_fecha_corte_sesion()))
        return jsonify(data_loader.get_vta_mes_mg_acum(filtros))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/vta_mg_mensual")
@login_requerido
def vta_mg_mensual():
    return render_template("vta_mg_mensual.html",
                           active="vta_mg_mensual",
                           session_nombre=session.get("nombre"))


@app.route("/api/vta_mg_mensual", methods=["POST"])
@login_requerido
def api_vta_mg_mensual():
    try:
        filtros = request.get_json(silent=True) or {}
        if _sucursal_forzada():
            filtros["sucursal"] = _sucursal_forzada()
        if _canal_forzado():
            filtros["tipo_venta"] = _canal_forzado()
        if USAR_POSTGRES_COMERCIAL:
            return jsonify(data_loader_pg.get_vta_mg_mensual_pg(filtros, fecha_corte=_fecha_corte_sesion()))
        return jsonify(data_loader.get_vta_mg_mensual(filtros))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/vta_mg")
@login_requerido
def vta_mg():
    return render_template("vta_mg.html",
                           active="vta_mg",
                           session_nombre=session.get("nombre"))


@app.route("/api/vta_mg", methods=["POST"])
@login_requerido
def api_vta_mg():
    try:
        filtros = request.get_json(silent=True) or {}
        if _sucursal_forzada():
            filtros["sucursal"] = _sucursal_forzada()
        if _canal_forzado():
            filtros["tipo_venta"] = _canal_forzado()
        if USAR_POSTGRES_COMERCIAL:
            return jsonify(data_loader_pg.get_vta_mg_pg(filtros, fecha_corte=_fecha_corte_sesion()))
        return jsonify(data_loader.get_vta_mg(filtros))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ══════════════════════════════════════════════════════
#  ARRANQUE
# ══════════════════════════════════════════════════════
if __name__ == "__main__":
    puerto = int(os.environ.get("PORT", 5000))
    print("")
    print("  ╔══════════════════════════════════════╗")
    print("  ║   CASAMUSA — Dashboard de Gerencia   ║")
    print("  ╚══════════════════════════════════════╝")
    print("")
    print(f"  Abre tu navegador en: http://localhost:{puerto}")
    print("")
    app.run(debug=False, host="0.0.0.0", port=puerto)
