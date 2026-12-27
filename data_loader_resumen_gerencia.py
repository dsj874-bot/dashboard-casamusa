"""Resumen diario para la gerencia (2026-12-19, pedido de David).

Cada vez que entra alguien de la gerencia ve primero este resumen: el
ultimo dia con ventas ("ayer"), la semana en curso y el mes, con venta,
margen, nacional/importado, cotizaciones, compras, recepciones,
inventario y alertas. Todo sale de la base con reglas fijas (sin IA).

Se calcula una vez por "huella" de datos (fechas maximas y conteos de
las tablas que usa) y se guarda en resumen_diario (migracion 034); si
se cargan datos nuevos durante el dia, la huella cambia y se recalcula.

Reglas tomadas del resumen que se arma a mano:
  - La venta del dia/semana excluye AJUSTE-ERP-* (va fechado el dia de
    la carga y no es venta de ese dia); el mes SI lo incluye.
  - San Isidro = SE + CMD + CANAL DIGITAL + OF.
  - Importado = procedencia 3 y 7 (columna procedencia de v_ventas).
  - Cotizaciones sin la 627636. Recepcion 75056 / 111767 fuera.
  - Inventario: inventario_valor_diario (migr. 035): TODAS las bodegas con
    transito (incluye ST-Transito), solo Merma afuera (22-12-2026).
"""
import json
import re
from collections import defaultdict
from datetime import date, timedelta

import db

NA = "doc_sap not like 'AJUSTE%%'"
SUC = ("case when sucursal_logica in ('SE','CMD','CANAL DIGITAL','OF') "
       "then 'SI' else sucursal_logica end")
ORDEN_SUC = ["SI", "MT", "MR", "LC", "CH", "MP"]
BODEGA = {"SI-STK": "San Isidro", "LC-STK": "Las Condes", "MT-STK": "Matta",
          "MR-STK": "Manuel Rodríguez", "CH-STK": "Chicureo", "MP-STK": "Maipú"}
COT_EXCLUIDA = "627636"
DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
         "agosto", "septiembre", "octubre", "noviembre", "diciembre"]

# Alertas
MARGEN_BAJO_PCT = 20.0          # factura grande con margen bajo este %
MONTO_FACTURA_GRANDE = 2_000_000
PEDIDO_DIAS_OC = 45             # OC de pedido creadas en estos dias
PEDIDO_DIAS_MIN_RECEP = 7       # y recibidas hace al menos estos dias


def _f(x):
    return float(x or 0)


def _pct(m, v):
    return round(100.0 * m / v, 1) if v else None


def _var(a, b):
    return round(100.0 * (a - b) / b, 1) if b else None


def _fecha_larga(d):
    return f"{DIAS[d.weekday()]} {d.day} de {MESES[d.month - 1]}"


# ─────────────────────────── huella / cache ───────────────────────────
def _huella():
    """Una sola consulta liviana (tablas base, no la vista v_ventas, que es lenta)."""
    r = db.query_one("""
        select (select max(fecha_conta) from ventas) v,
               (select count(*)::text || ':' || coalesce(sum(total),0)::bigint::text
                  from ventas where fecha_conta >= current_date - 45) vn,
               (select max(fecha_creacion)::text || ':' || count(*) filter (where fecha_creacion >= current_date - 60)
                  from compras) c,
               (select max(fecha_recepcion)::text || ':' || count(*) filter (where fecha_recepcion >= current_date - 60)
                  from recepciones) r,
               (select max(fecha) from cotizacion_linea) q,
               (select max(fecha)::text || ':' || coalesce(max(capturado_en)::text, '')
                  from inventario_valor_diario) i""")
    return "|".join(str(r[k]) for k in ("v", "vn", "c", "r", "q", "i")), r["v"]


def obtener(forzar=False):
    """Resumen vigente: lo toma de resumen_diario si la huella no cambio."""
    huella, d = _huella()
    if d is None:
        return {"error": "No hay ventas cargadas."}
    if not forzar:
        row = db.query_one("select datos from resumen_diario where fecha = %s and huella = %s", (d, huella))
        if row:
            datos = row["datos"]
            return datos if isinstance(datos, dict) else json.loads(datos)
    datos = calcular(d)
    datos["huella"] = huella
    db.execute("""insert into resumen_diario (fecha, huella, datos, creado_en)
                  values (%s, %s, %s::jsonb, now())
                  on conflict (fecha) do update set huella = excluded.huella,
                      datos = excluded.datos, creado_en = now()""",
               (d, huella, json.dumps(datos, default=str)))
    return datos


# ─────────────────────────── calculo ───────────────────────────
def _ventas_tot(a, b, con_ajuste=False):
    r = db.query_one(f"""select coalesce(sum(total),0)::float v, coalesce(sum(utilidad_bruta),0)::float m,
                                count(distinct doc_sap) d
                         from v_ventas where fecha_conta between %s and %s {'' if con_ajuste else 'and ' + NA}""", (a, b))
    return {"venta": r["v"], "margen": _pct(r["m"], r["v"]), "utilidad": r["m"], "docs": r["d"]}


def _ventas_suc(a, b):
    filas = {r["s"]: r for r in db.query_all(f"""
        select {SUC} s, sum(total)::float v, sum(utilidad_bruta)::float m, count(distinct doc_sap) d
        from v_ventas where fecha_conta between %s and %s and {NA} group by 1""", (a, b))}
    orden = ORDEN_SUC + sorted(k for k in filas if k not in ORDEN_SUC)
    return [{"sucursal": s, "venta": filas[s]["v"], "margen": _pct(filas[s]["m"], filas[s]["v"]),
             "docs": filas[s]["d"]} for s in orden if s in filas]


def _procedencia(a, b):
    filas = db.query_all(f"""
        select coalesce(procedencia, 'Sin dato') p, sum(total)::float v, sum(utilidad_bruta)::float m
        from v_ventas where fecha_conta between %s and %s and {NA} group by 1""", (a, b))
    tot = sum(r["v"] for r in filas) or 0
    out = {}
    for r in filas:
        out[r["p"]] = {"venta": r["v"], "margen": _pct(r["m"], r["v"]),
                       "participacion": round(100 * r["v"] / tot, 1) if tot else None}
    return out


def _top_docs(a, b, n=6):
    return [{"doc": r["doc"], "fecha": r["f"], "cliente": r["c"], "sucursal": r["s"], "vendedor": r["ve"],
             "venta": r["v"], "margen": _pct(r["m"], r["v"])}
            for r in db.query_all(f"""
                select doc_sap doc, max(fecha_conta) f, max(nombre_cliente) c, max({SUC}) s, max(vendedor) ve,
                       sum(total)::float v, sum(utilidad_bruta)::float m
                from v_ventas where fecha_conta between %s and %s and {NA}
                group by doc_sap order by 6 desc limit %s""", (a, b, n))]


def _margen_bajo(a, b):
    return [{"doc": r["doc"], "fecha": r["f"], "cliente": r["c"], "sucursal": r["s"], "vendedor": r["ve"],
             "venta": r["v"], "margen": _pct(r["m"], r["v"]),
             "importado_pct": round(100 * r["imp"] / r["v"]) if r["v"] else 0}
            for r in db.query_all(f"""
                select doc_sap doc, max(fecha_conta) f, max(nombre_cliente) c, max({SUC}) s, max(vendedor) ve,
                       sum(total)::float v, sum(utilidad_bruta)::float m,
                       sum(case when procedencia = 'Importado' then total else 0 end)::float imp
                from v_ventas where fecha_conta between %s and %s and {NA}
                group by doc_sap
                having sum(total) >= %s and sum(utilidad_bruta) < %s * sum(total) / 100.0
                order by 6 desc limit 8""", (a, b, MONTO_FACTURA_GRANDE, MARGEN_BAJO_PCT))]


def _cotizaciones(a, b):
    r = db.query_one("""select count(distinct nro_cotizacion) n, coalesce(sum(total),0)::float t
                        from cotizacion_linea where fecha between %s and %s and nro_cotizacion::text <> %s""",
                     (a, b, COT_EXCLUIDA))
    top = db.query_all("""select nro_cotizacion n, max(fecha) f, max(nombre_cliente) c, max(vendedor) v,
                                 max(almacen) a, sum(total)::float t
                          from cotizacion_linea where fecha between %s and %s and nro_cotizacion::text <> %s
                          group by nro_cotizacion order by 6 desc limit 4""", (a, b, COT_EXCLUIDA))
    return {"cantidad": r["n"], "monto": r["t"],
            "top": [{"numero": x["n"], "fecha": x["f"], "cliente": x["c"], "vendedor": x["v"],
                     "sucursal": (x["a"] or "").replace("-STK", ""), "monto": x["t"]} for x in top]}


def _ocs(a, b):
    """OC por documento. Dos OC del mismo dia, proveedor y monto se cuentan
    una vez (se descarta la que no tiene nada pendiente) y quedan como alerta."""
    filas = db.query_all("""
        select n_orden_compra n, min(fecha_creacion) f, max(rut) rut, max(nombre_proveedor) p,
               max(tipo_compra) t, max(sucursal) s, sum(precio_total)::float v,
               coalesce(sum(cantidad_pendiente),0)::float pend, count(*) lineas
        from compras where fecha_creacion between %s and %s group by 1""", (a, b))
    grupos = defaultdict(list)
    for r in filas:
        grupos[(r["f"], r["rut"], round(r["v"]), r["lineas"])].append(r)
    repetidas, descartar = [], set()
    for k, g in grupos.items():
        if len(g) > 1 and k[2] > 0:
            g = sorted(g, key=lambda x: (-x["pend"], x["n"]))
            repetidas.append({"ocs": [int(x["n"]) for x in g], "proveedor": g[0]["p"], "monto": g[0]["v"],
                              "fecha": g[0]["f"], "sucursal": (g[0]["s"] or "").replace("-STK", ""),
                              "vigente": int(g[0]["n"])})
            descartar.update(int(x["n"]) for x in g[1:])
    vale = [r for r in filas if int(r["n"]) not in descartar]
    por_tipo = defaultdict(lambda: {"cantidad": 0, "monto": 0.0})
    for r in vale:
        t = (r["t"] or "OTRO").upper()
        por_tipo[t]["cantidad"] += 1
        por_tipo[t]["monto"] += r["v"]
    top = sorted(vale, key=lambda x: -x["v"])[:4]
    return {"cantidad": len(vale), "monto": sum(r["v"] for r in vale), "por_tipo": dict(por_tipo),
            "top": [{"oc": int(x["n"]), "proveedor": x["p"], "tipo": x["t"],
                     "sucursal": (x["s"] or "").replace("-STK", ""), "monto": x["v"]} for x in top],
            "repetidas": repetidas}


def _recepciones(a, b):
    filas = db.query_all("""
        select tipo_oc t, nombre_proveedor p, sucursal s, count(distinct n_recepcion) n, sum(total_clp)::float v
        from recepciones where fecha_recepcion between %s and %s
          and not (n_recepcion = 75056 and codigo = 111767)
        group by 1, 2, 3""", (a, b))
    por_tipo = defaultdict(float)
    prov = defaultdict(float)
    for r in filas:
        por_tipo[(r["t"] or "OTRO").upper()] += r["v"]
        prov[(r["p"], (r["s"] or "").replace("-STK", ""), r["t"])] += r["v"]
    top = sorted(prov.items(), key=lambda x: -x[1])[:4]
    return {"monto": sum(por_tipo.values()), "por_tipo": dict(por_tipo),
            "top": [{"proveedor": k[0], "sucursal": k[1], "tipo": k[2], "monto": v} for k, v in top]}


def _inventario(d, lunes):
    filas = db.query_all("""select fecha, valor::float v from inventario_valor_diario
                            where fecha <= %s and fecha >= %s order by fecha""",
                         (d + timedelta(days=1), lunes - timedelta(days=10)))
    if not filas:
        return None
    if not any(r["fecha"] <= lunes for r in filas):
        # Medida nueva (22-12-2026): sin dato del lunes no hay "inicio de semana" comparable.
        ult = filas[-1]
        ant = filas[-2] if len(filas) > 1 else None
        return {"fecha": ult["fecha"], "valor": ult["v"],
                "anterior": ant["v"] if ant else None, "fecha_anterior": ant["fecha"] if ant else None,
                "inicio_semana": None, "fecha_inicio_semana": None}
    ult = filas[-1]
    ant = next((r for r in reversed(filas) if r["fecha"] < ult["fecha"]), None)
    ini = next((r for r in reversed(filas) if r["fecha"] <= lunes), filas[0])
    return {"fecha": ult["fecha"], "valor": ult["v"],
            "anterior": ant["v"] if ant else None, "fecha_anterior": ant["fecha"] if ant else None,
            "inicio_semana": ini["v"], "fecha_inicio_semana": ini["fecha"]}


def _pedidos_sin_vender(d):
    """OC de PEDIDO de los ultimos 45 dias, recibidas hace 7 dias o mas, que
    aun no se venden en su sucursal (FIFO contra la venta desde 45 dias
    antes de la OC, topado por el stock de la bodega). Misma logica que
    el analisis diario."""
    desde = d - timedelta(days=PEDIDO_DIAS_OC)
    hasta_rec = d - timedelta(days=PEDIDO_DIAS_MIN_RECEP)
    oc = {}
    for r in db.query_all("""
            select n_orden_compra n, codigo c, sucursal s, min(fecha_creacion) f,
                   max(nombre_proveedor) prov, max(descripcion) d
            from compras where tipo_compra = 'PEDIDO' and fecha_creacion between %s and %s
            group by 1, 2, 3""", (desde, d)):
        oc[(int(r["n"]), int(r["c"]))] = r
    if not oc:
        return {"monto": 0, "lineas": 0, "top": []}
    rec = defaultdict(list)
    for r in db.query_all("""
            select n_oc, codigo, fecha_recepcion f, sum(cantidad)::float qty, sum(total_clp)::float t
            from recepciones
            where n_oc = any(%s) and fecha_recepcion <= %s and not (n_recepcion = 75056 and codigo = 111767)
            group by 1, 2, 3""", (list({k[0] for k in oc}), hasta_rec)):
        k = (int(r["n_oc"]), int(r["codigo"]))
        if k in oc and r["qty"]:
            rec[(oc[k]["s"], k[1])].append({"n": k[0], "f": r["f"], "qty": r["qty"], "t": r["t"],
                                             "foc": oc[k]["f"], "d": oc[k]["d"], "prov": oc[k]["prov"]})
    if not rec:
        return {"monto": 0, "lineas": 0, "top": []}
    cods = list({k[1] for k in rec})
    stock = defaultdict(float)
    for r in db.query_all("select bodega, codigo, greatest(stock,0)::float s from inventario_stock where codigo = any(%s)", (cods,)):
        stock[(r["bodega"], int(r["codigo"]))] += r["s"]
    ventas = defaultdict(list)
    for r in db.query_all("""select sucursal s, codigo_cm c, fecha_conta f, cantidad::float u from v_ventas
                             where fecha_conta between %s and %s and codigo_cm = any(%s)""",
                          (desde - timedelta(days=PEDIDO_DIAS_OC), d, [str(c) for c in cods])):
        try:
            ventas[(r["s"], int(r["c"]))].append((r["f"], r["u"]))
        except (TypeError, ValueError):
            pass
    out = []
    for (s, c), L in rec.items():
        L.sort(key=lambda x: (x["f"], x["n"]))
        f0 = min(x["foc"] for x in L) - timedelta(days=PEDIDO_DIAS_OC)
        vendido = max(0.0, sum(u for f, u in ventas[(s, c)] if f >= f0))
        resto = vendido
        for x in L:
            uso = min(resto, x["qty"])
            x["sold"], x["sin"] = uso, x["qty"] - uso
            resto -= uso
        exceso = max(0.0, sum(x["sin"] for x in L) - stock[(BODEGA.get(s, ""), c)])
        for x in L:      # lo que ya no esta en bodega se descuenta de lo mas antiguo
            cut = min(exceso, x["sin"])
            x["sin"] -= cut
            exceso -= cut
        for x in L:
            if x["sin"] > 0.0001:
                pu = x["t"] / x["qty"]
                out.append({"sucursal": (s or "").replace("-STK", ""), "codigo": c, "descripcion": x["d"],
                            "proveedor": x["prov"], "oc": x["n"], "recibido": x["f"], "cantidad": x["qty"],
                            "vendido": x["sold"], "sin_vender": x["sin"], "valor": x["sin"] * pu,
                            "dias": (d - x["f"]).days})
    out.sort(key=lambda x: -x["valor"])
    return {"monto": sum(x["valor"] for x in out), "lineas": len(out), "top": out[:6],
            "desde_oc": desde, "recibido_hasta": hasta_rec}


def _despachos(d, hoy):
    try:
        dia = db.query_all("select estado, count(*) n from despacho where fecha_entrega = %s group by 1", (d,))
        prox = db.query_one("""select count(*) n, count(*) filter (where urgente) u, count(*) filter (where chofer is null) sc
                               from despacho where fecha_entrega = %s and estado not in ('cancelado')
                                 and reintento_id is null""", (hoy,))
    except Exception:
        return None
    est = {r["estado"]: r["n"] for r in dia}
    return {"fecha": d, "realizados": est.get("realizado", 0), "no_realizados": est.get("no_realizado", 0),
            "total": sum(v for k, v in est.items() if k != "cancelado"),
            "siguiente": {"fecha": hoy, "total": prox["n"], "urgentes": prox["u"], "sin_chofer": prox["sc"]}}


def _mismo_dia_anteriores(d, n=4):
    out = []
    for k in range(1, n + 1):
        x = d - timedelta(days=7 * k)
        t = _ventas_tot(x, x)
        out.append({"fecha": x, "venta": t["venta"], "margen": t["margen"]})
    return out


def _siguiente_dia_habil(d):
    x = d + timedelta(days=1)
    return x + timedelta(days=1) if x.weekday() == 6 else x


def _dias_habiles(d, n=14):
    """Ultimos n dias habiles hasta d (inclusive), del mas reciente al mas
    antiguo. Habil = lunes a sabado con venta real (5+ documentos): asi
    quedan fuera domingos y feriados, que traen 0-1 documento suelto."""
    return [r["f"] for r in db.query_all(f"""
        select fecha_conta f from v_ventas
         where fecha_conta <= %s and fecha_conta > %s and {NA}
           and extract(isodow from fecha_conta) between 1 and 6
         group by 1 having count(distinct doc_sap) >= 5
         order by 1 desc limit %s""", (d, d - timedelta(days=n * 3), n))]


def calcular(d):
    # "Semana" = ventana movil de los ultimos 7 dias HABILES hasta ayer
    # (pedido del Gerente General, 27-12-2026): ya no se reinicia el lunes.
    # Se compara con los 7 dias habiles anteriores. La variable se sigue
    # llamando `lunes` (inicio de la ventana) para no tocar el resto.
    hab = _dias_habiles(d)
    lunes = hab[6] if len(hab) >= 7 else d - timedelta(days=d.weekday())
    if len(hab) >= 14:
        ant_ini, ant_fin = hab[13], hab[7]
    else:
        ant_ini, ant_fin = lunes - timedelta(days=7), d - timedelta(days=7)
    mes_ini = d.replace(day=1)
    try:
        d_ant = d.replace(year=d.year - 1)
    except ValueError:            # 29-02
        d_ant = d.replace(year=d.year - 1, day=28)

    ayer = _ventas_tot(d, d)
    semana = _ventas_tot(lunes, d)
    semana_ant = _ventas_tot(ant_ini, ant_fin)
    mes = _ventas_tot(mes_ini, d, con_ajuste=True)
    mes_sin_aj = _ventas_tot(mes_ini, d)
    mes_ant_ano = _ventas_tot(mes_ini.replace(year=mes_ini.year - 1), d_ant, con_ajuste=True)

    # Promedio diario del mes: dias del mismo tipo (habil lun-vie o sabado), antes de d.
    sabado = d.weekday() == 5
    prom = db.query_one(f"""
        select coalesce(sum(total),0)::float / nullif(count(distinct fecha_conta),0) p, count(distinct fecha_conta) n
        from v_ventas where fecha_conta >= %s and fecha_conta < %s and {NA}
          and extract(isodow from fecha_conta) {'= 6' if sabado else 'between 1 and 5'}""", (mes_ini, d))
    if not prom["n"]:         # primer dia del mes: se usa el mes anterior
        m0 = (mes_ini - timedelta(days=1)).replace(day=1)
        prom = db.query_one(f"""
            select coalesce(sum(total),0)::float / nullif(count(distinct fecha_conta),0) p, count(distinct fecha_conta) n
            from v_ventas where fecha_conta >= %s and fecha_conta < %s and {NA}
              and extract(isodow from fecha_conta) {'= 6' if sabado else 'between 1 and 5'}""", (m0, mes_ini))
    prom_dia = _f(prom["p"])

    proc = {"ayer": _procedencia(d, d), "semana": _procedencia(lunes, d), "mes": _procedencia(mes_ini, d)}
    margen_bajo = _margen_bajo(lunes, d)
    ocs = {"ayer": _ocs(d, d), "semana": _ocs(lunes, d)}
    pedidos = _pedidos_sin_vender(d)
    inv = _inventario(d, lunes)
    hoy = _siguiente_dia_habil(d)
    desp = _despachos(d, hoy)

    datos = {
        "fecha": d, "fecha_texto": _fecha_larga(d), "lunes": lunes, "mes_texto": MESES[d.month - 1],
        "ayer": {**ayer, "promedio_dia_mes": prom_dia, "var_promedio": _var(ayer["venta"], prom_dia),
                 "mismo_dia": _mismo_dia_anteriores(d), "sucursales": _ventas_suc(d, d),
                 "top_docs": _top_docs(d, d)},
        "semana": {**semana, "anterior": {**semana_ant, "desde": ant_ini, "hasta": ant_fin},
                   "dias_habiles": len(hab[:7]), "var_anterior": _var(semana["venta"], semana_ant["venta"]),
                   "sucursales": _ventas_suc(lunes, d),
                   "dias": [{"fecha": r["f"], "venta": r["v"], "margen": _pct(r["m"], r["v"])}
                            for r in db.query_all(f"""select fecha_conta f, sum(total)::float v, sum(utilidad_bruta)::float m
                                                     from v_ventas where fecha_conta between %s and %s and {NA}
                                                     group by 1 order by 1""", (lunes, d))]},
        "mes": {**mes, "sin_ajuste": mes_sin_aj, "ano_anterior": mes_ant_ano,
                "var_ano_anterior": _var(mes["venta"], mes_ant_ano["venta"]),
                "ajuste": mes["venta"] - mes_sin_aj["venta"]},
        "procedencia": proc,
        "cotizaciones": {"ayer": _cotizaciones(d, d), "semana": _cotizaciones(lunes, d)},
        "compras": ocs,
        "recepciones": {"ayer": _recepciones(d, d), "semana": _recepciones(lunes, d)},
        "inventario": inv,
        "pedidos_sin_vender": pedidos,
        "margen_bajo": margen_bajo,
        "despachos": desp,
    }
    datos["hallazgos"] = _hallazgos(datos)
    return datos


# ─────────────────────────── hallazgos (texto) ───────────────────────────
def _mm(v):
    return f"${v / 1e6:,.1f} MM".replace(",", "X").replace(".", ",").replace("X", ".")


def _p(v):
    return "—" if v is None else f"{v:,.1f} %".replace(".", ",")


def _hallazgos(x):
    out = []
    a, s, m = x["ayer"], x["semana"], x["mes"]
    dia = DIAS[x["fecha"].weekday()]
    if a["var_promedio"] is not None:
        sent = "sobre" if a["var_promedio"] >= 0 else "bajo"
        out.append({"tipo": "bien" if a["var_promedio"] >= 0 else "alerta",
                    "texto": f"El {dia} se vendieron {_mm(a['venta'])}: {abs(a['var_promedio']):.0f} % {sent} "
                             f"el promedio diario del mes ({_mm(a['promedio_dia_mes'])})."})
    # margen del dia vs mes
    mm_mes = m["sin_ajuste"]["margen"]
    if a["margen"] is not None and mm_mes is not None and a["margen"] < mm_mes - 4:
        imp_d = (x["procedencia"]["ayer"].get("Importado") or {}).get("participacion") or 0
        imp_m = (x["procedencia"]["mes"].get("Importado") or {}).get("participacion") or 0
        bajos = [b for b in x["margen_bajo"] if b["fecha"] == x["fecha"]]
        txt = f"Margen del día bajo: {_p(a['margen'])} contra {_p(mm_mes)} del mes."
        if imp_d < imp_m - 5:
            txt += f" El importado fue solo el {imp_d:.0f} % de la venta (mes: {imp_m:.0f} %)."
        if bajos:
            vb = sum(b["venta"] for b in bajos)
            txt += f" {len(bajos)} factura{'s' if len(bajos) > 1 else ''} grande{'s' if len(bajos) > 1 else ''} " \
                   f"con margen menor a {MARGEN_BAJO_PCT:.0f} % suman {_mm(vb)}."
        out.append({"tipo": "alerta", "texto": txt})
    if s["var_anterior"] is not None:
        out.append({"tipo": "bien" if s["var_anterior"] >= 0 else "alerta",
                    "texto": f"Últimos 7 días hábiles: {_mm(s['venta'])} con margen {_p(s['margen'])}, "
                             f"{'+' if s['var_anterior'] >= 0 else ''}{s['var_anterior']:.0f} % contra los 7 días "
                             f"hábiles anteriores ({_mm(s['anterior']['venta'])})."})
    if m["var_ano_anterior"] is not None:
        out.append({"tipo": "bien" if m["var_ano_anterior"] >= 0 else "alerta",
                    "texto": f"{x['mes_texto'].capitalize()} va en {_mm(m['venta'])}, "
                             f"{'+' if m['var_ano_anterior'] >= 0 else ''}{m['var_ano_anterior']:.0f} % contra el "
                             f"mismo período del año pasado ({_mm(m['ano_anterior']['venta'])})."})
    for r in x["compras"]["semana"]["repetidas"]:
        out.append({"tipo": "alerta",
                    "texto": f"OC repetidas: {', '.join(str(o) for o in r['ocs'])} de {r['proveedor'].title()} "
                             f"({r['sucursal']}, {_mm(r['monto'])} cada una). Se cuenta solo la {r['vigente']}; "
                             f"confirmar en Compras que la otra está anulada."})
    p = x["pedidos_sin_vender"]
    if p["lineas"]:
        t = p["top"][0]
        out.append({"tipo": "alerta" if t["valor"] >= 1_000_000 else "info",
                    "texto": f"Pedidos recibidos sin vender: {_mm(p['monto'])} en {p['lineas']} líneas. El mayor: "
                             f"{t['descripcion'].title()} ({t['codigo']}, {t['sucursal']}), {_mm(t['valor'])} "
                             f"con {t['vendido']:.0f} de {t['cantidad']:.0f} vendidos en {t['dias']} días."})
    inv = x["inventario"]
    if inv and inv.get("inicio_semana"):
        dv = inv["valor"] - inv["inicio_semana"]
        out.append({"tipo": "info", "texto": f"Inventario: {_mm(inv['valor'])}, {'+' if dv >= 0 else '−'}"
                                             f"{_mm(abs(dv))} en los últimos 7 días hábiles."})
    dp = x["despachos"]
    if dp and dp["no_realizados"]:
        out.append({"tipo": "alerta", "texto": f"Despachos: {dp['no_realizados']} no realizado(s) el {dia}; "
                                               f"pasan como urgentes al día siguiente."})
    return out
