"""Agendamiento de despachos y retiros (migracion 031, 2026-12-18).

Reemplaza el formulario de Google "Agendamientos de Despachos". Proceso
independiente a proposito (pedido de David): NO se cruza con ventas, OV ni
maestros -- se guarda tal cual lo escribe el vendedor. La etapa 2 (panel de
gestion de Logistica) mueve los estados, asigna chofer y reprograma.
"""
import datetime as dt
import re
from zoneinfo import ZoneInfo

import db

TIPOS = {
    "despacho_cliente":     "Despacho a cliente",
    "retiro_proveedor":     "Retiro de proveedor",
    "devolucion_proveedor": "Devolución a proveedor",
}

SUCURSALES = ["CH", "LC", "MR", "MT", "SI", "MP"]

ESTADOS = {
    "solicitado":     "Solicitado",
    "en_preparacion": "En preparación de bodega",
    "asignado":       "Asignado a chofer",
    "en_ruta":        "En ruta",
    "realizado":      "Realizado",
    "no_realizado":   "No realizado",
    "cancelado":      "Cancelado",
}

COMUNAS_RM = [
    "Alhué", "Buin", "Calera de Tango", "Cerrillos", "Cerro Navia", "Colina", "Conchalí",
    "Curacaví", "El Bosque", "El Monte", "Estación Central", "Huechuraba", "Independencia",
    "Isla de Maipo", "La Cisterna", "La Florida", "La Granja", "La Pintana", "La Reina",
    "Lampa", "Las Condes", "Lo Barnechea", "Lo Espejo", "Lo Prado", "Macul", "Maipú",
    "María Pinto", "Melipilla", "Ñuñoa", "Padre Hurtado", "Paine", "Pedro Aguirre Cerda",
    "Peñaflor", "Peñalolén", "Pirque", "Providencia", "Pudahuel", "Puente Alto", "Quilicura",
    "Quinta Normal", "Recoleta", "Renca", "San Bernardo", "San Joaquín", "San José de Maipo",
    "San Miguel", "San Pedro", "San Ramón", "Santiago", "Talagante", "Tiltil", "Vitacura",
]
# Fuera de Santiago la planilla anotaba la region (o "Transporte" cuando se
# entrega en una agencia de transporte) -- se mantiene igual.
REGIONES = [
    "Arica y Parinacota", "Tarapacá", "Antofagasta", "Atacama", "Coquimbo", "Valparaíso",
    "O'Higgins", "Maule", "Ñuble", "Biobío", "La Araucanía", "Los Ríos", "Los Lagos",
    "Aysén", "Magallanes",
]
TRANSPORTE = "Transporte (agencia)"
COMUNAS = set(COMUNAS_RM) | set(REGIONES) | {TRANSPORTE}

# Sufijo de la cuenta de vendedor -> sucursal sugerida en el formulario.
SUFIJO_SUCURSAL = {"mp": "MP", "ch": "CH", "mt": "MT", "mr": "MR", "lc": "LC", "si": "SI", "cmd": "SI"}


def hoy():
    return dt.datetime.now(ZoneInfo("America/Santiago")).date()


def sucursal_sugerida(usuario, sucursal_sesion=None):
    if isinstance(sucursal_sesion, str) and sucursal_sesion in SUCURSALES:
        return sucursal_sesion
    suf = (usuario or "").rsplit(".", 1)[-1].lower() if "@" not in (usuario or "") else ""
    return SUFIJO_SUCURSAL.get(suf)


OTRO_VENDEDOR = "__otro"


def _vendedor(datos, vendedores):
    """Vendedor de la venta (migracion 036). vendedores = {usuario: {nombre, sucursales}}
    (cuentas de Musa360 que venden, armado en app.py). Si no tiene cuenta se
    escribe el nombre (vendedor_usuario = "__otro"): queda anotado, pero no
    puede seguirlo en Mis despachos."""
    u = str(datos.get("vendedor_usuario") or "").strip()
    if u and u != OTRO_VENDEDOR:
        if u not in vendedores:
            raise ValueError("Elige el vendedor de la lista.")
        return vendedores[u]["nombre"], u
    nombre = re.sub(r"\s+", " ", str(datos.get("vendedor") or "")).strip()
    if not u or len(nombre) < 3:
        raise ValueError("Indica el vendedor de la venta." if not u else "Escribe el nombre del vendedor.")
    return nombre[:80], None


def config(usuario, sucursal_sesion=None, vendedores=None):
    vendedores = vendedores or {}
    return {
        "vendedores": [{"usuario": k, "nombre": v["nombre"], "sucursales": v["sucursales"]}
                       for k, v in sorted(vendedores.items(), key=lambda x: x[1]["nombre"])],
        "vendedor_yo": usuario if usuario in vendedores else None,
        "tipos": [{"valor": k, "nombre": v} for k, v in TIPOS.items()],
        "sucursales": SUCURSALES,
        "sucursal_sugerida": sucursal_sugerida(usuario, sucursal_sesion),
        "comunas_rm": COMUNAS_RM,
        "regiones": REGIONES,
        "transporte": TRANSPORTE,
        "hoy": hoy().isoformat(),
    }


def numero_de(did):
    return f"D-{did:05d}"


def _texto(datos, campo, nombre, minimo=1, maximo=300):
    v = re.sub(r"\s+", " ", str(datos.get(campo) or "")).strip()
    if len(v) < minimo:
        raise ValueError(f"Falta {nombre}.")
    return v[:maximo]


def _hora(valor, nombre):
    try:
        return dt.time.fromisoformat(str(valor or "").strip()[:5])
    except ValueError:
        raise ValueError(f"Indica el {nombre} (hh:mm).")


def validar(datos, vendedores=None):
    """Valida y normaliza lo que viene del formulario. Lanza ValueError con
    un mensaje para el vendedor. Con vendedores (dict de app.py) exige y
    devuelve tambien el vendedor de la venta."""
    tipo = datos.get("tipo")
    if tipo not in TIPOS:
        raise ValueError("Elige el tipo de solicitud.")
    try:
        fecha = dt.date.fromisoformat(str(datos.get("fecha_entrega") or ""))
    except ValueError:
        raise ValueError("Indica la fecha de entrega.")
    if fecha < hoy():
        raise ValueError("La fecha de entrega no puede ser anterior a hoy.")
    if fecha > hoy() + dt.timedelta(days=120):
        raise ValueError("La fecha de entrega está a más de 4 meses; revísala.")
    if fecha.weekday() == 6:
        raise ValueError("No hay despachos los domingos; elige otro día.")
    sucursal = datos.get("sucursal")
    if sucursal not in SUCURSALES:
        raise ValueError("Elige la sucursal de origen.")
    comuna = (datos.get("comuna") or "").strip()
    if comuna not in COMUNAS:
        raise ValueError("Elige la comuna de destino de la lista.")
    ini = _hora(datos.get("hora_inicio"), "horario de inicio")
    fin = _hora(datos.get("hora_cierre"), "horario de cierre")
    if fin <= ini:
        raise ValueError("El horario de cierre debe ser después del de inicio.")
    telefono = _texto(datos, "telefono", "el teléfono de contacto", 1, 40)
    if len(re.sub(r"\D", "", telefono)) < 8:
        raise ValueError("El teléfono de contacto debe tener al menos 8 dígitos.")
    extra = {}
    if vendedores is not None:
        extra["vendedor"], extra["vendedor_usuario"] = _vendedor(datos, vendedores)
    return {
        **extra,
        "tipo": tipo,
        "fecha_entrega": fecha,
        "nombre": _texto(datos, "nombre", "el nombre del cliente o proveedor", 2, 150),
        "documento": _texto(datos, "documento", "el número de OV / OC", 1, 60),
        "sucursal": sucursal,
        "direccion": _texto(datos, "direccion", "la dirección de destino", 5, 250),
        "comuna": comuna,
        "hora_inicio": ini,
        "hora_cierre": fin,
        "contacto": _texto(datos, "contacto", "la persona de contacto", 2, 120),
        "telefono": telefono,
        "observaciones": (str(datos.get("observaciones") or "").strip()[:1000]) or None,
    }


def crear(datos, usuario, nombre, vendedores):
    d = validar(datos, vendedores)
    with db.conexion_pool() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO despacho (tipo, fecha_entrega, nombre, documento, sucursal, direccion, comuna,
                                         hora_inicio, hora_cierre, contacto, telefono, observaciones,
                                         solicitante, solicitante_nombre, actualizado_por, vendedor, vendedor_usuario)
                   VALUES (%(tipo)s, %(fecha_entrega)s, %(nombre)s, %(documento)s, %(sucursal)s, %(direccion)s,
                           %(comuna)s, %(hora_inicio)s, %(hora_cierre)s, %(contacto)s, %(telefono)s,
                           %(observaciones)s, %(u)s, %(n)s, %(u)s, %(vendedor)s, %(vendedor_usuario)s)
                   RETURNING id""",
                {**d, "u": usuario, "n": nombre},
            )
            did = cur.fetchone()["id"]
            cur.execute(
                "INSERT INTO despacho_evento (despacho_id, usuario, estado_desde, estado_hasta, comentario) "
                "VALUES (%s, %s, NULL, 'solicitado', 'Despacho agendado')",
                (did, usuario),
            )
        conn.commit()
    return did, numero_de(did)


def _fila(r):
    return {
        "id": r["id"],
        "numero": numero_de(r["id"]),
        "tipo": r["tipo"],
        "tipo_nombre": TIPOS.get(r["tipo"], r["tipo"]),
        "fecha_entrega": r["fecha_entrega"].isoformat(),
        "nombre": r["nombre"],
        "documento": r["documento"],
        "sucursal": r["sucursal"],
        "direccion": r["direccion"],
        "comuna": r["comuna"],
        "hora_inicio": r["hora_inicio"].strftime("%H:%M"),
        "hora_cierre": r["hora_cierre"].strftime("%H:%M"),
        "contacto": r["contacto"],
        "telefono": r["telefono"],
        "observaciones": r["observaciones"],
        "estado": r["estado"],
        "estado_nombre": ESTADOS.get(r["estado"], r["estado"]),
        "chofer": r["chofer"],
        "motivo": r["motivo"],
        "solicitante": r["solicitante"],
        "solicitante_nombre": r["solicitante_nombre"],
        "vendedor": r.get("vendedor"),
        "vendedor_usuario": r.get("vendedor_usuario"),
        "creado_en": r["creado_en"].astimezone(ZoneInfo("America/Santiago")).strftime("%d-%m-%Y %H:%M"),
        "intento": r.get("intento") or 1,
        "urgente": bool(r.get("urgente")),
        "fecha_original": (r.get("fecha_original") or r["fecha_entrega"]).isoformat(),
        "origen_numero": numero_de(r["origen_id"]) if r.get("origen_id") else None,
        "reintento_numero": numero_de(r["reintento_id"]) if r.get("reintento_id") else None,
        "reintento_fecha": r["reintento_fecha"].isoformat() if r.get("reintento_fecha") else None,
    }


def listar(usuario, alcance="propios", sucursales=None, desde=None, hasta=None, estado=None, limite=500):
    """alcance: 'propios' (los que agendo el usuario o donde es el vendedor),
    'sucursal' (los de sus sucursales) o 'todos' (Logistica/gerencia)."""
    where, params = [], []
    if alcance == "propios":
        where.append("(solicitante = %s OR vendedor_usuario = %s)"); params += [usuario, usuario]
    elif alcance == "sucursal":
        where.append("sucursal = ANY(%s)"); params.append(list(sucursales or []))
    if desde:
        where.append("fecha_entrega >= %s"); params.append(desde)
    if hasta:
        where.append("fecha_entrega <= %s"); params.append(hasta)
    if estado == "abiertos":
        where.append("estado NOT IN ('realizado', 'no_realizado', 'cancelado')")
    elif estado in ESTADOS:
        where.append("estado = %s"); params.append(estado)
    rodar_pendientes()
    sql = "SELECT d.*, (SELECT r.fecha_entrega FROM despacho r WHERE r.id = d.reintento_id) AS reintento_fecha FROM despacho d"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY fecha_entrega DESC, urgente DESC, hora_inicio, id DESC LIMIT %s"
    params.append(limite)
    return [_fila(r) for r in db.query_all(sql, params)]


def cancelar(did, usuario, motivo=None):
    """Solo quien lo agendo, y solo mientras Logistica no lo haya tomado."""
    with db.conexion_pool() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT solicitante, estado FROM despacho WHERE id = %s FOR UPDATE", (did,))
            r = cur.fetchone()
            if not r:
                raise ValueError("No existe ese despacho.")
            if r["solicitante"] != usuario:
                raise ValueError("Solo quien agendó el despacho puede cancelarlo.")
            if r["estado"] != "solicitado":
                raise ValueError("Logística ya lo está gestionando; pídele a Logística que lo cancele.")
            cur.execute(
                "UPDATE despacho SET estado = 'cancelado', actualizado_en = now(), actualizado_por = %s WHERE id = %s",
                (usuario, did),
            )
            cur.execute(
                "INSERT INTO despacho_evento (despacho_id, usuario, estado_desde, estado_hasta, comentario) "
                "VALUES (%s, %s, 'solicitado', 'cancelado', %s)",
                (did, usuario, ("Cancelado por quien lo agendó" + (f": {motivo.strip()[:300]}" if (motivo or "").strip() else ""))),
            )
        conn.commit()


# ══════════════════════════════════════════════════════════════════════
#  ETAPA 2 -- Panel de gestion de Logistica (2026-12-18)
#  Gestionar, no medir: que hay hoy, que falta asignar, que esta atrasado,
#  cuanta carga lleva cada chofer. Toda accion queda en despacho_evento.
# ══════════════════════════════════════════════════════════════════════
ABIERTOS = ("solicitado", "en_preparacion", "asignado", "en_ruta")
CERRADOS = ("realizado", "no_realizado", "cancelado")
MOTIVOS = {"comercial": "Problema comercial", "logistico": "Problema logístico", "bodega": "Problema de bodega"}
# Sobre esto por chofer y dia el cumplimiento cae (planilla 2025-2026: 9-10 por chofer -> 87,9 %).
CARGA_ALTA_CHOFER = 9


MOTIVO_AUTO = {"sin_cerrar": "Sin cerrar en el día"}


def siguiente_dia_reparto(fecha):
    """Dia siguiente con reparto (lunes a sabado)."""
    d = fecha + dt.timedelta(days=1)
    return d + dt.timedelta(days=1) if d.weekday() == 6 else d


def _crear_reintento(cur, d, comentario_falla):
    """Crea el intento siguiente (URGENTE, sin chofer) de un despacho no
    realizado y los enlaza. d = fila de despacho (dict) ya bloqueada."""
    fecha = max(siguiente_dia_reparto(d["fecha_entrega"]), hoy())
    if fecha.weekday() == 6:
        fecha += dt.timedelta(days=1)
    cur.execute(
        """INSERT INTO despacho (tipo, fecha_entrega, nombre, documento, sucursal, direccion, comuna, hora_inicio,
                                 hora_cierre, contacto, telefono, observaciones, estado, solicitante, solicitante_nombre,
                                 actualizado_por, intento, urgente, fecha_original, origen_id, vendedor, vendedor_usuario)
           VALUES (%(tipo)s, %(f)s, %(nombre)s, %(documento)s, %(sucursal)s, %(direccion)s, %(comuna)s, %(hora_inicio)s,
                   %(hora_cierre)s, %(contacto)s, %(telefono)s, %(observaciones)s, 'solicitado', %(solicitante)s,
                   %(solicitante_nombre)s, 'sistema', %(intento)s, true, %(fo)s, %(id)s, %(vendedor)s, %(vendedor_usuario)s)
           RETURNING id""",
        {**d, "f": fecha, "intento": (d.get("intento") or 1) + 1, "fo": d.get("fecha_original") or d["fecha_entrega"]})
    nuevo = cur.fetchone()["id"]
    cur.execute("UPDATE despacho SET reintento_id = %s WHERE id = %s", (nuevo, d["id"]))
    n = (d.get("intento") or 1) + 1
    cur.execute(
        "INSERT INTO despacho_evento (despacho_id, usuario, estado_desde, estado_hasta, comentario) VALUES (%s, 'sistema', NULL, NULL, %s)",
        (d["id"], f"Pasa automáticamente al {fecha.strftime('%d-%m')} como {n}º intento ({numero_de(nuevo)}), urgente"))
    cur.execute(
        "INSERT INTO despacho_evento (despacho_id, usuario, estado_desde, estado_hasta, comentario) VALUES (%s, 'sistema', NULL, 'solicitado', %s)",
        (nuevo, f"{n}º intento automático de {numero_de(d['id'])} (no realizado el {d['fecha_entrega'].strftime('%d-%m')}: {comentario_falla})"))
    return nuevo, fecha


def rodar_pendientes():
    """Regla de David (18-12-2026): lo que no se realizo en su dia pasa solo
    al dia siguiente como URGENTE. Los que quedaron abiertos de un dia ya
    pasado se cierran como no realizados ('sin_cerrar', cuentan como
    incumplidos) y pasan igual. Se llama al abrir las pantallas (no hay
    tarea programada en el servidor); el candado evita duplicar reintentos."""
    hoy_ = hoy()
    pend = db.query_one(
        """SELECT count(*) AS n FROM despacho WHERE reintento_id IS NULL AND (
               (estado = 'no_realizado')
            OR (fecha_entrega < %s AND estado IN ('solicitado','en_preparacion','asignado','en_ruta')))""", (hoy_,))["n"]
    if not pend:
        return 0
    hechos = 0
    with db.conexion_pool() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(310031)")
            cur.execute(
                """SELECT * FROM despacho WHERE reintento_id IS NULL AND (
                       (estado = 'no_realizado')
                    OR (fecha_entrega < %s AND estado IN ('solicitado','en_preparacion','asignado','en_ruta')))
                   ORDER BY fecha_entrega, id FOR UPDATE""", (hoy_,))
            for d in cur.fetchall():
                if d["estado"] == "no_realizado":
                    cur.execute("SELECT comentario FROM despacho_evento WHERE despacho_id = %s AND estado_hasta = 'no_realizado' ORDER BY id DESC LIMIT 1", (d["id"],))
                    e = cur.fetchone()
                    falla = (e["comentario"] if e else None) or MOTIVOS.get(d["motivo"]) or "no realizado"
                else:
                    falla = MOTIVO_AUTO["sin_cerrar"]
                    cur.execute("UPDATE despacho SET estado = 'no_realizado', motivo = 'sin_cerrar', actualizado_en = now(), "
                                "actualizado_por = 'sistema' WHERE id = %s", (d["id"],))
                    cur.execute(
                        "INSERT INTO despacho_evento (despacho_id, usuario, estado_desde, estado_hasta, comentario) "
                        "VALUES (%s, 'sistema', %s, 'no_realizado', %s)",
                        (d["id"], d["estado"], "Sin cerrar en el día: se cierra como no realizado (cuenta como incumplido)"))
                    d = {**d, "estado": "no_realizado", "motivo": "sin_cerrar"}
                _crear_reintento(cur, d, falla)
                hechos += 1
        conn.commit()
    return hechos


def choferes():
    return [r["nombre"] for r in db.query_all(
        "SELECT nombre FROM despacho_chofer WHERE activo ORDER BY creado_en, nombre")]


def panel(fecha, vendedores=None):
    """Despachos del dia + atrasados (dias anteriores sin cerrar) + resumen."""
    rodar_pendientes()
    filas = [_fila(r) for r in db.query_all(
        """SELECT d.*, (SELECT r.fecha_entrega FROM despacho r WHERE r.id = d.reintento_id) AS reintento_fecha
           FROM despacho d
           WHERE d.fecha_entrega = %s
              OR (d.fecha_entrega < %s AND d.estado IN ('solicitado','en_preparacion','asignado','en_ruta'))
           ORDER BY d.fecha_entrega, d.urgente DESC, d.intento DESC, d.fecha_original, d.hora_inicio, d.id""", (fecha, fecha))]
    del_dia = [f for f in filas if f["fecha_entrega"] == fecha.isoformat()]
    atrasados = [f for f in filas if f["fecha_entrega"] < fecha.isoformat()]
    activos = [f for f in del_dia if f["estado"] != "cancelado"]
    carga = {}
    for f in activos:
        if f["chofer"]:
            carga[f["chofer"]] = carga.get(f["chofer"], 0) + 1
    manana = fecha + dt.timedelta(days=1 if fecha.weekday() != 5 else 2)
    sin_chofer_manana = db.query_one(
        "SELECT count(*) AS n FROM despacho WHERE fecha_entrega = %s AND chofer IS NULL AND estado IN ('solicitado','en_preparacion')",
        (manana,))["n"]
    return {
        "fecha": fecha.isoformat(),
        "hoy": hoy().isoformat(),
        "despachos": del_dia,
        "atrasados": atrasados,
        "resumen": {
            "total": len(activos),
            "por_asignar": sum(1 for f in activos if f["estado"] in ("solicitado", "en_preparacion") and not f["chofer"]),
            "asignados": sum(1 for f in activos if f["estado"] in ("asignado", "en_preparacion", "solicitado") and f["chofer"]),
            "en_ruta": sum(1 for f in activos if f["estado"] == "en_ruta"),
            "realizados": sum(1 for f in activos if f["estado"] == "realizado"),
            "urgentes": sum(1 for f in activos if f["urgente"] and f["estado"] not in CERRADOS),
            "no_realizados": sum(1 for f in activos if f["estado"] == "no_realizado"),
            "atrasados": len(atrasados),
            "sin_chofer_manana": sin_chofer_manana,
            "manana": manana.isoformat(),
        },
        "carga_chofer": [{"chofer": k, "n": v, "alta": v > CARGA_ALTA_CHOFER}
                         for k, v in sorted(carga.items(), key=lambda x: -x[1])],
        "choferes": choferes(),
        "vendedores": config(None, None, vendedores)["vendedores"],
        "motivos": MOTIVOS,
        "motivos_todos": {**MOTIVOS, **MOTIVO_AUTO},
        "estados": ESTADOS,
        "carga_alta": CARGA_ALTA_CHOFER,
        "sucursales": SUCURSALES,
        "tipos": TIPOS,
        "comunas_rm": COMUNAS_RM,
        "regiones": REGIONES,
        "transporte": TRANSPORTE,
    }


SIN_CHOFER = "__sin"


def _maps(*partes):
    from urllib.parse import quote
    return "https://www.google.com/maps/search/?api=1&query=" + quote(", ".join(p for p in partes if p) + ", Chile")


def ruta(fecha, chofer=None):
    """Hoja de ruta del dia (2026-12-22): despachos de un chofer (o de todos,
    agrupados) ordenados por horario. Sin cancelados ni los que ya pasaron a
    otro dia. chofer=SIN_CHOFER -> los que aun no tienen chofer."""
    filtro, params = "", [fecha]
    if chofer == SIN_CHOFER:
        filtro = " AND d.chofer IS NULL"
    elif chofer:
        filtro, params = " AND d.chofer = %s", [fecha, chofer]
    filas = [_fila(r) for r in db.query_all(
        f"""SELECT d.*, NULL::date AS reintento_fecha FROM despacho d
            WHERE d.fecha_entrega = %s AND d.estado <> 'cancelado' AND d.reintento_id IS NULL{filtro}
            ORDER BY d.chofer NULLS LAST, d.urgente DESC, d.hora_inicio, d.hora_cierre, d.comuna, d.id""", params)]
    grupos = {}
    for f in filas:
        f["maps"] = _maps(f["direccion"], f["comuna"])
        grupos.setdefault(f["chofer"] or "Sin chofer", []).append(f)
    salida = []
    for ch, paradas in grupos.items():
        # Ruta completa en Google Maps (hasta 10 paradas: destino + 9 intermedias).
        from urllib.parse import quote
        dirs = [f"{p['direccion']}, {p['comuna']}, Chile" for p in paradas[:10]]
        url = ("https://www.google.com/maps/dir/?api=1&travelmode=driving&destination=" + quote(dirs[-1])
               + ("&waypoints=" + quote("|".join(dirs[:-1])) if len(dirs) > 1 else "")) if dirs else None
        salida.append({"chofer": ch, "paradas": paradas, "maps_ruta": url, "maps_cortada": len(paradas) > 10})
    return {"fecha": fecha.isoformat(), "choferes": salida, "total": len(filas)}


def ruta_excel(fecha, chofer=None):
    """Excel de la hoja de ruta: una hoja por chofer."""
    import io
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    r = ruta(fecha, chofer)
    wb = Workbook()
    wb.remove(wb.active)
    cab = ["#", "Horario", "Despacho", "Tipo", "Cliente / proveedor", "OV / OC", "Vendedor", "Dirección", "Comuna",
           "Contacto", "Teléfono", "Sale de", "Observaciones", "Estado", "Mapa", "Recibió (nombre)", "Hora entrega", "Firma"]
    anchos = [4, 12, 10, 18, 30, 12, 20, 36, 16, 20, 15, 8, 36, 14, 10, 22, 12, 18]
    fondo, linea = PatternFill("solid", fgColor="132647"), Side(style="thin", color="C9CED6")
    usados = set()
    for g in r["choferes"] or [{"chofer": chofer if chofer and chofer != SIN_CHOFER else "Sin despachos", "paradas": []}]:
        nombre = re.sub(r"[\\/*?:\[\]]", "", g["chofer"])[:28] or "Chofer"
        base, n = nombre, 2
        while nombre in usados:
            nombre, n = f"{base[:25]} {n}", n + 1
        usados.add(nombre)
        ws = wb.create_sheet(nombre)
        ws.append([f"Hoja de ruta · {g['chofer']} · {fecha.strftime('%d-%m-%Y')} · {len(g['paradas'])} paradas"])
        ws["A1"].font = Font(bold=True, size=13)
        ws.append([])
        ws.append(cab)
        for c in ws[3]:
            c.font, c.fill = Font(bold=True, color="FFFFFF"), fondo
            c.alignment = Alignment(wrap_text=True, vertical="center")
        for i, p in enumerate(g["paradas"], 1):
            ws.append([i, f"{p['hora_inicio']}–{p['hora_cierre']}", p["numero"], p["tipo_nombre"], p["nombre"], p["documento"],
                       p.get("vendedor") or "", p["direccion"], p["comuna"], p["contacto"], p["telefono"], p["sucursal"], p["observaciones"] or "",
                       ("URGENTE · " if p["urgente"] else "") + p["estado_nombre"], "Abrir", "", "", ""])
            fila = ws.max_row
            ws.cell(fila, 15).hyperlink = p["maps"]
            ws.cell(fila, 15).font = Font(color="1D4ED8", underline="single")
            if p["urgente"]:
                ws.cell(fila, 14).font = Font(bold=True, color="B91C1C")
            for c in ws[fila]:
                c.border = Border(bottom=linea)
                c.alignment = Alignment(wrap_text=True, vertical="top")
            ws.row_dimensions[fila].height = 32
        for i, w in enumerate(anchos, 1):
            ws.column_dimensions[get_column_letter(i)].width = w
        ws.freeze_panes = "A4"
        ws.page_setup.orientation = "landscape"
        ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
        ws.sheet_properties.pageSetUpPr.fitToPage = True
        ws.print_title_rows = "3:3"
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


def historial(did):
    r = db.query_one("SELECT d.*, (SELECT x.fecha_entrega FROM despacho x WHERE x.id = d.reintento_id) AS reintento_fecha "
                     "FROM despacho d WHERE d.id = %s", (did,))
    if not r:
        raise ValueError("No existe ese despacho.")
    ev = db.query_all(
        "SELECT usuario, estado_desde, estado_hasta, comentario, creado_en FROM despacho_evento WHERE despacho_id = %s ORDER BY id",
        (did,))
    return {"despacho": _fila(r), "eventos": [{
        "usuario": e["usuario"], "comentario": e["comentario"],
        "estado_hasta": ESTADOS.get(e["estado_hasta"], e["estado_hasta"]) if e["estado_hasta"] else None,
        "cuando": e["creado_en"].astimezone(ZoneInfo("America/Santiago")).strftime("%d-%m %H:%M"),
    } for e in ev]}


def gestionar(did, accion, usuario, datos, vendedores=None):
    """Acciones de Logistica. accion:
       chofer       {chofer}            asigna/cambia chofer (pasa a 'asignado' si estaba sin asignar)
       estado       {estado}            en_preparacion | asignado | en_ruta | realizado | solicitado
       no_realizado {motivo, comentario}
       reprogramar  {fecha, hora_inicio?, hora_cierre?, comentario}  vuelve a abrirse
       cancelar     {comentario}
    """
    datos = datos or {}
    with db.conexion_pool() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM despacho WHERE id = %s FOR UPDATE", (did,))
            d = cur.fetchone()
            if not d:
                raise ValueError("No existe ese despacho.")
            antes = d["estado"]
            sets, comentario, nuevo = {}, None, antes
            if d.get("reintento_id"):
                raise ValueError(f"Este intento ya se cerró y pasó a {numero_de(d['reintento_id'])}; gestiona ese.")

            if accion == "chofer":
                chofer = re.sub(r"\s+", " ", str(datos.get("chofer") or "")).strip()[:60]
                if antes in CERRADOS:
                    raise ValueError("El despacho ya está cerrado; reprográmalo primero.")
                if not chofer:
                    sets["chofer"] = None
                    if antes == "asignado":
                        nuevo = "solicitado"
                    comentario = "Chofer quitado"
                else:
                    cur.execute("INSERT INTO despacho_chofer (nombre) VALUES (%s) ON CONFLICT DO NOTHING", (chofer,))
                    sets["chofer"] = chofer
                    if antes in ("solicitado", "en_preparacion"):
                        nuevo = "asignado"
                    comentario = f"Chofer: {chofer}" + (f" (antes {d['chofer']})" if d["chofer"] and d["chofer"] != chofer else "")

            elif accion == "estado":
                est = datos.get("estado")
                if est not in ("solicitado", "en_preparacion", "asignado", "en_ruta", "realizado"):
                    raise ValueError("Estado no válido.")
                if antes == "cancelado":
                    raise ValueError("El despacho está cancelado; reprográmalo para reabrirlo.")
                if est in ("asignado", "en_ruta", "realizado") and not d["chofer"]:
                    raise ValueError("Primero asigna un chofer.")
                nuevo = est
                if est == "realizado":
                    sets["motivo"] = None
                comentario = (datos.get("comentario") or "").strip()[:300] or None

            elif accion == "no_realizado":
                motivo = datos.get("motivo")
                if motivo not in MOTIVOS:
                    raise ValueError("Elige el motivo: comercial, logístico o bodega.")
                comentario = (datos.get("comentario") or "").strip()[:300]
                if len(comentario) < 5:
                    raise ValueError("Explica brevemente qué pasó.")
                nuevo, sets["motivo"] = "no_realizado", motivo
                comentario = f"{MOTIVOS[motivo]}: {comentario}"

            elif accion == "reprogramar":
                if antes == "realizado":
                    raise ValueError("El despacho ya se realizó.")
                try:
                    fecha = dt.date.fromisoformat(str(datos.get("fecha") or ""))
                except ValueError:
                    raise ValueError("Indica la nueva fecha.")
                if fecha < hoy():
                    raise ValueError("La nueva fecha no puede ser anterior a hoy.")
                if fecha.weekday() == 6:
                    raise ValueError("No hay despachos los domingos.")
                ini = _hora(datos.get("hora_inicio"), "horario de inicio") if datos.get("hora_inicio") else d["hora_inicio"]
                fin = _hora(datos.get("hora_cierre"), "horario de cierre") if datos.get("hora_cierre") else d["hora_cierre"]
                if fin <= ini:
                    raise ValueError("El horario de cierre debe ser después del de inicio.")
                motivo_txt = (datos.get("comentario") or "").strip()[:300]
                if len(motivo_txt) < 3:
                    raise ValueError("Indica por qué se reprograma.")
                sets.update(fecha_entrega=fecha, hora_inicio=ini, hora_cierre=fin, motivo=None)
                nuevo = "asignado" if d["chofer"] else "solicitado"
                comentario = (f"Reprogramado del {d['fecha_entrega'].strftime('%d-%m')} al {fecha.strftime('%d-%m')}"
                              f" ({ini.strftime('%H:%M')}–{fin.strftime('%H:%M')}): {motivo_txt}")

            elif accion == "editar":
                # Corregir los datos de la tarjeta (2026-12-21, para C. Aliaga).
                # El permiso se revisa en app.py. La fecha se cambia con
                # "reprogramar"; aqui solo datos y horario, cada cambio al historial.
                if antes == "cancelado":
                    raise ValueError("El despacho está cancelado; no se puede editar.")
                base = {k: d[k] for k in ("tipo", "nombre", "documento", "sucursal", "direccion", "comuna",
                                          "contacto", "telefono", "observaciones")}
                base["hora_inicio"] = d["hora_inicio"].strftime("%H:%M")
                base["hora_cierre"] = d["hora_cierre"].strftime("%H:%M")
                base["fecha_entrega"] = max(d["fecha_entrega"], hoy()).isoformat()
                nuevos = validar({**base, **{k: v for k, v in datos.items() if k in base and k != "fecha_entrega"}})
                nuevos.pop("fecha_entrega")
                if datos.get("vendedor_usuario") and vendedores is not None:
                    nuevos["vendedor"], nuevos["vendedor_usuario"] = _vendedor(datos, vendedores)
                etiquetas = {"tipo": "tipo", "nombre": "cliente/proveedor", "documento": "OV/OC", "sucursal": "sucursal",
                             "direccion": "dirección", "comuna": "comuna", "contacto": "contacto", "telefono": "teléfono",
                             "observaciones": "observaciones", "hora_inicio": "desde", "hora_cierre": "hasta",
                             "vendedor": "vendedor"}
                cambios = []
                for k, v in nuevos.items():
                    if k == "vendedor_usuario":
                        if v != d.get(k):
                            sets[k] = v
                        continue
                    if v != d.get(k):
                        sets[k] = v
                        ver = lambda x: x.strftime("%H:%M") if isinstance(x, dt.time) else (TIPOS.get(x, x) if k == "tipo" else (x or "—"))
                        cambios.append(f"{etiquetas[k]}: {ver(d.get(k))} → {ver(v)}")
                if not cambios:
                    raise ValueError("No cambiaste ningún dato.")
                comentario = ("Datos editados · " + "; ".join(cambios))[:1000]

            elif accion == "cancelar":
                if antes in ("realizado", "cancelado"):
                    raise ValueError("Ese despacho ya está cerrado.")
                txt = (datos.get("comentario") or "").strip()[:300]
                if len(txt) < 3:
                    raise ValueError("Indica por qué se cancela.")
                nuevo, comentario = "cancelado", f"Cancelado por Logística: {txt}"
            else:
                raise ValueError("Acción no válida.")

            sets["estado"] = nuevo
            cols = ", ".join(f"{k} = %({k})s" for k in sets)
            cur.execute(f"UPDATE despacho SET {cols}, actualizado_en = now(), actualizado_por = %(u)s WHERE id = %(id)s",
                        {**sets, "u": usuario, "id": did})
            cur.execute(
                "INSERT INTO despacho_evento (despacho_id, usuario, estado_desde, estado_hasta, comentario) VALUES (%s, %s, %s, %s, %s)",
                (did, usuario, antes, nuevo if nuevo != antes else None, comentario))
            if nuevo == "no_realizado":
                # Regla: pasa solo al dia siguiente como urgente (no hay que reagendar).
                cur.execute("SELECT * FROM despacho WHERE id = %s", (did,))
                _crear_reintento(cur, cur.fetchone(), comentario)
            cur.execute("SELECT d.*, (SELECT r.fecha_entrega FROM despacho r WHERE r.id = d.reintento_id) AS reintento_fecha "
                        "FROM despacho d WHERE d.id = %s", (did,))
            fila = _fila(cur.fetchone())
        conn.commit()
    return fila
