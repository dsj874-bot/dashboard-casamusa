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


def config(usuario, sucursal_sesion=None):
    return {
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


def validar(datos):
    """Valida y normaliza lo que viene del formulario. Lanza ValueError con
    un mensaje para el vendedor."""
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
    return {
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


def crear(datos, usuario, nombre):
    d = validar(datos)
    with db.conexion_pool() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO despacho (tipo, fecha_entrega, nombre, documento, sucursal, direccion, comuna,
                                         hora_inicio, hora_cierre, contacto, telefono, observaciones,
                                         solicitante, solicitante_nombre, actualizado_por)
                   VALUES (%(tipo)s, %(fecha_entrega)s, %(nombre)s, %(documento)s, %(sucursal)s, %(direccion)s,
                           %(comuna)s, %(hora_inicio)s, %(hora_cierre)s, %(contacto)s, %(telefono)s,
                           %(observaciones)s, %(u)s, %(n)s, %(u)s)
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
        "creado_en": r["creado_en"].astimezone(ZoneInfo("America/Santiago")).strftime("%d-%m-%Y %H:%M"),
    }


def listar(usuario, alcance="propios", sucursales=None, desde=None, hasta=None, estado=None, limite=500):
    """alcance: 'propios' (los que agendo el usuario), 'sucursal' (los de sus
    sucursales) o 'todos' (Logistica/gerencia)."""
    where, params = [], []
    if alcance == "propios":
        where.append("solicitante = %s"); params.append(usuario)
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
    sql = "SELECT * FROM despacho"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY fecha_entrega DESC, hora_inicio, id DESC LIMIT %s"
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


def choferes():
    return [r["nombre"] for r in db.query_all(
        "SELECT nombre FROM despacho_chofer WHERE activo ORDER BY creado_en, nombre")]


def panel(fecha):
    """Despachos del dia + atrasados (dias anteriores sin cerrar) + resumen."""
    filas = [_fila(r) for r in db.query_all(
        """SELECT * FROM despacho
           WHERE fecha_entrega = %s
              OR (fecha_entrega < %s AND estado IN ('solicitado','en_preparacion','asignado','en_ruta'))
           ORDER BY fecha_entrega, hora_inicio, id""", (fecha, fecha))]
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
            "no_realizados": sum(1 for f in activos if f["estado"] == "no_realizado"),
            "atrasados": len(atrasados),
            "sin_chofer_manana": sin_chofer_manana,
            "manana": manana.isoformat(),
        },
        "carga_chofer": [{"chofer": k, "n": v, "alta": v > CARGA_ALTA_CHOFER}
                         for k, v in sorted(carga.items(), key=lambda x: -x[1])],
        "choferes": choferes(),
        "motivos": MOTIVOS,
        "estados": ESTADOS,
        "carga_alta": CARGA_ALTA_CHOFER,
    }


def historial(did):
    r = db.query_one("SELECT * FROM despacho WHERE id = %s", (did,))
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


def gestionar(did, accion, usuario, datos):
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
            cur.execute("SELECT * FROM despacho WHERE id = %s", (did,))
            fila = _fila(cur.fetchone())
        conn.commit()
    return fila
