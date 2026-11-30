"""
Compra de Prioritarios (Forecast > Plan de compra) -- reglas del usuario del
2026-11-30, las mismas del Excel "Sugerido compra del mes - prioritarios,
todo a San Isidro" que se armo a mano ese dia.

Que se compra
  - Solo PRIORITARIOS (productos_obligatorios), mirados junto a sus
    equivalentes: el par oficial de la lista, importado 3xxxxx <-> nacional
    1xxxxx (misma subfamilia, descripcion parecida) y Ascable <-> nacional
    en conductores (misma descripcion sin "ASCABLE").
  - Siempre se compra NACIONAL. Si el prioritario es importado y no tiene
    equivalente nacional, no se compra: se asume que no habra stock
    ("no lo compres. Asumiremos que esos prioritarios no tendremos stock").
  - TODA la compra entra a San Isidro y el CD reparte (incluido Manuel
    Rodriguez). San Isidro siempre queda con al menos 1 embalaje de cada
    prioritario ("en SI debe haber al menos un embalaje").

Cuanto
  - Cobertura: 1,5 meses de venta en cada sucursal donde el prioritario se
    vende (conductores y Chicureo: 1 mes). Venta = 12 meses cerrados sin
    facturas de proyecto (una factura que se lleva mas de 1 mes de venta de
    la empresa); si los ultimos 3 meses caen a menos de la mitad del
    promedio, se promedian (regla prudente, backtest 2026-10-20). En
    sucursales nuevas se promedia desde su primera venta.
  - Se descuenta stock, transito y OC de STOCK pendientes. Antes de comprar,
    San Isidro reparte lo que le sobra despues de guardar su propia
    cobertura (Manuel Rodriguez nunca es origen de traspasos).
  - Llegadas programadas (tabla plan_llegada, p. ej. Ascable): si llegan
    antes de que se acabe la cobertura, solo se compra el puente hasta esa
    fecha.
  - Huecos (prioritario sin stock en una sucursal): si el producto se vende
    en la empresa, el CD le manda 1,5 meses de su venta (minimo 1 unidad);
    si nadie lo vende, queda solo en San Isidro (1 embalaje).
  - Cintas y proyectores prioritarios: solo en San Isidro, salvo en las
    sucursales donde se venden (decision 2026-11-30). Lo mismo con un cable
    que la sucursal no vende: San Isidro lo corta a pedido.
  - El CD abre cajas: la compra suma lo de todas las sucursales y se
    redondea a embalaje UNA vez; el sobrante queda en San Isidro.

Fuera: codigos 4 y 6, "no comprar" (productos_no_comprar), especializados
(RJ45/Cat5/Cat6/Tech). Quilin no entra (compra de apertura aparte).
"""
import datetime as dt
import io
import math
import re
import time
from collections import defaultdict

import db
import data_loader_obligatorios_pg as dop

BODEGAS = {"San Isidro": "SI", "Las Condes": "LC", "Matta": "MT", "Manuel Rodríguez": "MR",
           "Chicureo": "CH", "Maipú": "MP"}
NOMBRE = {v: k for k, v in BODEGAS.items()}
ORDEN = ["SI", "LC", "MT", "MR", "CH", "MP"]
SUC_VENTA = {"SI-STK": "SI", "SE-STK": "SI", "OF-STK": "SI", "DM-STK": "SI", "LC-STK": "LC",
             "MT-STK": "MT", "MR-STK": "MR", "CH-STK": "CH", "MP-STK": "MP"}
MESES_COBERTURA = 1.5
MESES_CONDUCTORES = 1.0
MESES_CHICUREO = 1.0
# OC de stock emitidas a San Isidro para la apertura de Quilin (no son stock de SI)
OC_EXCLUIDAS = set(range(121010, 121017))
ESPECIAL = re.compile(r"RJ ?45|CAT ?6|CAT ?5|\bTECH\b", re.I)
SOLO_SI = re.compile(r"\bCINTA|PROYECTOR", re.I)
SIN_DEMANDA = 0.1          # unidades/mes en toda la empresa
# Sustitutos: productos distintos que el usuario da por intercambiables (se
# cubren juntos: la venta se suma y el stock de uno cubre al otro; San Isidro
# reparte primero el de codigo menor). 2026-11-30: "me sugieres el dual side de
# VKB cuando tenemos el dual side de Philips" (habia ~4.300 Philips en SI).
SUSTITUTOS = {
    111776: [111764],      # tubo LED T8 120 cm dual side: VKB 18W <-> Philips 16W
}


def _periodo():
    desde, hasta = dop._periodo_venta_plan()
    u3 = (hasta.replace(day=1) - dt.timedelta(days=62)).replace(day=1)
    return desde, hasta, u3


def _es_imp(c):
    return str(c)[0] in "37"


def _toks(s):
    s = re.sub(r"\b(ASCABLE|CROMPTON|CROM|TECH|NEGRO|NE)\b", " ", (s or "").upper())
    return set(re.findall(r"[A-Z0-9]+(?:[.,][0-9]+)?", s))


def _grupos(cur):
    """Productos, pares de prioritarios y grupos de equivalentes (union-find).
    Solo trae los productos que pueden quedar en un grupo de prioritarios:
    los de la lista, su par 1xxxxx/3xxxxx y todos los conductores (Ascable)."""
    cur.execute("SELECT codigo_obligatorio a, codigo_equivalente b FROM productos_obligatorios")
    ob = cur.fetchall()
    cand = set()
    for o in ob:
        for c in (o["a"], o["b"]):
            if c:
                cand.update((c, c + 200000, c - 200000))
    for a_, bs in SUSTITUTOS.items():
        cand.update([a_] + bs)
    cur.execute("""SELECT codigo, descripcion, marca, procedencia, coalesce(nullif(embalaje, 0), 1) AS embalaje,
                          coalesce(cup, 0) AS cup, familia, subfamilia FROM productos
                    WHERE codigo = ANY(%s) OR familia = 'CONDUCTORES'""", (sorted(cand),))
    prod = {r["codigo"]: r for r in cur.fetchall()}
    equiv = defaultdict(set)
    pares = set()
    for o in ob:
        if o["b"]:
            equiv[o["a"]].add(o["b"]); equiv[o["b"]].add(o["a"]); pares.add(frozenset((o["a"], o["b"])))
    for a_, bs in SUSTITUTOS.items():
        for b_ in bs:
            equiv[a_].add(b_); equiv[b_].add(a_)
    for c, p in prod.items():                       # importado 3xxxxx <-> nacional 1xxxxx
        if 100000 <= c <= 199999 and (c + 200000) in prod:
            q = prod[c + 200000]
            a, b = _toks(p["descripcion"]), _toks(q["descripcion"])
            if p["subfamilia"] == q["subfamilia"] and a and b and len(a & b) / len(a | b) >= 0.6:
                equiv[c].add(c + 200000); equiv[c + 200000].add(c)
    por_desc = defaultdict(list)                    # Ascable <-> nacional en conductores
    for c, p in prod.items():
        if p["familia"] == "CONDUCTORES":
            por_desc[" ".join(sorted(_toks(p["descripcion"])))].append(c)
    for cs in por_desc.values():
        if len(cs) > 1 and any(_es_asc(prod, c) for c in cs):
            for a in cs:
                for b in cs:
                    if a != b:
                        equiv[a].add(b)
    padre = {}

    def raiz(x):
        while padre.get(x, x) != x:
            x = padre[x]
        return x
    for a, es in equiv.items():
        for b in es:
            ra, rb = raiz(a), raiz(b)
            if ra != rb:
                padre[ra] = rb
    oblig = {o["a"] for o in ob}
    grupos = defaultdict(set)
    for c in set(equiv) | oblig:
        grupos[raiz(c)].add(c)
    gprio = {raiz(c) for c in oblig}
    return prod, pares, oblig, {g: sorted(grupos[g]) for g in gprio}


def _es_asc(prod, c):
    return "ASCABLE" in ((prod.get(c) or {}).get("descripcion") or "").upper()


# ---------------------------------------------------------------- venta
def _calcular_venta(cur, codigos, desde, hasta, u3):
    """{(codigo, suc): (promedio mensual 12m, promedio mensual ultimos 3m)}"""
    # Meses de venta de cada sucursal (una sucursal nueva se promedia desde su
    # primera venta de prioritarios en el periodo: Maipu abrio en marzo 2026)
    cur.execute("""WITH d AS (SELECT codigo_cm c, doc_sap, sucursal, fecha_conta >= %(u3)s AS u3, min(fecha_conta) f,
                                     sum(cantidad) q FROM ventas
                               WHERE fecha_conta BETWEEN %(d)s AND %(h)s AND codigo_cm = ANY(%(c)s) GROUP BY 1, 2, 3, 4),
                        t AS (SELECT c, greatest(sum(q), 0) / 12.0 prom FROM d GROUP BY c)
                   SELECT d.c, d.sucursal, d.u3, min(d.f) f, sum(d.q) FILTER (WHERE NOT (t.prom > 0 AND abs(d.q) > t.prom)) q
                     FROM d JOIN t USING (c) GROUP BY 1, 2, 3""",
                {"d": desde, "h": hasta, "u3": u3, "c": list(codigos)})
    filas = cur.fetchall()
    primera = {}
    for r in filas:
        b = SUC_VENTA.get(r["sucursal"])
        if b and r["f"] and (b not in primera or r["f"] < primera[b]):
            primera[b] = r["f"]
    meses = {b: min((hasta.year - f.year) * 12 + hasta.month - f.month + 1, 12) for b, f in primera.items()}
    v12 = defaultdict(float); v3 = defaultdict(float)
    for r in filas:
        b = SUC_VENTA.get(r["sucursal"])
        if not b or r["q"] is None:
            continue
        v12[(r["c"], b)] += float(r["q"])
        if r["u3"]:
            v3[(r["c"], b)] += float(r["q"])
    return {k: (max(v12[k], 0) / (meses.get(k[1]) or 12), max(v3[k], 0) / 3) for k in set(v12) | set(v3)}


def recalcular_venta_pg():
    """Precalcula venta_suc_sin_proyectos (lo llama el cron de cada noche)."""
    desde, hasta, u3 = _periodo()
    with db.conexion_pool() as conn:
        with conn.cursor() as cur:
            prod, _, _, grupos = _grupos(cur)
            codigos = sorted({c for m in grupos.values() for c in m})
            venta = _calcular_venta(cur, codigos, desde, hasta, u3)
            ks = list(venta)
            cur.execute("DELETE FROM venta_suc_sin_proyectos")
            cur.execute("""INSERT INTO venta_suc_sin_proyectos (codigo, suc, v12, v3, desde, hasta)
                           SELECT c, s, a, b, %(d)s, %(h)s
                             FROM unnest(%(c)s::bigint[], %(s)s::text[], %(a)s::numeric[], %(b)s::numeric[]) AS x(c, s, a, b)""",
                        {"c": [k[0] for k in ks], "s": [k[1] for k in ks], "a": [venta[k][0] for k in ks],
                         "b": [venta[k][1] for k in ks], "d": desde, "h": hasta})
        conn.commit()
    _CACHE.clear()
    return {"filas": len(ks), "desde": desde.isoformat(), "hasta": hasta.isoformat()}


def _leer_venta(cur, codigos):
    desde, hasta, u3 = _periodo()
    cur.execute("SELECT codigo, suc, v12, v3 FROM venta_suc_sin_proyectos WHERE desde = %s AND hasta = %s", (desde, hasta))
    filas = cur.fetchall()
    if not filas:
        return _calcular_venta(cur, codigos, desde, hasta, u3), (desde, hasta)
    return {(r["codigo"], r["suc"]): (float(r["v12"]), float(r["v3"])) for r in filas}, (desde, hasta)


# ---------------------------------------------------------------- calculo
_CACHE = {}
_TTL = 600


def get_compra_prioritarios_pg(hoy=None):
    hoy = hoy or dt.date.today()
    with db.conexion_pool() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT max(cargado_en) AS c FROM inventario_control")
            carga = cur.fetchone()["c"]
            cur.execute("SELECT max(cargado_en) AS c, count(*) AS n FROM plan_llegada")
            pl = cur.fetchone()
            clave = (carga, pl["c"], pl["n"], hoy)
            hit = _CACHE.get(clave)
            if hit and time.time() - hit[0] < _TTL:
                return hit[1]
            prod, pares, oblig, grupos = _grupos(cur)
            codigos = sorted({c for m in grupos.values() for c in m})
            venta_raw, periodo = _leer_venta(cur, codigos)
            cur.execute("SELECT codigo FROM productos_no_comprar")
            nocomp = {r["codigo"] for r in cur.fetchall()}
            cur.execute("""SELECT codigo, bodega, coalesce(stock, 0) + coalesce(transito, 0) AS s FROM inventario_stock
                            WHERE codigo = ANY(%s) AND bodega = ANY(%s)""", (codigos, list(BODEGAS)))
            stk = defaultdict(lambda: defaultdict(float))
            for r in cur.fetchall():
                stk[r["codigo"]][BODEGAS[r["bodega"]]] += float(r["s"])
            cur.execute("""SELECT codigo, sucursal, n_orden_compra oc, cantidad_pendiente q FROM compras
                            WHERE tipo_compra = 'STOCK' AND cantidad_pendiente > 0 AND codigo = ANY(%s)
                              AND fecha_creacion >= %s""", (codigos, hoy - dt.timedelta(days=90)))
            pend = defaultdict(lambda: defaultdict(float))
            for r in cur.fetchall():
                b = SUC_VENTA.get(r["sucursal"])
                if b and r["oc"] not in OC_EXCLUIDAS:
                    pend[r["codigo"]][b] += float(r["q"])
            cur.execute("""SELECT DISTINCT ON (codigo) codigo, nombre_proveedor FROM compras
                            WHERE codigo = ANY(%s) ORDER BY codigo, fecha_creacion DESC""", (codigos,))
            ultprov = {r["codigo"]: r["nombre_proveedor"] for r in cur.fetchall()}
            cur.execute("""SELECT codigo, proveedor, fecha, cantidad, nota FROM plan_llegada
                            WHERE fecha >= %s ORDER BY fecha""", (hoy,))
            llegadas = cur.fetchall()
    prox_llegada = {}
    for r in llegadas:
        prox_llegada.setdefault(r["codigo"], r)
    res = _calcular(hoy, prod, pares, oblig, grupos, venta_raw, nocomp, stk, pend, ultprov, prox_llegada)
    res["periodo_venta"] = {"desde": periodo[0].isoformat(), "hasta": periodo[1].isoformat()}
    res["llegadas"] = [{"codigo": r["codigo"], "descripcion": (prod.get(r["codigo"]) or {}).get("descripcion"),
                        "proveedor": r["proveedor"], "fecha": r["fecha"].isoformat(), "cantidad": float(r["cantidad"]),
                        "nota": r["nota"]} for r in llegadas]
    res["calculado"] = dt.datetime.now().isoformat(timespec="minutes")
    _CACHE.clear()
    _CACHE[clave] = (time.time(), res)
    return res


def _calcular(hoy, prod, pares, oblig, grupos, venta_raw, nocomp, stk, pend, ultprov, prox_llegada):
    def venta(c, b):
        a, t = venta_raw.get((c, b), (0.0, 0.0))
        return (a + t) / 2 if t < a / 2 else a

    def vgrupo(m, b):
        if len(m) == 2 and frozenset(m) in pares:      # par de prioritarios: venta promediada (regla Musa360)
            return sum(venta(x, b) for x in m) / 2
        return sum(venta(x, b) for x in m)

    def emb(c):
        return max(int(prod[c]["embalaje"] or 1), 1)

    def cup(c):
        return float(prod[c]["cup"] or 0)

    def nacionales(m):
        return [x for x in m if x in prod and not (_es_imp(x) or _es_asc(prod, x)) and str(x)[0] not in "46"
                and x not in nocomp and not ESPECIAL.search(prod[x]["descripcion"] or "") and cup(x) > 0]

    def mb(M, b):
        return min(M, MESES_CHICUREO) if b == "CH" else M

    def suelto(v, M, b):
        return max(math.ceil(v * mb(M, b) - 1e-9), 1)

    compras, tras, sin_stock = [], [], []
    puentes = {}
    entra = defaultdict(float); sale_si = defaultdict(float)
    info_g = {}

    # ---------- 1) cobertura en cada sucursal donde se vende
    for g, m in grupos.items():
        m = [x for x in m if x in prod]
        if not m:
            continue
        vb = {b: vgrupo(m, b) for b in ORDEN}
        nac = nacionales(m)
        imps = [x for x in m if _es_imp(x) or _es_asc(prod, x)]
        principal = max(m, key=lambda x: (sum(venta(x, b) for b in ORDEN), x))
        M = MESES_CONDUCTORES if prod[principal]["familia"] == "CONDUCTORES" else MESES_COBERTURA
        lleg = min((prox_llegada[x] for x in m if x in prox_llegada), key=lambda r: r["fecha"], default=None)
        if lleg:
            dias = (lleg["fecha"] - hoy).days
            if dias / 30 < M:
                M = max(dias / 30, 0.0)
                puentes[g] = lleg
        n = max(nac, key=lambda x: (sum(venta(x, b) for b in ORDEN), x)) if nac else None
        info_g[g] = dict(m=m, vb=vb, nac=nac, imps=imps, M=M, n=n, principal=principal)
        alta = {b for b in ORDEN if vb[b] > 0}
        if not alta or (not nac and not imps):
            continue
        have = {b: sum(stk[x].get(b, 0) + pend[x][b] for x in m) for b in ORDEN}
        nec = {b: vb[b] * mb(M, b) - have[b] for b in alta if b != "SI" and vb[b] * mb(M, b) - have[b] > 0}
        sobra = sum(stk[x].get("SI", 0) + pend[x]["SI"] for x in m) - vb["SI"] * M
        disp = {x: stk[x].get("SI", 0) for x in imps + [x for x in m if x not in imps]}
        for b in sorted(nec, key=lambda b: -nec[b]):
            for x in disp:
                if sobra <= 0 or nec[b] <= 0:
                    break
                q = int(min(math.ceil(nec[b]), disp[x], sobra))
                if q <= 0:
                    continue
                tras.append(dict(g=g, motivo="Cobertura", c=x, b=b, q=q, venta=vb[b], tiene=have[b]))
                nec[b] -= q; disp[x] -= q; sobra -= q
                entra[(g, b)] += q; sale_si[g] += q
        if "SI" in alta and have["SI"] < vb["SI"] * M:
            nec["SI"] = vb["SI"] * M - have["SI"]
        for b, falta in nec.items():
            if falta <= 0:
                continue
            if n is None:
                sin_stock.append(dict(g=g, c=principal, b=b, falta=falta, venta=vb[b],
                                      motivo="Importado sin equivalente nacional: no se compra"))
                continue
            compras.append(dict(g=g, motivo="Cobertura", c=n, b=b, nec=falta, venta=vb[b], tiene=have[b]))
            entra[(g, b)] += falta

    # ---------- 2) huecos: prioritario sin stock en una sucursal
    huecos_ini = defaultdict(int); huecos_fin = defaultdict(int); solo_si = []
    for g, m0 in grupos.items():
        if g not in info_g:
            continue
        I = info_g[g]; m, vb, imps, M, n = I["m"], I["vb"], I["imps"], I["M"], I["n"]
        obl_m = [x for x in m if x in oblig]
        principal = obl_m[0] if obl_m else m[0]
        # Un prioritario Ascable/importado marcado "no comprar" igual se cubre con su nacional
        if str(principal)[0] in "46" or (principal in nocomp and n is None):
            continue
        emp = sum(vb.values())
        es_solo_si = any(SOLO_SI.search(prod[x]["descripcion"] or "") for x in m)
        have = {b: sum(stk[x].get(b, 0) + pend[x][b] for x in m) + entra[(g, b)] for b in ORDEN}
        have["SI"] -= sale_si[g]
        for b in ORDEN:
            if have[b] <= 0:
                huecos_ini[b] += 1
        e_n = emb(n) if n else 1
        for b in ORDEN:
            if have[b] > 0:
                continue
            if b == "SI":
                if n is None:
                    sin_stock.append(dict(g=g, c=principal, b=b, falta=1, venta=vb[b],
                                          motivo="Importado sin equivalente nacional: no se compra"))
                else:
                    q = (2 if vb["SI"] > e_n else 1) * e_n
                    compras.append(dict(g=g, motivo="Hueco", c=n, b="SI", nec=q, venta=vb["SI"], tiene=have["SI"]))
                    have["SI"] += q
                continue
            if emp < SIN_DEMANDA:
                solo_si.append(dict(g=g, c=principal, b=b)); continue
            if es_solo_si and vb[b] <= 0:
                solo_si.append(dict(g=g, c=principal, b=b)); continue
            # Cable que la sucursal no vende: queda en San Isidro (se corta a pedido; mandar 1 m no sirve)
            if prod[principal]["familia"] == "CONDUCTORES" and vb[b] <= 0:
                solo_si.append(dict(g=g, c=principal, b=b)); continue
            q_need = suelto(vb[b], M, b)
            libre = have["SI"] - max(vb["SI"] * M, e_n)
            fuentes = [x for x in imps + [y for y in m if y not in imps] if stk[x].get("SI", 0) > 0]
            if libre >= 1 and fuentes:
                q = int(min(libre, q_need, stk[fuentes[0]].get("SI", 0)))
                if q > 0:
                    tras.append(dict(g=g, motivo="Hueco", c=fuentes[0], b=b, q=q, venta=vb[b], tiene=have[b]))
                    have[b] += q; have["SI"] -= q; sale_si[g] += q
                    continue
            if n is None:
                sin_stock.append(dict(g=g, c=principal, b=b, falta=q_need, venta=vb[b],
                                      motivo="Importado sin equivalente nacional: no se compra"))
                continue
            compras.append(dict(g=g, motivo="Hueco", c=n, b=b, nec=q_need, venta=vb[b], tiene=have[b]))
            have[b] += q_need
        for b in ORDEN:
            cable_sin_venta = prod[principal]["familia"] == "CONDUCTORES" and vb[b] <= 0
            if have[b] <= 0 and not (b != "SI" and (emp < SIN_DEMANDA or (es_solo_si and vb[b] <= 0) or cable_sin_venta)):
                huecos_fin[b] += 1

    # ---------- 3) una compra por codigo (redondeo a embalaje una sola vez)
    oc = {}
    for f in compras:
        x = oc.setdefault(f["c"], dict(c=f["c"], g=f["g"], nec=0.0, rep=defaultdict(float), motivos=set()))
        x["nec"] += f["nec"]; x["rep"][f["b"]] += f["nec"]; x["motivos"].add(f["motivo"])

    def armar(x):
        e = emb(x["c"])
        q = math.ceil(x["nec"] / e - 1e-9) * e
        asign = {b: math.ceil(v - 1e-9) for b, v in x["rep"].items() if v > 0 and b != "SI"}
        asign["SI"] = max(q - sum(asign.values()), 0)
        x.update(q=q, asign=asign)
    for x in oc.values():
        armar(x)
    # San Isidro: al menos 1 embalaje de cada prioritario comprable
    t_out = defaultdict(float)
    for t in tras:
        t_out[t["g"]] += t["q"]
    por_g = defaultdict(list)
    for x in oc.values():
        por_g[x["g"]].append(x)
    n_reserva = 0
    for g, I in info_g.items():
        n = I["n"]
        if n is None:
            continue
        obl_m = [x for x in I["m"] if x in oblig]
        principal = obl_m[0] if obl_m else I["m"][0]
        if str(principal)[0] in "46":
            continue
        si_final = (sum(stk[x].get("SI", 0) + pend[x]["SI"] for x in I["m"]) - t_out[g]
                    + sum(y["asign"].get("SI", 0) for y in por_g.get(g, [])))
        e = emb(n)
        if si_final < e:
            x = oc.get(n) or oc.setdefault(n, dict(c=n, g=g, nec=0.0, rep=defaultdict(float), motivos=set()))
            x["nec"] += e - si_final; x["rep"]["SI"] += e - si_final; x["motivos"].add("1 embalaje en San Isidro")
            armar(x); n_reserva += 1
            if x not in por_g[g]:
                por_g[g].append(x)

    # ---------- salida
    lineas, reparto = [], []
    for c, x in oc.items():
        if x["q"] <= 0:
            continue
        p = prod[c]; g = x["g"]
        nota = ""
        if g in puentes:
            ll = puentes[g]
            nota = f"Puente: llegan {int(ll['cantidad']):,} de {ll['proveedor'] or 'proveedor'} el {ll['fecha']:%d-%m}".replace(",", ".")
        lineas.append(dict(codigo=c, descripcion=p["descripcion"], marca=p["marca"], familia=p["familia"],
                           subfamilia=p["subfamilia"], proveedor=ultprov.get(c) or "(sin compra previa)",
                           embalaje=emb(c), cajas=x["q"] // emb(c), unidades=x["q"], cup=cup(c), monto=round(x["q"] * cup(c)),
                           destinos={b: x["asign"].get(b, 0) for b in ORDEN}, motivo=" / ".join(sorted(x["motivos"])), nota=nota))
        for b, u in x["asign"].items():
            if u > 0 and b != "SI":
                reparto.append(dict(sucursal=b, codigo=c, descripcion=p["descripcion"], familia=p["familia"], embalaje=emb(c),
                                    unidades=u, cajas=u // emb(c), sueltas=u % emb(c), valor=round(u * cup(c)),
                                    motivo=" / ".join(sorted(x["motivos"] - {"1 embalaje en San Isidro"}))))
    traspasos = [dict(sucursal=t["b"], codigo=t["c"], descripcion=prod[t["c"]]["descripcion"], motivo=t["motivo"],
                      tipo="importado/Ascable" if (_es_imp(t["c"]) or _es_asc(prod, t["c"])) else "nacional",
                      unidades=t["q"], valor=round(t["q"] * cup(t["c"])), venta_mes=round(t["venta"], 1)) for t in tras]
    sin = {}
    for s in sin_stock:
        k = s["c"]
        d = sin.setdefault(k, dict(codigo=k, descripcion=prod[k]["descripcion"], marca=prod[k]["marca"],
                                   sucursales=[], venta_mes=0.0, motivo=s["motivo"]))
        if s["b"] not in d["sucursales"]:
            d["sucursales"].append(s["b"])
        d["venta_mes"] += s["venta"]
    lineas.sort(key=lambda l: (l["proveedor"], l["descripcion"]))
    reparto.sort(key=lambda r: (ORDEN.index(r["sucursal"]), r["familia"] or "", r["descripcion"]))
    traspasos.sort(key=lambda t: (ORDEN.index(t["sucursal"]), t["descripcion"]))
    total = sum(l["monto"] for l in lineas)
    por_prov = defaultdict(lambda: [0.0, 0])
    for l in lineas:
        por_prov[l["proveedor"]][0] += l["monto"]; por_prov[l["proveedor"]][1] += 1
    destino_valor = {b: 0.0 for b in ORDEN}
    for l in lineas:
        for b, u in l["destinos"].items():
            destino_valor[b] += u * l["cup"]
    return {
        "total": round(total), "n_codigos": len(lineas), "n_envios": len(reparto),
        "n_sueltas": sum(1 for r in reparto if r["sueltas"]),
        "traspasos_valor": round(sum(t["valor"] for t in traspasos)), "n_traspasos": len(traspasos),
        "destino_valor": {b: round(v) for b, v in destino_valor.items()},
        "por_proveedor": [{"proveedor": k, "monto": round(v[0]), "codigos": v[1]}
                          for k, v in sorted(por_prov.items(), key=lambda t: -t[1][0])],
        "huecos_inicio": {b: huecos_ini.get(b, 0) for b in ORDEN},
        "huecos_final": {b: huecos_fin.get(b, 0) for b in ORDEN},
        "solo_san_isidro": len(solo_si), "reserva_san_isidro": n_reserva,
        "lineas": lineas, "reparto": reparto, "traspasos": traspasos,
        "sin_stock_posible": sorted(sin.values(), key=lambda d: -d["venta_mes"]),
        "sucursales": [{"codigo": b, "nombre": NOMBRE[b]} for b in ORDEN],
    }


# ---------------------------------------------------------------- llegadas
def guardar_llegadas_excel(archivo, proveedor, usuario):
    """Reemplaza las llegadas futuras de un proveedor con un Excel que trae
    columnas Codigo, Fecha y Cantidad (encabezados en la primera fila)."""
    import openpyxl
    wb = openpyxl.load_workbook(archivo, read_only=True, data_only=True)
    filas = list(wb.active.iter_rows(values_only=True))
    if not filas:
        raise ValueError("El archivo está vacío.")
    cab = [str(x or "").strip().lower() for x in filas[0]]

    def col(*nombres):
        for i, h in enumerate(cab):
            if any(n in h for n in nombres):
                return i
        raise ValueError("Falta la columna " + nombres[0].capitalize() + " en la primera fila.")
    ic, ifch, iq = col("cód", "cod"), col("fecha", "llegada"), col("cantidad", "metros", "unidades")
    datos = []
    for r in filas[1:]:
        if not r or r[ic] in (None, ""):
            continue
        try:
            cod = int(r[ic])
        except (TypeError, ValueError):
            continue
        f = r[ifch]
        if isinstance(f, dt.datetime):
            f = f.date()
        elif not isinstance(f, dt.date):
            f = dt.datetime.strptime(str(f).strip()[:10], "%d-%m-%Y" if "-" in str(f)[:3] else "%Y-%m-%d").date()
        datos.append((cod, proveedor, f, float(r[iq] or 0)))
    if not datos:
        raise ValueError("No encontré filas con código, fecha y cantidad.")
    with db.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM plan_llegada WHERE proveedor = %s AND fecha >= current_date", (proveedor,))
            cur.executemany("""INSERT INTO plan_llegada (codigo, proveedor, fecha, cantidad, cargado_por)
                               VALUES (%s, %s, %s, %s, %s)""", [d + (usuario,) for d in datos])
        conn.commit()
    _CACHE.clear()
    return {"filas": len(datos), "proveedor": proveedor}


# ---------------------------------------------------------------- Excel
def exportar_excel_pg():
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    d = get_compra_prioritarios_pg()
    AZ = PatternFill("solid", fgColor="1F4E78"); BL = Font(bold=True, color="FFFFFF")

    def hoja(ws, cab, filas, anchos, money=(), dec=()):
        ws.append(cab)
        for c in ws[ws.max_row]:
            c.font = BL; c.fill = AZ; c.alignment = Alignment(wrap_text=True, vertical="center")
        r0 = ws.max_row
        for f in filas:
            ws.append(f)
        for i, w in enumerate(anchos, 1):
            ws.column_dimensions[get_column_letter(i)].width = w
        for row in ws.iter_rows(min_row=r0 + 1):
            for j in money:
                row[j - 1].number_format = "#,##0"
            for j in dec:
                row[j - 1].number_format = "0.0"
        ws.freeze_panes = ws.cell(r0 + 1, 1)
        if filas:
            ws.auto_filter.ref = f"A{r0}:{get_column_letter(len(cab))}{r0 + len(filas)}"

    wb = openpyxl.Workbook(); ws = wb.active; ws.title = "Resumen"
    ws.append([f"Compra de prioritarios: todo a San Isidro y el CD reparte ({dt.date.today():%d-%m-%Y})"])
    ws["A1"].font = Font(bold=True, size=13)
    ws.append([])
    for k, v in (("Compra total a San Isidro", d["total"]), ("Códigos a comprar", d["n_codigos"]),
                 ("Envíos que arma el CD", d["n_envios"]), ("Traspasos desde el stock de San Isidro", d["traspasos_valor"]),
                 ("Prioritarios sin stock posible (importados sin nacional)", len(d["sin_stock_posible"]))):
        ws.append([k, v]); ws.cell(ws.max_row, 2).number_format = "#,##0"
    ws.append([])
    hoja_r = [[NOMBRE[b], d["destino_valor"][b], d["huecos_inicio"][b], d["huecos_final"][b]] for b in ORDEN]
    ws.append(["Destino final", "Valor que recibe de la compra", "Huecos de prioritarios hoy", "Huecos que quedan"])
    for c in ws[ws.max_row]:
        c.font = BL; c.fill = AZ
    for f in hoja_r:
        ws.append(f); ws.cell(ws.max_row, 2).number_format = "#,##0"
    ws.append([])
    for t in (__doc__ or "").split("\n\n")[1:4]:
        ws.append([" ".join(t.split())])
    ws.column_dimensions["A"].width = 52; ws.column_dimensions["B"].width = 22
    ws.column_dimensions["C"].width = 18; ws.column_dimensions["D"].width = 18

    w = wb.create_sheet("OC San Isidro")
    hoja(w, ["Proveedor", "Código", "Descripción", "Marca", "Familia", "Embalaje", "Cajas", "Unidades", "Costo unit.", "Monto"]
         + [NOMBRE[b] for b in ORDEN] + ["Motivo", "Nota"],
         [[l["proveedor"], l["codigo"], l["descripcion"], l["marca"], l["familia"], l["embalaje"], l["cajas"], l["unidades"],
           l["cup"], l["monto"]] + [l["destinos"][b] or None for b in ORDEN] + [l["motivo"], l["nota"]] for l in d["lineas"]],
         [32, 9, 44, 8, 18, 9, 7, 9, 11, 12] + [10] * 6 + [24, 50], money=(9, 10))
    w = wb.create_sheet("Por proveedor")
    hoja(w, ["Proveedor", "Monto", "Códigos"], [[p["proveedor"], p["monto"], p["codigos"]] for p in d["por_proveedor"]],
         [44, 14, 10], money=(2,))
    w = wb.create_sheet("Reparto CD")
    hoja(w, ["Destino", "Código", "Descripción", "Familia", "Embalaje", "Unidades", "Cajas completas", "Sueltas", "Valor", "Motivo"],
         [[NOMBRE[r["sucursal"]], r["codigo"], r["descripcion"], r["familia"], r["embalaje"], r["unidades"], r["cajas"],
           r["sueltas"], r["valor"], r["motivo"]] for r in d["reparto"]], [16, 9, 44, 18, 9, 9, 10, 9, 12, 22], money=(9,))
    w = wb.create_sheet("Traspasos stock SI")
    hoja(w, ["Destino", "Motivo", "Código", "Descripción", "Tipo", "Unidades", "Valor", "Venta mes destino"],
         [[NOMBRE[t["sucursal"]], t["motivo"], t["codigo"], t["descripcion"], t["tipo"], t["unidades"], t["valor"], t["venta_mes"]]
          for t in d["traspasos"]], [16, 12, 9, 46, 16, 9, 12, 10], money=(7,), dec=(8,))
    w = wb.create_sheet("Sin stock posible")
    hoja(w, ["Código", "Descripción", "Marca", "Sucursales sin stock", "Venta mes (suma)", "Motivo"],
         [[s["codigo"], s["descripcion"], s["marca"], ", ".join(NOMBRE[b] for b in s["sucursales"]), s["venta_mes"], s["motivo"]]
          for s in d["sin_stock_posible"]], [9, 46, 8, 40, 10, 46], dec=(5,))
    w = wb.create_sheet("Llegadas programadas")
    hoja(w, ["Fecha", "Proveedor", "Código", "Descripción", "Cantidad", "Nota"],
         [[l["fecha"], l["proveedor"], l["codigo"], l["descripcion"], l["cantidad"], l["nota"]] for l in d["llegadas"]],
         [12, 14, 9, 46, 10, 20], money=(5,))
    buf = io.BytesIO(); wb.save(buf); buf.seek(0)
    return buf
