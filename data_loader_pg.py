"""
Versiones de get_resumen()/get_ventas_por_campo()/get_ventas_por_mes()
de data_loader.py respaldadas por Postgres en vez de los Excel locales.

Mismas firmas y misma forma de retorno que las originales -- el
objetivo es poder llamarlas con los mismos parametros y diffear
resultado contra resultado (ver scripts/validar_fase1_comercial.py)
antes de cortar cualquier ruta de app.py a esta version. No se borra
ni reemplaza nada de data_loader.py todavia.

Cada funcion abre UNA conexion (del pool, ver db.conexion_pool) y hace
como maximo 2 consultas -- los agregados por ventana de fecha se
calculan todos juntos con FILTER (WHERE ...) en un solo GROUP BY/scan,
en vez de una consulta separada por ventana. La primera version hacia
5-6 conexiones nuevas por pantalla (una por consulta) y tardaba
20-30s por el handshake TCP+TLS contra la region de Supabase (Oregon,
con latencia real desde Chile); esta version reduce eso a 1 conexion
y 1-2 round trips.
"""
import calendar
import math
import os
from datetime import date, datetime, timedelta

import pandas as pd

import db
from data_loader import (
    MESES, ORDEN_SUCURSALES, MG_NE_PCT, var_pct,
    _dias_habiles_mes, _dias_habiles_hasta, CATEGORIAS_VTA,
)

# Mapeo columna Excel (segundo elemento de CATEGORIAS_VTA) -> columna
# Postgres, para poder reusar las mismas claves/labels de CATEGORIAS_VTA
# sin duplicarlas.
_COL_EXCEL_A_PG = {
    "MARCA": "marca", "FAMILIA": "familia", "SUBFAMILIA": "subfamilia",
    "GRUPO": "grupo", "DESCRIPCION": "descripcion", "NOMBRE_CLIENTE": "nombre_cliente",
    "VENDEDOR": "vendedor", "SUCURSAL_LOGICA": "sucursal_logica",
    "TIPO_VENTA": "tipo_venta", "PROCEDENCIA": "procedencia",
    "COND_PAGO": "cond_pago", "PROVEEDOR_POR_DEFECTO": "proveedor_por_defecto",
}

# Columnas de filtro lateral de Vta Acumulada -- mismas claves que
# FILTROS_VTA en data_loader.py.
FILTROS_VTA_COL = {
    "sucursal":    "sucursal_logica",
    "vendedor":    "vendedor",
    "familia":     "familia",
    "marca":       "marca",
    "subfamilia":  "subfamilia",
    "cliente":     "nombre_cliente",
    "descripcion_producto": "descripcion",
    "tipo_venta":  "tipo_venta",
    "procedencia": "procedencia",
    "cond_pago":   "cond_pago",
    "distribuidor": "proveedor_por_defecto",
}


# "SI" (San Isidro) es una sucursal pseudo -- SE y CMD son dos
# sucursales logicas que en realidad son el mismo local fisico
# (San Isidro). No existe como sucursal_logica real en v_ventas; al
# elegirla en un filtro se expande a ambas (ver _expandir_pseudo_sucursal).
PSEUDOS_SUCURSAL = {"SI": ["SE", "CMD"]}


def _expandir_pseudo_sucursal(valores):
    expandido = []
    for v in valores:
        expandido.extend(PSEUDOS_SUCURSAL.get(v, [v]))
    return expandido


def _filtro_distribucion_sql(valor):
    """Filtro de clientes de Distribucion, con tres estados: 'solo' deja
    unicamente esos clientes, 'excluir' deja todo el resto, y cualquier
    otra cosa (vacio/'todas') no filtra. Se apoya en la columna
    es_distribucion de v_ventas (ver migrations/012), asi que no lleva
    parametros ni subconsulta."""
    if valor == "solo":
        return " AND es_distribucion"
    if valor == "excluir":
        return " AND NOT es_distribucion"
    return ""


def _filtros_vta_sql(filtros):
    f = filtros or {}
    frag = ""
    params = {}
    for clave, columna in FILTROS_VTA_COL.items():
        valor = f.get(clave)
        if valor and valor not in ("todas", "todos", ""):
            valores = [str(v) for v in valor] if isinstance(valor, (list, tuple, set)) else [str(valor)]
            if clave == "sucursal":
                valores = _expandir_pseudo_sucursal(valores)
            frag += f" AND {columna} = ANY(%(vta_{clave})s)"
            params[f"vta_{clave}"] = valores
    frag += _filtro_distribucion_sql(f.get("distribucion"))
    return frag, params


def _col_grupo_pg(categoria):
    _, col_excel = CATEGORIAS_VTA.get(categoria, ("Marca", "MARCA"))
    return _COL_EXCEL_A_PG.get(col_excel, "marca")

# Columnas tabla ventas (Postgres) y su mapeo al DataFrame de
# data_loader (mismo orden) -- usadas tanto por el backfill inicial
# (scripts/backfill_fase1_comercial.py) como por la sincronizacion
# diaria (sincronizar_ventas_pg), para no mantener dos copias.
VENTAS_COLUMNAS = [
    "doc_sap", "folio", "tipo_doc", "fecha_conta", "fecha_doc",
    "codigo_cliente", "nombre_cliente", "procedencia", "sucursal",
    "sucursal_logica", "codigo_cm", "id_procedencia", "codigo_proveedor",
    "descripcion", "marca", "unidad_medida", "familia", "subfamilia",
    "grupo", "cantidad", "costo_cup", "costo_total", "precio_unitario",
    "total", "utilidad_bruta", "mg_bruto", "vendedor", "vendedor_rpt",
    "cond_pago", "empresa", "proveedor_por_defecto", "liquidar",
    "tipo_venta", "estatus_sku", "ano", "mes", "dia", "producto_key",
]

VENTAS_DF_COLS = [
    "DOC_SAP", "FOLIO", "TIPO_DOC", "FECHA_CONTA", "FECHA_DOC",
    "CODIGO_CLIENTE", "NOMBRE_CLIENTE", "PROCEDENCIA", "SUCURSAL",
    "SUCURSAL_LOGICA", "CODIGO_CM", "ID_PROCEDENCIA", "CODIGO_PROVEEDOR",
    "DESCRIPCION", "MARCA", "UNIDAD_MEDIDA", "FAMILIA", "SUBFAMILIA",
    "GRUPO", "CANTIDAD", "COSTO_CUP", "COSTO_TOTAL", "PRECIO_UNITARIO",
    "TOTAL", "UTILIDAD_BRUTA", "MG_BRUTO", "VENDEDOR", "VENDEDOR_RPT",
    "COND_PAGO", "EMPRESA", "PROVEEDOR_POR_DEFECTO", "LIQUIDAR",
    "TIPO_VENTA", "ESTATUS_SKU", "ANO", "MES", "DIA", "PRODUCTO_KEY",
]


def valor_sql(v):
    """None para NaN/NaT de pandas; tipos nativos de Python para todo
    lo demas -- necesario porque psycopg no sabe serializar tipos
    numpy/pandas directamente."""
    if v is None:
        return None
    if isinstance(v, float) and math.isnan(v):
        return None
    if pd.isna(v):
        return None
    if isinstance(v, pd.Timestamp):
        return v.date()
    if hasattr(v, "item"):
        return v.item()
    return v

# Whitelist de columnas agrupables -- evita interpolar un nombre de
# columna arbitrario en SQL y documenta que "campo" (nombre de columna
# del DataFrame, mayusculas) mapea a la columna real en Postgres.
COLUMNAS_AGRUPABLES = {
    "SUCURSAL_LOGICA": "sucursal_logica",
    "VENDEDOR_RPT":    "vendedor_rpt",
    "VENDEDOR":        "vendedor",
    "TIPO_VENTA":      "tipo_venta",
    "PROCEDENCIA":     "procedencia",
    "FAMILIA":         "familia",
    "MARCA":           "marca",
    "NOMBRE_CLIENTE":  "nombre_cliente",
    "PRODUCTO_KEY":    "producto_key",
}

# Mapeo filtros de Proyeccion/Metas -> columna Postgres. Mismas claves
# que _aplicar_filtros_comunes() en data_loader.py.
COLUMNAS_FILTRO = {
    "sucursal":    "sucursal_logica",
    "vendedor":    "vendedor_rpt",
    "tipo_venta":  "tipo_venta",
    "familia":     "familia",
    "marca":       "marca",
    "subfamilia":  "subfamilia",
    "procedencia": "procedencia",
}


def _filtros_comunes_sql(filtros):
    """Equivalente SQL de _aplicar_filtros_comunes(): un fragmento
    'AND col = ANY(%(clave)s)' por cada filtro presente y != 'todas',
    mas el dict de params correspondiente. Acepta valor string (una
    sucursal) o lista (perfil combinado, ej. Express=[CH,MP]) -- igual
    que _col_coincide, se envuelve el escalar en una lista de 1 para
    poder usar siempre ANY()."""
    f = filtros or {}
    frag = ""
    params = {}
    for clave, columna in COLUMNAS_FILTRO.items():
        valor = f.get(clave, "todas")
        if valor and valor != "todas":
            valores = list(valor) if isinstance(valor, (list, tuple, set)) else [valor]
            if clave == "sucursal":
                valores = _expandir_pseudo_sucursal(valores)
            frag += f" AND {columna} = ANY(%({clave})s)"
            params[clave] = valores
    frag += _filtro_distribucion_sql(f.get("distribucion"))
    return frag, params


def _hoy():
    return datetime.now().date()


def _hoy_chile():
    """Fecha de HOY en Chile. En Vercel datetime.now() es UTC, que de
    madrugada cae en el dia siguiente y desplazaria el calculo de
    atraso un dia entero."""
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("America/Santiago")).date()


def dia_corte_mes_anterior(fecha_datos):
    """Hasta que dia se suma el MES ANTERIOR al compararlo con el actual.

    Mientras el mes actual esta en curso, se compara el mismo tramo: al
    15 de septiembre, contra el 1 al 15 de agosto. Pero cuando el mes
    actual YA CERRO (la fecha de corte es su ultimo dia), el anterior va
    completo -- si no, al cerrar un mes de 30 dias contra uno de 31 se
    pierde el dia 31, y al cerrar febrero se pierden 3 dias de enero.

    Caso real que lo destapo (01-10-2026): septiembre cerrado contra
    agosto dejaba afuera el lunes 31-08, cierre de mes, $45.373.583. La
    variacion se veia en -5,7% y era -13,1%.

    Antes de esto habia DOS criterios distintos en el codigo, y ninguno
    acertaba siempre: 7 funciones cortaban en el mismo dia (falla al
    cierre) y get_vta_mes_mg_acum_pg / get_vta_mg_mensual_pg sumaban el
    mes anterior completo siempre (falla a mitad de mes: el 15 comparaba
    quince dias contra un mes entero). Este helper reemplaza a los dos.

    Devuelve 31 al cierre porque cubre cualquier mes entero, sea de 28,
    30 o 31 dias."""
    ultimo_dia = calendar.monthrange(fecha_datos.year, fecha_datos.month)[1]
    return 31 if fecha_datos.day == ultimo_dia else fecha_datos.day


def _fecha_datos_pg(cur, fecha_corte=None):
    """Equivalente Postgres de data_loader._fecha_datos(): en vez de
    leer data/comercial/fecha_confirmada.txt, lee la tabla
    control_datos (fila area='comercial'). Reutiliza el cursor que le
    pasa el caller (misma conexion, no abre una nueva).

    fecha_corte (opcional): si el usuario eligio una fecha de corte
    manual (selector "Datos al", ver session["fecha_corte"] en app.py),
    se retorna tal cual -- bypasea el calculo de max_fecha/confirmada
    por completo. OJO: esto SOLO fija mes_actual/dia_actual para los
    callers; cada query que suma "ano = 2026" sin acotar por dia debe
    ademas agregar el mismo corte (mes < mes_actual OR (mes=mes_actual
    AND dia<=dia_actual)) a su WHERE, o el corte no tiene efecto real
    sobre el numero -- ver auditoria 2026-09-03, cada get_*_pg fue
    revisado a mano para esto."""
    if fecha_corte is not None:
        return fecha_corte
    hoy = _hoy()
    # Acotado por rango de fecha_conta y no por "ano = X AND mes = Y":
    # lo segundo no usa ningun indice (seq scan de la tabla completa,
    # ~380 ms) y esta consulta corre en CADA request comercial. Por
    # rango si entra por idx_ventas_fecha_conta.
    primero = date(hoy.year, hoy.month, 1)
    siguiente = date(hoy.year + 1, 1, 1) if hoy.month == 12 else date(hoy.year, hoy.month + 1, 1)
    cur.execute(
        """SELECT
             (SELECT max(fecha_conta) FROM ventas
               WHERE fecha_conta >= %(desde)s AND fecha_conta < %(hasta)s) AS max_fecha,
             (SELECT fecha_confirmada FROM control_datos WHERE area = 'comercial') AS confirmada""",
        {"desde": primero, "hasta": siguiente},
    )
    fila = cur.fetchone()
    max_fecha = fila["max_fecha"]
    fecha_real = max_fecha if max_fecha is not None else hoy - timedelta(days=1)

    confirmada = fila["confirmada"]
    if confirmada and confirmada > fecha_real:
        return confirmada
    return fecha_real


def fecha_datos_real_pg():
    """fecha_datos SIN override -- para el selector "Datos al" (app.py):
    valida que la fecha de corte elegida por el usuario no sea futura
    respecto a lo realmente cargado, y sirve de tope maximo (`max`) en
    el input de fecha del frontend. Abre su propia conexion (no se
    reutiliza cursor de otro caller)."""
    with db.conexion_pool() as conn:
        with conn.cursor() as cur:
            return _fecha_datos_pg(cur)


def _filtro_sucursal_sql(filtro_sucursal):
    """Retorna (fragmento_sql, valor_param) para el filtro de sucursal.
    Igual que _col_coincide en data_loader.py: acepta un string o una
    lista/tupla (perfiles combinados, ej. "Express" = ["CH","MP"])."""
    if not filtro_sucursal:
        return "", None
    valores = list(filtro_sucursal) if isinstance(filtro_sucursal, (list, tuple, set)) else [filtro_sucursal]
    return " AND sucursal_logica = ANY(%(suc)s)", valores


def _filtro_canal_sql(filtro_canal):
    """Igual que _filtro_sucursal_sql pero para tipo_venta -- usado
    para forzar el perfil de E-commerce (Elennys Perez) a solo sus
    canales (ver CANALES_ECOMMERCE en app.py)."""
    if not filtro_canal:
        return "", None
    valores = list(filtro_canal) if isinstance(filtro_canal, (list, tuple, set)) else [filtro_canal]
    return " AND tipo_venta = ANY(%(canal)s)", valores


def get_resumen_pg(filtro_sucursal=None, filtro_canal=None, fecha_corte=None):
    frag_suc, suc = _filtro_sucursal_sql(filtro_sucursal)
    frag_canal, canal = _filtro_canal_sql(filtro_canal)
    params = {}
    if suc:
        params["suc"] = suc
    if canal:
        params["canal"] = canal

    with db.conexion_pool() as conn:
        with conn.cursor() as cur:
            fecha_datos = _fecha_datos_pg(cur, fecha_corte)
            # Año actual = el de la fecha de datos (o de corte): con un corte en
            # 2025 la pantalla muestra 2025 contra 2024, y en enero 2027 pasa sola.
            ano_act = fecha_datos.year
            ano_ant = ano_act - 1
            params.update({"ano_act": ano_act, "ano_ant": ano_ant})
            mes_actual = fecha_datos.month
            dia_actual = fecha_datos.day
            mes_anterior = mes_actual - 1 if mes_actual > 1 else 12
            params.update({"mes_actual": mes_actual, "dia_actual": dia_actual, "mes_anterior": mes_anterior,
                           "dia_mes_ant": dia_corte_mes_anterior(fecha_datos)})

            cur.execute(
                f"""SELECT
                      coalesce(sum(total) FILTER (
                          WHERE ano = %(ano_act)s AND (mes < %(mes_actual)s OR (mes = %(mes_actual)s AND dia <= %(dia_actual)s))
                      ), 0) AS venta_ano_26,
                      coalesce(sum(total) FILTER (
                          WHERE ano = %(ano_ant)s AND (mes < %(mes_actual)s OR (mes = %(mes_actual)s AND dia <= %(dia_actual)s))
                      ), 0) AS venta_ano_25,
                      coalesce(sum(total) FILTER (WHERE ano = %(ano_act)s AND mes = %(mes_actual)s AND dia <= %(dia_actual)s), 0) AS venta_mes_26,
                      coalesce(sum(utilidad_bruta) FILTER (WHERE ano = %(ano_act)s AND mes = %(mes_actual)s AND dia <= %(dia_actual)s), 0) AS utilidad_mes,
                      coalesce(sum(total) FILTER (WHERE ano = %(ano_ant)s AND mes = %(mes_actual)s AND dia <= %(dia_actual)s), 0) AS venta_mes_25,
                      coalesce(sum(total) FILTER (WHERE ano = %(ano_act)s AND mes = %(mes_anterior)s AND dia <= %(dia_mes_ant)s), 0) AS venta_mes_ant
                    FROM v_ventas
                    WHERE ano IN (%(ano_ant)s, %(ano_act)s) {frag_suc} {frag_canal}""",
                params,
            )
            r = cur.fetchone()

    venta_ano_26 = float(r["venta_ano_26"])
    venta_ano_25 = float(r["venta_ano_25"])
    venta_mes_26 = float(r["venta_mes_26"])
    utilidad_mes = float(r["utilidad_mes"])
    venta_mes_25 = float(r["venta_mes_25"])
    venta_mes_ant = float(r["venta_mes_ant"])
    mg_pct = round(utilidad_mes / venta_mes_26 * 100, 1) if venta_mes_26 > 0 else 0.0

    return {
        "v_ano_actual":       round(venta_ano_26, 0),
        "v_ano_anterior":     round(venta_ano_25, 0),
        "var_ano":            var_pct(venta_ano_26, venta_ano_25),
        "v_mes_actual":       round(venta_mes_26, 0),
        "v_mes_ant_ano":      round(venta_mes_25, 0),
        "var_mes_ano":        var_pct(venta_mes_26, venta_mes_25),
        "v_mes_ant_mes":      round(venta_mes_ant, 0),
        "var_mes_mes":        var_pct(venta_mes_26, venta_mes_ant),
        "utilidad_mes":       round(utilidad_mes, 0),
        "mg_pct":             mg_pct,
        "mes_nombre":         MESES.get(mes_actual, ""),
        "mes_anterior_nombre": MESES.get(mes_anterior, ""),
        "ano_actual":         ano_act,
        "ano_anterior":       ano_ant,
    }


def get_ventas_por_mes_pg(filtro_sucursal=None, filtro_canal=None, fecha_corte=None):
    frag_suc, suc = _filtro_sucursal_sql(filtro_sucursal)
    frag_canal, canal = _filtro_canal_sql(filtro_canal)
    params = {}
    if suc:
        params["suc"] = suc
    if canal:
        params["canal"] = canal

    with db.conexion_pool() as conn:
        with conn.cursor() as cur:
            # 2025 no lleva tope de dia -- es un ano cerrado, cada mes ya
            # esta completo independiente del corte elegido. 2026 si lo
            # necesita: el mes en curso (mes_actual) esta en progreso, y
            # sin este tope un dia de mas cargado por error se cuela en
            # la barra del mes (mismo caso real 2026-09-02).
            fecha_datos = _fecha_datos_pg(cur, fecha_corte)
            # Año actual = el de la fecha de datos (o de corte): con un corte en
            # 2025 la pantalla muestra 2025 contra 2024, y en enero 2027 pasa sola.
            ano_act = fecha_datos.year
            ano_ant = ano_act - 1
            params.update({"ano_act": ano_act, "ano_ant": ano_ant})
            params.update({"mes_actual": fecha_datos.month, "dia_actual": fecha_datos.day})
            cur.execute(
                f"""SELECT mes,
                      coalesce(sum(total) FILTER (
                          WHERE ano = %(ano_act)s AND (mes < %(mes_actual)s OR (mes = %(mes_actual)s AND dia <= %(dia_actual)s))
                      ), 0) AS v26,
                      coalesce(sum(total) FILTER (WHERE ano = %(ano_ant)s), 0) AS v25
                    FROM v_ventas
                    WHERE ano IN (%(ano_ant)s, %(ano_act)s) {frag_suc} {frag_canal}
                    GROUP BY mes""",
                params,
            )
            filas = cur.fetchall()

    por_mes = {f["mes"]: f for f in filas}
    meses = []
    for mes in range(1, 13):
        f = por_mes.get(mes, {"v26": 0, "v25": 0})
        meses.append({
            "mes":        mes,
            "mes_nombre": MESES.get(mes, ""),
            "actual":     round(float(f["v26"]), 0),
            "anterior":   round(float(f["v25"]), 0),
        })

    return {"meses": meses, "ano_actual": ano_act, "ano_anterior": ano_ant}


def get_ventas_por_campo_pg(campo, orden_map=None, top_n=None, filtro_sucursal=None, filtro_canal=None, fecha_corte=None):
    if campo not in COLUMNAS_AGRUPABLES:
        raise ValueError(f"Columna no permitida para agrupar: {campo}")
    campo_col = COLUMNAS_AGRUPABLES[campo]

    frag_suc, suc = _filtro_sucursal_sql(filtro_sucursal)
    frag_canal, canal = _filtro_canal_sql(filtro_canal)
    params = {}
    if suc:
        params["suc"] = suc
    if canal:
        params["canal"] = canal

    with db.conexion_pool() as conn:
        with conn.cursor() as cur:
            fecha_datos = _fecha_datos_pg(cur, fecha_corte)
            # Año actual = el de la fecha de datos (o de corte): con un corte en
            # 2025 la pantalla muestra 2025 contra 2024, y en enero 2027 pasa sola.
            ano_act = fecha_datos.year
            ano_ant = ano_act - 1
            params.update({"ano_act": ano_act, "ano_ant": ano_ant})
            mes_actual = fecha_datos.month
            dia_actual = fecha_datos.day
            mes_anterior = mes_actual - 1 if mes_actual > 1 else 12
            params.update({"mes_actual": mes_actual, "dia_actual": dia_actual, "mes_anterior": mes_anterior,
                           "dia_mes_ant": dia_corte_mes_anterior(fecha_datos)})

            # Un solo GROUP BY sobre TODA la tabla (ambos anos, sin
            # restriccion de fecha) enumera de una todos los valores
            # distintos de {campo} que aparecen en cualquiera de los
            # dos anos -- exactamente lo que la version pandas hacia
            # con el union de .unique() de cada dataframe. Cada
            # ventana (ano actual, YTD ano anterior, mes actual, mes
            # anterior) se calcula en la misma pasada con FILTER.
            cur.execute(
                f"""SELECT {campo_col} AS val,
                      coalesce(sum(total) FILTER (
                          WHERE ano = %(ano_act)s AND (mes < %(mes_actual)s OR (mes = %(mes_actual)s AND dia <= %(dia_actual)s))
                      ), 0) AS v_ano_26,
                      coalesce(sum(total) FILTER (
                          WHERE ano = %(ano_ant)s AND (mes < %(mes_actual)s OR (mes = %(mes_actual)s AND dia <= %(dia_actual)s))
                      ), 0) AS v_ano_25,
                      coalesce(sum(total) FILTER (WHERE ano = %(ano_act)s AND mes = %(mes_actual)s AND dia <= %(dia_actual)s), 0) AS v_mes_26,
                      coalesce(sum(utilidad_bruta) FILTER (WHERE ano = %(ano_act)s AND mes = %(mes_actual)s AND dia <= %(dia_actual)s), 0) AS util_mes,
                      coalesce(sum(total) FILTER (WHERE ano = %(ano_act)s AND mes = %(mes_anterior)s AND dia <= %(dia_mes_ant)s), 0) AS v_mes_prev
                    FROM v_ventas
                    WHERE {campo_col} IS NOT NULL {frag_suc} {frag_canal}
                    GROUP BY {campo_col}""",
                params,
            )
            filas = cur.fetchall()

    resultado = []
    for f in filas:
        v_ano_26   = float(f["v_ano_26"])
        v_ano_25   = float(f["v_ano_25"])
        v_mes_26   = float(f["v_mes_26"])
        util_mes   = float(f["util_mes"])
        v_mes_prev = float(f["v_mes_prev"])
        mg_mes     = round(util_mes / v_mes_26 * 100, 1) if v_mes_26 > 0 else 0.0

        resultado.append({
            "nombre":         str(f["val"]),
            "v_ano_actual":   round(v_ano_26, 0),
            "v_ano_anterior": round(v_ano_25, 0),
            "var_ano":        var_pct(v_ano_26, v_ano_25),
            "v_mes_actual":   round(v_mes_26, 0),
            "v_mes_anterior": round(v_mes_prev, 0),
            "var_mes":        var_pct(v_mes_26, v_mes_prev),
            "utilidad_mes":   round(util_mes, 0),
            "mg_mes":         mg_mes,
        })

    if orden_map:
        resultado.sort(key=lambda r: orden_map.get(r["nombre"], 99))
    else:
        resultado.sort(key=lambda r: -r["v_mes_actual"])

    t_mes_actual   = sum(r["v_mes_actual"]   for r in resultado)
    t_mes_anterior = sum(r["v_mes_anterior"] for r in resultado)
    t_ano_actual   = sum(r["v_ano_actual"]   for r in resultado)
    t_ano_anterior = sum(r["v_ano_anterior"] for r in resultado)
    t_utilidad_mes = sum(r["utilidad_mes"]   for r in resultado)
    total = {
        "nombre":         "TOTAL GENERAL",
        "v_mes_actual":   t_mes_actual,
        "v_mes_anterior": t_mes_anterior,
        "var_mes":        var_pct(t_mes_actual, t_mes_anterior),
        "v_ano_actual":   t_ano_actual,
        "v_ano_anterior": t_ano_anterior,
        "var_ano":        var_pct(t_ano_actual, t_ano_anterior),
        "utilidad_mes":   t_utilidad_mes,
        "mg_mes":         round(t_utilidad_mes / t_mes_actual * 100, 1) if t_mes_actual > 0 else 0.0,
    }

    if top_n:
        resultado = resultado[:top_n]

    return {
        "items":        resultado,
        "total":        total,
        "ano_actual":         ano_act,
        "ano_anterior":       ano_ant,
        "mes_nombre":         MESES.get(mes_actual, ""),
        "mes_anterior_nombre": MESES.get(mes_anterior, ""),
    }


def get_ventas_por_sucursal_pg(filtro_sucursal=None, filtro_canal=None, fecha_corte=None):
    # Sin orden_map -- get_ventas_por_campo_pg ordena por defecto de
    # mayor a menor venta del mes (ver su "else: sort by -v_mes_actual"),
    # que es justo lo que se quiere aca: la sucursal que mas vende
    # arriba, no un orden fijo MT/LC/MR/.../CANAL DIGITAL que deja
    # siempre al final a la que mas vende si no es una sucursal fisica
    # tradicional (pedido explicito del usuario).
    data = get_ventas_por_campo_pg("SUCURSAL_LOGICA", filtro_sucursal=filtro_sucursal, filtro_canal=filtro_canal, fecha_corte=fecha_corte)
    return {
        "sucursales":   [{**r, "sucursal": r["nombre"]} for r in data["items"]],
        "total":        data["total"],
        "ano_actual":          data["ano_actual"],
        "ano_anterior":        data["ano_anterior"],
        "mes_nombre":          data["mes_nombre"],
        "mes_anterior_nombre": data["mes_anterior_nombre"],
    }


def get_ventas_por_vendedor_pg(filtro_sucursal=None, filtro_canal=None, fecha_corte=None):
    # Se agrupa por VENDEDOR (nombre real SAP), no VENDEDOR_RPT -- ver
    # docstring de data_loader.get_ventas_por_vendedor.
    return get_ventas_por_campo_pg("VENDEDOR", filtro_sucursal=filtro_sucursal, filtro_canal=filtro_canal, fecha_corte=fecha_corte)


def get_ventas_por_canal_pg(filtro_sucursal=None, filtro_canal=None, fecha_corte=None):
    return get_ventas_por_campo_pg("TIPO_VENTA", filtro_sucursal=filtro_sucursal, filtro_canal=filtro_canal, fecha_corte=fecha_corte)


def get_ventas_por_procedencia_pg(filtro_sucursal=None, filtro_canal=None, fecha_corte=None):
    return get_ventas_por_campo_pg("PROCEDENCIA", filtro_sucursal=filtro_sucursal, filtro_canal=filtro_canal, fecha_corte=fecha_corte)


def get_ventas_por_cliente_pg(filtro_sucursal=None, filtro_canal=None, fecha_corte=None):
    return get_ventas_por_campo_pg("NOMBRE_CLIENTE", top_n=15, filtro_sucursal=filtro_sucursal, filtro_canal=filtro_canal, fecha_corte=fecha_corte)


def get_ventas_por_producto_pg(filtro_sucursal=None, filtro_canal=None, fecha_corte=None):
    data = get_ventas_por_campo_pg("PRODUCTO_KEY", top_n=15, filtro_sucursal=filtro_sucursal, filtro_canal=filtro_canal, fecha_corte=fecha_corte)
    for r in data["items"]:
        codigo, _, descripcion = r["nombre"].partition("||")
        r["codigo"] = codigo
        r["nombre"] = descripcion
    return data


def get_ventas_por_familia_pg(agrupar_por="familia", filtro_sucursal=None, filtro_canal=None, fecha_corte=None):
    campo = "MARCA" if agrupar_por == "marca" else "FAMILIA"
    top_n = 30 if campo == "MARCA" else None
    return get_ventas_por_campo_pg(campo, top_n=top_n, filtro_sucursal=filtro_sucursal, filtro_canal=filtro_canal, fecha_corte=fecha_corte)


def get_filtros_proyeccion_pg(filtro_sucursal=None, filtro_canal=None, fecha_corte=None):
    frag_suc, suc = _filtro_sucursal_sql(filtro_sucursal)
    frag_canal, canal = _filtro_canal_sql(filtro_canal)
    params = {}
    if suc:
        params["suc"] = suc
    if canal:
        params["canal"] = canal
    orden = {s: i for i, s in enumerate(ORDEN_SUCURSALES)}

    with db.conexion_pool() as conn:
        with conn.cursor() as cur:
            # Opciones del año de la fecha de datos (o de corte)
            params["ano_act"] = _fecha_datos_pg(cur, fecha_corte).year
            cur.execute(
                f"""SELECT
                      array_agg(DISTINCT sucursal_logica) FILTER (WHERE sucursal_logica IS NOT NULL) AS sucursales,
                      array_agg(DISTINCT vendedor_rpt)     FILTER (WHERE vendedor_rpt IS NOT NULL AND vendedor_rpt != 'OTROS') AS vendedores,
                      array_agg(DISTINCT tipo_venta)       FILTER (WHERE tipo_venta IS NOT NULL) AS tipo_venta,
                      array_agg(DISTINCT familia)          FILTER (WHERE familia IS NOT NULL) AS familias,
                      array_agg(DISTINCT marca)            FILTER (WHERE marca IS NOT NULL) AS marcas,
                      array_agg(DISTINCT subfamilia)       FILTER (WHERE subfamilia IS NOT NULL) AS subfamilias,
                      array_agg(DISTINCT procedencia)      FILTER (WHERE procedencia IS NOT NULL) AS procedencias
                    FROM v_ventas
                    WHERE ano = %(ano_act)s {frag_suc} {frag_canal}""",
                params,
            )
            r = cur.fetchone()

    sucursales = sorted(r["sucursales"] or [], key=lambda s: orden.get(s, 99))
    if "SE" in sucursales and "CMD" in sucursales:
        sucursales.insert(sucursales.index("CMD") + 1, "SI")

    return {
        "sucursales":   sucursales,
        "vendedores":   sorted(r["vendedores"] or []),
        "tipo_venta":   sorted(r["tipo_venta"] or []),
        "familias":     sorted(r["familias"] or []),
        "marcas":       sorted(r["marcas"] or []),
        "subfamilias":  sorted(r["subfamilias"] or []),
        "procedencias": sorted(r["procedencias"] or []),
    }


def _leer_ne_x_facturar_pg(cur):
    cur.execute("SELECT sucursal, vendedor, monto_ne FROM ne_x_facturar")
    return {(f["sucursal"], f["vendedor"]): float(f["monto_ne"]) for f in cur.fetchall()}


def get_proyeccion_pg(filtros=None, fecha_corte=None):
    frag_filtros, params = _filtros_comunes_sql(filtros)

    with db.conexion_pool() as conn:
        with conn.cursor() as cur:
            fecha_datos = _fecha_datos_pg(cur, fecha_corte)
            # Año actual = el de la fecha de datos (o de corte): con un corte en
            # 2025 la pantalla muestra 2025 contra 2024, y en enero 2027 pasa sola.
            ano_act = fecha_datos.year
            ano_ant = ano_act - 1
            params.update({"ano_act": ano_act, "ano_ant": ano_ant})
            mes_actual = fecha_datos.month
            dia_actual = fecha_datos.day
            mes_anterior = mes_actual - 1 if mes_actual > 1 else 12
            params.update({"mes_actual": mes_actual, "dia_actual": dia_actual, "mes_anterior": mes_anterior,
                           "dia_mes_ant": dia_corte_mes_anterior(fecha_datos)})

            cur.execute(
                f"""SELECT
                      coalesce(sum(total) FILTER (
                          WHERE ano = %(ano_act)s AND (mes < %(mes_actual)s OR (mes = %(mes_actual)s AND dia <= %(dia_actual)s))
                      ), 0) AS v_ano_26,
                      coalesce(sum(total) FILTER (
                          WHERE ano = %(ano_ant)s AND (mes < %(mes_actual)s OR (mes = %(mes_actual)s AND dia <= %(dia_actual)s))
                      ), 0) AS v_ano_25,
                      coalesce(sum(total) FILTER (WHERE ano = %(ano_act)s AND mes = %(mes_actual)s AND dia <= %(dia_actual)s), 0) AS v_mes_26,
                      coalesce(sum(total) FILTER (WHERE ano = %(ano_ant)s AND mes = %(mes_actual)s AND dia <= %(dia_actual)s), 0) AS v_mes_25,
                      coalesce(sum(total) FILTER (WHERE ano = %(ano_act)s AND mes = %(mes_anterior)s AND dia <= %(dia_mes_ant)s), 0) AS v_mes_ant
                    FROM v_ventas
                    WHERE ano IN (%(ano_ant)s, %(ano_act)s) {frag_filtros}""",
                params,
            )
            r = cur.fetchone()
            v_ano_26  = float(r["v_ano_26"])
            v_ano_25  = float(r["v_ano_25"])
            v_mes_26  = float(r["v_mes_26"])
            v_mes_25  = float(r["v_mes_25"])
            v_mes_ant = float(r["v_mes_ant"])

            dh_total         = _dias_habiles_mes(ano_act, mes_actual)
            dh_transcurridos = _dias_habiles_hasta(ano_act, mes_actual, dia_actual)

            inicio_ano = date(ano_act, 1, 1)
            doy = (fecha_datos - inicio_ano).days + 1
            proyeccion_anual = round(v_ano_26 * 365 / doy, 0) if doy > 0 else 0

            kpis = {
                "v_ano_actual":       round(v_ano_26, 0),
                "v_ano_anterior":     round(v_ano_25, 0),
                "var_ano":            var_pct(v_ano_26, v_ano_25),
                "v_mes_actual":       round(v_mes_26, 0),
                "v_mes_ant_ano":      round(v_mes_25, 0),
                "var_mes_ano":        var_pct(v_mes_26, v_mes_25),
                "v_mes_ant_mes":      round(v_mes_ant, 0),
                "var_mes_mes":        var_pct(v_mes_26, v_mes_ant),
                "proyeccion_anual":   proyeccion_anual,
                "dh_transcurridos":   dh_transcurridos,
                "dh_total":           dh_total,
                "fecha_datos":        fecha_datos.strftime("%d/%m/%Y"),
                "mes_nombre":         MESES.get(mes_actual, ""),
                "mes_anterior_nombre":MESES.get(mes_anterior, ""),
                "ano_actual":         ano_act,
                "ano_anterior":       ano_ant,
            }

            factor_mes = dh_total / dh_transcurridos if dh_transcurridos > 0 else 1.0

            # Union de filas presentes en mes actual 2026 O en el mismo
            # tramo de dia de 2025 -- equivalente al merge(how="outer")
            # de la version pandas; coalesce cubre el fillna(0).
            cur.execute(
                f"""SELECT sucursal_logica, vendedor_rpt,
                      coalesce(sum(total) FILTER (WHERE ano = %(ano_act)s AND mes = %(mes_actual)s AND dia <= %(dia_actual)s), 0) AS vta_mes,
                      coalesce(sum(utilidad_bruta) FILTER (WHERE ano = %(ano_act)s AND mes = %(mes_actual)s AND dia <= %(dia_actual)s), 0) AS mg_mes,
                      count(DISTINCT (doc_sap, folio)) FILTER (WHERE ano = %(ano_act)s AND mes = %(mes_actual)s AND dia <= %(dia_actual)s) AS nro_docs,
                      coalesce(sum(total) FILTER (WHERE ano = %(ano_ant)s AND mes = %(mes_actual)s AND dia <= %(dia_actual)s), 0) AS vta_ant
                    FROM v_ventas
                    WHERE (
                      (ano = %(ano_act)s AND mes = %(mes_actual)s AND dia <= %(dia_actual)s)
                      OR (ano = %(ano_ant)s AND mes = %(mes_actual)s AND dia <= %(dia_actual)s)
                    ) {frag_filtros}
                    GROUP BY sucursal_logica, vendedor_rpt""",
                params,
            )
            filas_agg = cur.fetchall()

            ne_montos = _leer_ne_x_facturar_pg(cur)

    filas = []
    for row in filas_agg:
        suc     = row["sucursal_logica"]
        vend    = row["vendedor_rpt"]
        vta     = float(row["vta_mes"])
        mg      = float(row["mg_mes"])
        docs    = int(row["nro_docs"])
        vta_ant = float(row["vta_ant"])
        pct_mg  = round(mg / vta * 100, 1) if vta > 0 else 0.0
        proy_l  = round(vta * factor_mes, 0)
        proy_mg = round(mg  * factor_mes, 0)
        monto_ne = ne_montos.get((suc, vend), 0.0)
        filas.append({
            "sucursal":  suc,
            "vendedor":  vend,
            "nro_docs":  docs,
            "vta_mes":   round(vta, 0),
            "mg_mes":    round(mg,  0),
            "pct_mg":    pct_mg,
            "vta_ant":   round(vta_ant, 0),
            "var":       var_pct(vta, vta_ant),
            "proy_lineal": proy_l,
            "proy_mg":   proy_mg,
            "monto_ne":       round(monto_ne, 0),
            "proy_lineal_ne": round(proy_l + monto_ne, 0),
            "mg_con_ne":      round(proy_mg + monto_ne * MG_NE_PCT, 0),
            "is_otros":  vend == "OTROS",
        })

    total_proy_mes = round(v_mes_26 * factor_mes, 0)
    kpis["proy_lineal"] = total_proy_mes

    # Proyeccion con NE = la misma proyeccion lineal mas los Negocios
    # Ganados aun no facturados. Se suma el NE de las filas (no toda la
    # tabla ne_x_facturar) para que respete los filtros aplicados y
    # cuadre con la fila TOTAL GENERAL de la pantalla.
    total_ne = sum(x["monto_ne"] for x in filas)
    kpis["monto_ne"] = round(total_ne, 0)
    kpis["proy_lineal_ne"] = round(total_proy_mes + total_ne, 0)

    # Sucursales ordenadas por venta total del mes (mayor a menor), no
    # por un orden fijo MT/LC/MR/.../CANAL DIGITAL -- ese orden fijo
    # deja siempre al final a la sucursal que mas vende si no es una
    # sucursal fisica tradicional (pedido explicito del usuario, valido
    # para todas las pantallas de reporte por sucursal).
    venta_por_suc = {}
    for x in filas:
        venta_por_suc[x["sucursal"]] = venta_por_suc.get(x["sucursal"], 0.0) + x["vta_mes"]
    orden_suc = {suc: -venta for suc, venta in venta_por_suc.items()}
    filas.sort(key=lambda x: (
        orden_suc.get(x["sucursal"], 0),
        1 if x["is_otros"] else 0,
        -x["vta_mes"],
    ))

    return {"kpis": kpis, "filas": filas}


def tomar_candado(nombre, espera_max=240, vence_min=20):
    """Toma el candado `nombre` de la tabla candado_carga (migracion 025)
    y devuelve el token para soltarlo. Si otro proceso lo tiene, espera
    hasta `espera_max` segundos; un candado de un proceso que murio vence
    solo a los `vence_min` minutos. No usa pg_advisory_lock porque la
    conexion pasa por el pooler de Supabase en modo transaccion."""
    import time, uuid
    token = uuid.uuid4().hex
    limite = time.monotonic() + espera_max
    with db.get_connection() as conn:
        while True:
            fila = conn.execute(
                """UPDATE candado_carga SET tomado_en = now(), tomado_por = %s
                    WHERE nombre = %s
                      AND (tomado_en IS NULL OR tomado_en < now() - make_interval(mins => %s))
                RETURNING nombre""", (token, nombre, vence_min)).fetchone()
            conn.commit()
            if fila:
                return token
            if time.monotonic() > limite:
                raise RuntimeError("Hay otra carga de ventas en curso. Intenta de nuevo en unos minutos.")
            time.sleep(5)


def soltar_candado(nombre, token):
    with db.get_connection() as conn:
        conn.execute("UPDATE candado_carga SET tomado_en = NULL, tomado_por = NULL WHERE nombre = %s AND tomado_por = %s",
                     (nombre, token))
        conn.commit()



def sincronizar_ventas_pg(df, fechas, tamano_lote=1500, reintentos=3, recalcular_erp=True):
    """Sincroniza en Postgres las filas de `df` que caen en `fechas`:
    delete-by-fecha + insert -- mismo criterio de dedupe por rango de
    fecha que usa el cache local (actualizar_desde_archivo_mensual) y
    el backfill inicial (scripts/backfill_fase1_comercial.py).

    `df` debe traer SUCURSAL_LOGICA/VENDEDOR_RPT ya aplicado (ver el
    callback on_nuevo en data_loader.actualizar_desde_archivo_mensual,
    que relee via get_df_2026() antes de llamar esto).

    Usa COPY (no executemany fila por fila) -- normalmente esto solo
    sincroniza el dia nuevo (pocos cientos de filas, executemany andaba
    bien), pero una resincronizacion de un mes completo (~11000 filas,
    ej. tras sacar la correccion de mal_total 2026-08-28) con
    executemany se cuelga por minutos: cada fila es un round-trip
    cliente-servidor, y la latencia real Chile-Supabase(Oregon) lo hace
    inviable a este volumen (mismo Gotcha que datos_duros_venta_mensual,
    ver Gotcha Postgres #2 en CLAUDE.md).

    tamano_lote mas chico que datos_duros_venta_mensual (1500 vs 20000)
    a proposito: `ventas` tiene 38 columnas (varias de texto largo,
    nombre_cliente/descripcion/etc.) contra las 3 columnas angostas de
    datos_duros_venta_mensual -- medido en la practica: un lote de
    ~11000 filas anchas se tardo tanto que el propio statement_timeout
    de Postgres (2min, aunque en este caso corto a los ~256s) lo
    cancelo a mitad de camino (rendimiento ~20 filas/seg contra las
    ~700-900 filas/seg de las filas angostas). 1500 filas anchas por
    lote se queda con margen debajo de ese limite.

    Commit por lote + reintento con reconexion si un lote falla --
    mismo patron que backfill_ventas() en backfill_fase1_comercial.py.
    Antes esto era un solo commit al final de todo (delete + todos los
    lotes en UNA transaccion larga): si el pooler de Supabase cortaba
    la conexion a mitad de camino (le pasa con transacciones largas,
    ver backfill_ventas), la excepcion sin manejar tumbaba la conexion
    HTTP completa -- el navegador lo ve como "sin conexion", no como
    un error normal con mensaje. Detectado en un intento real de subir
    ventas desde /subir_ventas.

    OJO al depurar esto a mano (matar el proceso Python desde afuera):
    matar el proceso de Windows NO cierra limpiamente la conexion del
    lado de Supabase -- la sesion queda "zombie" (state='active' o
    'idle in transaction (aborted)', bloqueando intentos siguientes).
    Hay que terminarla explicitamente con
    `select pg_terminate_backend(pid)` (ver pg_stat_activity), no basta
    con volver a matar el proceso de SO. Encontrado 2026-08-28."""
    fechas = list(fechas)
    if not fechas:
        return

    cols_sql = ", ".join(VENTAS_COLUMNAS)
    sql = f"copy ventas ({cols_sql}) from stdin"
    filas = [tuple(valor_sql(getattr(r, c)) for c in VENTAS_DF_COLS) for r in df.itertuples(index=False)]

    # Candado: dos cargas a la vez (ej. la diaria local + /subir_ventas)
    # borraban las mismas fechas y despues insertaban las dos -> filas
    # duplicadas (26-28/10/2026, +$70,6 MM, ver CLAUDE.md). Con el candado
    # la segunda espera, y su delete se lleva lo que inserto la primera.
    token = tomar_candado("sync_ventas")

    conn = None
    try:
        conn = db.get_connection()
        with conn.cursor() as cur:
            cur.execute("delete from ventas where fecha_conta = ANY(%s)", (fechas,))
        conn.commit()

        for i in range(0, len(filas), tamano_lote):
            lote = filas[i:i + tamano_lote]
            for intento in range(1, reintentos + 1):
                try:
                    with conn.cursor() as cur:
                        with cur.copy(sql) as copy:
                            for fila in lote:
                                copy.write_row(fila)
                    conn.commit()
                    break
                except Exception:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    if intento == reintentos:
                        raise
                    conn = db.get_connection()
    finally:
        try:
            if conn is not None:
                conn.close()
        finally:
            soltar_candado("sync_ventas", token)

    # La venta nueva cambia la comparacion contra el reporte del ERP (y el
    # dia de corte, ver _corte_reporte_erp): se recalcula el ajuste en toda
    # carga, tambien en la diaria. /subir_ventas lo hace por su cuenta para
    # poder avisar si falla. Si falla aqui, la venta ya quedo cargada igual.
    if recalcular_erp:
        for ano in sorted({f.year for f in fechas}):
            try:
                recalcular_ajuste_margen_erp_pg(ano)
            except Exception as e:
                print(f"Aviso: no se pudo recalcular el ajuste ERP {ano}: {e}")


def get_seguimiento_metas_pg(filtros=None, fecha_corte=None):
    frag_filtros, params = _filtros_comunes_sql(filtros)

    with db.conexion_pool() as conn:
        with conn.cursor() as cur:
            fecha_datos = _fecha_datos_pg(cur, fecha_corte)
            # Año actual = el de la fecha de datos (o de corte): con un corte en
            # 2025 la pantalla muestra 2025 contra 2024, y en enero 2027 pasa sola.
            ano_act = fecha_datos.year
            ano_ant = ano_act - 1
            params.update({"ano_act": ano_act, "ano_ant": ano_ant})
            mes_actual = fecha_datos.month
            dia_actual = fecha_datos.day
            mes_anterior = mes_actual - 1 if mes_actual > 1 else 12
            params.update({"mes_actual": mes_actual, "dia_actual": dia_actual, "mes_anterior": mes_anterior,
                           "dia_mes_ant": dia_corte_mes_anterior(fecha_datos)})

            cur.execute(
                f"""SELECT
                      coalesce(sum(total) FILTER (
                          WHERE ano = %(ano_act)s AND (mes < %(mes_actual)s OR (mes = %(mes_actual)s AND dia <= %(dia_actual)s))
                      ), 0) AS v_ano_26,
                      coalesce(sum(total) FILTER (
                          WHERE ano = %(ano_ant)s AND (mes < %(mes_actual)s OR (mes = %(mes_actual)s AND dia <= %(dia_actual)s))
                      ), 0) AS v_ano_25,
                      coalesce(sum(total) FILTER (WHERE ano = %(ano_act)s AND mes = %(mes_actual)s AND dia <= %(dia_actual)s), 0) AS v_mes_26,
                      coalesce(sum(total) FILTER (WHERE ano = %(ano_ant)s AND mes = %(mes_actual)s AND dia <= %(dia_actual)s), 0) AS v_mes_25,
                      coalesce(sum(total) FILTER (WHERE ano = %(ano_act)s AND mes = %(mes_anterior)s AND dia <= %(dia_mes_ant)s), 0) AS v_mes_ant
                    FROM v_ventas
                    WHERE ano IN (%(ano_ant)s, %(ano_act)s) {frag_filtros}""",
                params,
            )
            r = cur.fetchone()
            v_ano_26  = float(r["v_ano_26"])
            v_ano_25  = float(r["v_ano_25"])
            v_mes_26  = float(r["v_mes_26"])
            v_mes_25  = float(r["v_mes_25"])
            v_mes_ant = float(r["v_mes_ant"])

            dh_total         = _dias_habiles_mes(ano_act, mes_actual)
            dh_transcurridos = _dias_habiles_hasta(ano_act, mes_actual, dia_actual)
            factor_dias = dh_transcurridos / dh_total if dh_total > 0 else 0

            kpis = {
                "v_ano_actual":       round(v_ano_26, 0),
                "v_ano_anterior":     round(v_ano_25, 0),
                "var_ano":            var_pct(v_ano_26, v_ano_25),
                "v_mes_actual":       round(v_mes_26, 0),
                "v_mes_ant_ano":      round(v_mes_25, 0),
                "var_mes_ano":        var_pct(v_mes_26, v_mes_25),
                "v_mes_ant_mes":      round(v_mes_ant, 0),
                "var_mes_mes":        var_pct(v_mes_26, v_mes_ant),
                "dh_transcurridos":   dh_transcurridos,
                "dh_total":           dh_total,
                "fecha_datos":        fecha_datos.strftime("%d/%m/%Y"),
                "mes_nombre":         MESES.get(mes_actual, ""),
                "mes_anterior_nombre":MESES.get(mes_anterior, ""),
                "ano_actual":         ano_act,
                "ano_anterior":       ano_ant,
            }

            # Metas del mes actual -- ojo, igual que la version Excel: solo
            # se filtra por sucursal, NO por los otros 6 filtros de
            # _aplicar_filtros_comunes (asi se ven las metas de todo el
            # equipo de la sucursal aunque se filtre por un vendedor/
            # familia/etc puntual).
            filtro_suc = (filtros or {}).get("sucursal")
            frag_meta_suc = ""
            params_meta = {"mes_actual": mes_actual, "ano_act": ano_act}
            if filtro_suc and filtro_suc not in ("todas", "todos", ""):
                valores = list(filtro_suc) if isinstance(filtro_suc, (list, tuple, set)) else [filtro_suc]
                frag_meta_suc = " AND sucursal = ANY(%(suc_meta)s)"
                params_meta["suc_meta"] = valores

            cur.execute(
                f"SELECT sucursal, vendedor, meta FROM metas WHERE ano = %(ano_act)s AND mes = %(mes_actual)s {frag_meta_suc}",
                params_meta,
            )
            meta_dic = {(f["sucursal"].strip(), f["vendedor"].strip()): float(f["meta"]) for f in cur.fetchall()}

            # Ventas del mes por sucursal+vendedor (ya filtrado por los 7
            # filtros del panel via frag_filtros).
            cur.execute(
                f"""SELECT sucursal_logica, vendedor_rpt, coalesce(sum(total), 0) AS vta
                    FROM v_ventas
                    WHERE ano = %(ano_act)s AND mes = %(mes_actual)s AND dia <= %(dia_actual)s {frag_filtros}
                    GROUP BY sucursal_logica, vendedor_rpt""",
                params,
            )
            grp = {(f["sucursal_logica"], f["vendedor_rpt"]): float(f["vta"]) for f in cur.fetchall()}

    # Incluir vendedores con meta aunque no tengan venta
    claves = set(grp.keys()) | set(meta_dic.keys())

    filas = {}
    for (suc, vend) in claves:
        vta  = grp.get((suc, vend), 0.0)
        meta = meta_dic.get((suc, vend), 0.0)
        meta_acum  = round(meta * factor_dias, 0) if meta > 0 else 0
        pct_cumpl  = round((1 - vta / meta_acum) * 100, 1) if meta_acum > 0 else None
        pct_global = round((1 - vta / meta)       * 100, 1) if meta > 0       else None
        filas[(suc, vend)] = {
            "sucursal":  suc,
            "vendedor":  vend,
            "vta_mes":   round(vta, 0),
            "meta_acum": meta_acum,
            "pct_cumpl": pct_cumpl,
            "meta":      round(meta, 0),
            "pct_global":pct_global,
            "is_otros":  vend == "OTROS",
        }

    # Sucursales ordenadas por venta total del mes (mayor a menor), no
    # por un orden fijo -- mismo criterio que get_proyeccion_pg.
    lista = list(filas.values())
    venta_por_suc = {}
    for x in lista:
        venta_por_suc[x["sucursal"]] = venta_por_suc.get(x["sucursal"], 0.0) + x["vta_mes"]
    orden_suc = {suc: -venta for suc, venta in venta_por_suc.items()}
    lista.sort(key=lambda x: (
        orden_suc.get(x["sucursal"], 0),
        1 if x["is_otros"] else 0,
        -(x["meta"] or 0),
        # Desempate por nombre: sin esto, el orden entre vendedores con
        # la misma meta (tipicamente los de meta 0) lo terminaba
        # decidiendo el recorrido del set `claves` de mas arriba, que en
        # Python depende del hash de los strings y cambia en cada
        # proceso. Efecto visible: la tabla salia con las filas
        # barajadas distinto en cada carga de la pantalla.
        # Detectado 2026-09-14 comparando dos corridas identicas.
        x["vendedor"] or "",
    ))

    return {"kpis": kpis, "filas": lista}


def get_seguimiento_ppto_pg(filtro_sucursal=None, filtro_canal=None, fecha_corte=None):
    frag_suc, suc = _filtro_sucursal_sql(filtro_sucursal)
    frag_canal, canal = _filtro_canal_sql(filtro_canal)
    params = {}
    if suc:
        params["suc"] = suc
    if canal:
        params["canal"] = canal

    with db.conexion_pool() as conn:
        with conn.cursor() as cur:
            fecha_datos = _fecha_datos_pg(cur, fecha_corte)
            # Año actual = el de la fecha de datos (o de corte): con un corte en
            # 2025 la pantalla muestra 2025 contra 2024, y en enero 2027 pasa sola.
            ano_act = fecha_datos.year
            ano_ant = ano_act - 1
            params.update({"ano_act": ano_act, "ano_ant": ano_ant})
            mes_actual = fecha_datos.month
            dia_actual = fecha_datos.day
            mes_anterior = mes_actual - 1 if mes_actual > 1 else 12
            params.update({"mes_actual": mes_actual, "dia_actual": dia_actual, "mes_anterior": mes_anterior,
                           "dia_mes_ant": dia_corte_mes_anterior(fecha_datos)})

            cur.execute(
                f"""SELECT
                      coalesce(sum(total) FILTER (
                          WHERE ano = %(ano_act)s AND (mes < %(mes_actual)s OR (mes = %(mes_actual)s AND dia <= %(dia_actual)s))
                      ), 0) AS v_ano_26,
                      coalesce(sum(total) FILTER (
                          WHERE ano = %(ano_ant)s AND (mes < %(mes_actual)s OR (mes = %(mes_actual)s AND dia <= %(dia_actual)s))
                      ), 0) AS v_ano_25,
                      coalesce(sum(total) FILTER (WHERE ano = %(ano_act)s AND mes = %(mes_actual)s AND dia <= %(dia_actual)s), 0) AS v_mes_26,
                      coalesce(sum(total) FILTER (WHERE ano = %(ano_ant)s AND mes = %(mes_actual)s AND dia <= %(dia_actual)s), 0) AS v_mes_25,
                      coalesce(sum(total) FILTER (WHERE ano = %(ano_act)s AND mes = %(mes_anterior)s AND dia <= %(dia_mes_ant)s), 0) AS v_mes_ant
                    FROM v_ventas
                    WHERE ano IN (%(ano_ant)s, %(ano_act)s) {frag_suc} {frag_canal}""",
                params,
            )
            r = cur.fetchone()
            v_ano_26  = float(r["v_ano_26"])
            v_ano_25  = float(r["v_ano_25"])
            v_mes_26  = float(r["v_mes_26"])
            v_mes_25  = float(r["v_mes_25"])
            v_mes_ant = float(r["v_mes_ant"])

            inicio_ano   = date(ano_act, 1, 1)
            doy          = (fecha_datos - inicio_ano).days + 1
            factor_anual = doy / 365.0

            kpis = {
                "v_ano_actual":        round(v_ano_26, 0),
                "v_ano_anterior":      round(v_ano_25, 0),
                "var_ano":             var_pct(v_ano_26, v_ano_25),
                "v_mes_actual":        round(v_mes_26, 0),
                "v_mes_ant_ano":       round(v_mes_25, 0),
                "var_mes_ano":         var_pct(v_mes_26, v_mes_25),
                "v_mes_ant_mes":       round(v_mes_ant, 0),
                "var_mes_mes":         var_pct(v_mes_26, v_mes_ant),
                "dh_transcurridos":    _dias_habiles_hasta(ano_act, mes_actual, dia_actual),
                "dh_total":            _dias_habiles_mes(ano_act, mes_actual),
                "fecha_datos":         fecha_datos.strftime("%d/%m/%Y"),
                "mes_nombre":          MESES.get(mes_actual, ""),
                "mes_anterior_nombre": MESES.get(mes_anterior, ""),
                "ano_actual":          ano_act,
                "ano_anterior":        ano_ant,
            }

            cur.execute("SELECT sucursal, presupuesto_anual FROM presupuesto WHERE ano = %(ano_act)s", params)
            ppto_dic = {f["sucursal"].strip(): float(f["presupuesto_anual"]) for f in cur.fetchall()}

            # sucursales presentes en 2026 (igual que "unique()" sobre df26) +
            # acumulado 2026 (YTD completo) y 2025 (mismo tramo de dias) --
            # n26 sirve para excluir una sucursal que solo tenga historia en
            # 2025 (no aparece en df26, no deberia listarse).
            cur.execute(
                f"""SELECT sucursal_logica,
                      coalesce(sum(total) FILTER (
                          WHERE ano = %(ano_act)s AND (mes < %(mes_actual)s OR (mes = %(mes_actual)s AND dia <= %(dia_actual)s))
                      ), 0) AS acum_26,
                      coalesce(sum(total) FILTER (
                          WHERE ano = %(ano_ant)s AND (mes < %(mes_actual)s OR (mes = %(mes_actual)s AND dia <= %(dia_actual)s))
                      ), 0) AS acum_25,
                      count(*) FILTER (WHERE ano = %(ano_act)s) AS n26
                    FROM v_ventas
                    WHERE ano IN (%(ano_ant)s, %(ano_act)s) AND sucursal_logica IS NOT NULL {frag_suc} {frag_canal}
                    GROUP BY sucursal_logica""",
                params,
            )
            acumulados = {f["sucursal_logica"]: f for f in cur.fetchall()}

            # mes en curso (2026) tope por dia -- mismo caso que
            # get_ventas_por_mes_pg (grafico mensual, la barra del mes
            # actual no debe pasarse del corte elegido). 2025 no lo
            # necesita, ano cerrado.
            # La grilla por sucursal y la fila de totales salen del
            # mismo escaneo con distinto GROUP BY: GROUPING SETS las
            # trae juntas en una consulta en vez de dos. grouping()
            # marca cual fila es el subtotal -- ahi sucursal_logica
            # viene en NULL por agregacion, no por dato faltante.
            cur.execute(
                f"""SELECT sucursal_logica, ano, mes,
                      grouping(sucursal_logica) AS g_suc,
                      coalesce(sum(total), 0) AS v
                    FROM v_ventas
                    WHERE (
                      ano = %(ano_ant)s
                      OR (ano = %(ano_act)s AND (mes < %(mes_actual)s OR (mes = %(mes_actual)s AND dia <= %(dia_actual)s)))
                    ) {frag_suc} {frag_canal}
                    GROUP BY GROUPING SETS ((sucursal_logica, ano, mes), (ano, mes))""",
                params,
            )
            grid, totales_grid = {}, {}
            for f in cur.fetchall():
                if f["g_suc"]:
                    totales_grid[(f["ano"], f["mes"])] = float(f["v"])
                elif f["sucursal_logica"] is not None:
                    grid[(f["sucursal_logica"], f["ano"], f["mes"])] = float(f["v"])

    # Ordenadas por venta acumulada (mayor a menor), no por un orden
    # fijo -- mismo criterio que get_proyeccion_pg.
    sucursales = sorted(
        (s for s, f in acumulados.items() if f["n26"] > 0),
        key=lambda s: -float(acumulados[s]["acum_26"]),
    )

    tabla_acum = []
    for suc in sucursales:
        f = acumulados[suc]
        acum_26 = float(f["acum_26"])
        acum_25 = float(f["acum_25"])
        ppto_anual = ppto_dic.get(suc, 0.0)
        ppto_ytd   = ppto_anual * factor_anual
        proyeccion = acum_26 / factor_anual if factor_anual > 0 else 0.0
        var_ppto_v = var_pct(acum_26, ppto_ytd) if ppto_ytd > 0 else None
        tabla_acum.append({
            "sucursal":     suc,
            "vta_acum":     round(acum_26,    0),
            "vta_acum_ant": round(acum_25,    0),
            "pct_crec":     var_pct(acum_26, acum_25),
            "ppto_anual":   round(ppto_anual, 0),
            "ppto_ytd":     round(ppto_ytd,   0),
            "var_ppto":     var_ppto_v,
            "proyeccion":   round(proyeccion, 0),
        })

    mensual_25 = {s: [round(grid.get((s, ano_ant, m), 0.0), 0) for m in range(1, 13)] for s in sucursales}
    mensual_26 = {s: [round(grid.get((s, ano_act, m), 0.0), 0) for m in range(1, 13)] for s in sucursales}
    totales_25 = [round(totales_grid.get((ano_ant, m), 0.0), 0) for m in range(1, 13)]
    totales_26 = [round(totales_grid.get((ano_act, m), 0.0), 0) for m in range(1, 13)]

    if filtro_sucursal:
        claves_ppto = filtro_sucursal if isinstance(filtro_sucursal, (list, tuple, set)) else [filtro_sucursal]
        ppto_anual_total = sum(ppto_dic.get(s, 0.0) for s in claves_ppto)
    else:
        ppto_anual_total = sum(ppto_dic.values())
    ppto_mensual = [round(ppto_anual_total / 12, 0)] * 12

    return {
        "kpis":          kpis,
        "tabla_acum":    tabla_acum,
        "mensual_25":    mensual_25,
        "mensual_26":    mensual_26,
        "totales_25":    totales_25,
        "totales_26":    totales_26,
        "ppto_mensual":  ppto_mensual,
        "sucursales":    sucursales,
        "meses_nombres": list(MESES.values()),
    }


def get_filtros_vta_acum_pg(filtro_sucursal=None, filtro_canal=None, filtro_vendedor=None, fecha_corte=None):
    frag_suc, suc = _filtro_sucursal_sql(filtro_sucursal)
    frag_canal, canal = _filtro_canal_sql(filtro_canal)
    params = {}
    if suc:
        params["suc"] = suc
    if canal:
        params["canal"] = canal
    # Cuenta de vendedor: las opciones de los filtros salen solo de su
    # propia venta (no ve los clientes ni productos de los demas).
    if filtro_vendedor:
        frag_canal += " AND vendedor = %(vend)s"
        params["vend"] = filtro_vendedor

    with db.conexion_pool() as conn:
        with conn.cursor() as cur:
            # Opciones del año de la fecha de datos (o de corte)
            params["ano_act"] = _fecha_datos_pg(cur, fecha_corte).year
            cur.execute(
                f"""SELECT
                      array_agg(DISTINCT vendedor)       FILTER (WHERE vendedor IS NOT NULL AND trim(vendedor) != '') AS vendedor,
                      array_agg(DISTINCT familia)        FILTER (WHERE familia IS NOT NULL AND trim(familia) != '') AS familia,
                      array_agg(DISTINCT marca)          FILTER (WHERE marca IS NOT NULL AND trim(marca) != '') AS marca,
                      array_agg(DISTINCT subfamilia)     FILTER (WHERE subfamilia IS NOT NULL AND trim(subfamilia) != '') AS subfamilia,
                      array_agg(DISTINCT nombre_cliente) FILTER (WHERE nombre_cliente IS NOT NULL AND trim(nombre_cliente) != '') AS cliente,
                      array_agg(DISTINCT descripcion)    FILTER (WHERE descripcion IS NOT NULL AND trim(descripcion) != '') AS descripcion_producto,
                      array_agg(DISTINCT tipo_venta)     FILTER (WHERE tipo_venta IS NOT NULL AND trim(tipo_venta) != '') AS tipo_venta,
                      array_agg(DISTINCT procedencia)    FILTER (WHERE procedencia IS NOT NULL AND trim(procedencia) != '') AS procedencia,
                      array_agg(DISTINCT cond_pago)      FILTER (WHERE cond_pago IS NOT NULL AND trim(cond_pago) != '') AS cond_pago,
                      array_agg(DISTINCT proveedor_por_defecto) FILTER (WHERE proveedor_por_defecto IS NOT NULL AND trim(proveedor_por_defecto) != '') AS distribuidor,
                      array_agg(DISTINCT sucursal_logica) FILTER (WHERE sucursal_logica IS NOT NULL) AS sucursal
                    FROM v_ventas
                    WHERE ano = %(ano_act)s {frag_suc} {frag_canal}""",
                params,
            )
            r = cur.fetchone()

    orden = {s: i for i, s in enumerate(ORDEN_SUCURSALES)}
    sucursal = sorted(r["sucursal"] or [], key=lambda s: orden.get(s, 99))
    if "SE" in sucursal and "CMD" in sucursal:
        sucursal.insert(sucursal.index("CMD") + 1, "SI")

    filtros_ok = {
        "vendedor":    sorted(r["vendedor"] or []),
        "familia":     sorted(r["familia"] or []),
        "marca":       sorted(r["marca"] or []),
        "subfamilia":  sorted(r["subfamilia"] or []),
        "cliente":     sorted(r["cliente"] or []),
        "descripcion_producto": sorted(r["descripcion_producto"] or []),
        "tipo_venta":  sorted(r["tipo_venta"] or []),
        "procedencia": sorted(r["procedencia"] or []),
        "cond_pago":   sorted(r["cond_pago"] or []),
        "distribuidor": sorted(r["distribuidor"] or []),
        "sucursal":    sucursal,
    }
    return {
        "categorias": {k: v[0] for k, v in CATEGORIAS_VTA.items()},
        "filtros":    filtros_ok,
    }


def _agregado_por_cat_y_mes(cur, col_grupo, corte_2026, frag_filtros, params):
    """Venta y margen 2026 agregados a la vez por categoria+mes, por
    categoria, por mes y en total -- en UNA consulta con GROUPING SETS.

    Las pantallas Vta Mes Mg Acum y Vta Mg Mensual pedian esos cuatro
    cortes con cuatro consultas separadas (mas un DISTINCT mes), todas
    escaneando exactamente el mismo conjunto de filas. Con la base en
    Oregon eso eran cinco idas y vueltas por pantalla; ahora es una.

    grouping(x) devuelve 1 cuando la columna viene en NULL porque esa
    fila es un subtotal, y 0 cuando el NULL es del propio dato -- sin
    eso no se puede distinguir el subtotal de una categoria sin valor.

    Devuelve (grp_mes, grp_total_rows, tot_mes, tot_vta, tot_mg):
      grp_mes        {(cat, mes): (vta, mg)}
      grp_total_rows [{cat, vta, mg}] ordenado por venta descendente
      tot_mes        {mes: (vta, mg)} -- tambien da los meses con datos
      tot_vta/tot_mg totales del periodo
    """
    cur.execute(
        f"""SELECT {col_grupo} AS cat, mes,
              grouping({col_grupo}) AS g_cat, grouping(mes) AS g_mes,
              coalesce(sum(total), 0) AS vta, coalesce(sum(utilidad_bruta), 0) AS mg
            FROM v_ventas
            WHERE ano = %(ano_act)s AND {corte_2026} {frag_filtros}
            GROUP BY GROUPING SETS (({col_grupo}, mes), ({col_grupo}), (mes), ())""",
        params,
    )
    grp_mes, grp_total_rows, tot_mes = {}, [], {}
    tot_vta = tot_mg = 0.0
    for row in cur.fetchall():
        vta, mg = float(row["vta"]), float(row["mg"])
        if not row["g_cat"] and not row["g_mes"]:
            if row["cat"] is not None:
                grp_mes[(row["cat"], row["mes"])] = (vta, mg)
        elif not row["g_cat"]:
            if row["cat"] is not None:
                grp_total_rows.append({"cat": row["cat"], "vta": vta, "mg": mg})
        elif not row["g_mes"]:
            tot_mes[row["mes"]] = (vta, mg)
        else:
            tot_vta, tot_mg = vta, mg

    grp_total_rows.sort(key=lambda r: -r["vta"])
    return grp_mes, grp_total_rows, tot_mes, tot_vta, tot_mg


def get_vta_acum_pg(filtros=None, fecha_corte=None):
    f = filtros or {}
    frag_filtros, params = _filtros_vta_sql(f)
    categoria = f.get("categoria", "marca")
    col_grupo = _col_grupo_pg(categoria)

    with db.conexion_pool() as conn:
        with conn.cursor() as cur:
            fecha_datos = _fecha_datos_pg(cur, fecha_corte)
            # Año actual = el de la fecha de datos (o de corte): con un corte en
            # 2025 la pantalla muestra 2025 contra 2024, y en enero 2027 pasa sola.
            ano_act = fecha_datos.year
            ano_ant = ano_act - 1
            params.update({"ano_act": ano_act, "ano_ant": ano_ant})
            mes_actual = fecha_datos.month
            dia_actual = fecha_datos.day
            mes_anterior = mes_actual - 1 if mes_actual > 1 else 12
            params.update({"mes_actual": mes_actual, "dia_actual": dia_actual, "mes_anterior": mes_anterior,
                           "dia_mes_ant": dia_corte_mes_anterior(fecha_datos)})

            inicio_ano    = date(ano_act, 1, 1)
            doy           = (fecha_datos - inicio_ano).days + 1
            meses_elapsed = doy * 12 / 365.0

            cur.execute(
                f"""SELECT
                      coalesce(sum(total) FILTER (
                          WHERE ano = %(ano_act)s AND (mes < %(mes_actual)s OR (mes = %(mes_actual)s AND dia <= %(dia_actual)s))
                      ), 0) AS v_ano_26,
                      coalesce(sum(total) FILTER (
                          WHERE ano = %(ano_ant)s AND (mes < %(mes_actual)s OR (mes = %(mes_actual)s AND dia <= %(dia_actual)s))
                      ), 0) AS v_ano_25,
                      coalesce(sum(total) FILTER (WHERE ano = %(ano_act)s AND mes = %(mes_actual)s AND dia <= %(dia_actual)s), 0) AS v_mes_26,
                      coalesce(sum(total) FILTER (WHERE ano = %(ano_ant)s AND mes = %(mes_actual)s AND dia <= %(dia_actual)s), 0) AS v_mes_25,
                      coalesce(sum(total) FILTER (WHERE ano = %(ano_act)s AND mes = %(mes_anterior)s AND dia <= %(dia_mes_ant)s), 0) AS v_mes_ant
                    FROM v_ventas
                    WHERE ano IN (%(ano_ant)s, %(ano_act)s) {frag_filtros}""",
                params,
            )
            r = cur.fetchone()
            v_ano_26  = float(r["v_ano_26"])
            v_ano_25  = float(r["v_ano_25"])
            v_mes_26  = float(r["v_mes_26"])
            v_mes_25  = float(r["v_mes_25"])
            v_mes_ant = float(r["v_mes_ant"])

            kpis = {
                "v_ano_actual":        round(v_ano_26, 0),
                "v_ano_anterior":      round(v_ano_25, 0),
                "var_ano":             var_pct(v_ano_26, v_ano_25),
                "v_mes_actual":        round(v_mes_26, 0),
                "v_mes_ant_ano":       round(v_mes_25, 0),
                "var_mes_ano":         var_pct(v_mes_26, v_mes_25),
                "v_mes_ant_mes":       round(v_mes_ant, 0),
                "var_mes_mes":         var_pct(v_mes_26, v_mes_ant),
                "fecha_datos":         fecha_datos.strftime("%d/%m/%Y"),
                "mes_nombre":          MESES.get(mes_actual, ""),
                "mes_anterior_nombre": MESES.get(mes_anterior, ""),
                "ano_actual":          ano_act,
                "ano_anterior":        ano_ant,
            }

            # Union de categorias presentes en 2025 O 2026 (n26 sirve para
            # solo LISTAR las que tienen dato en 2026, igual que
            # grp26.sort_values().index en la version pandas; los totales
            # de la fila "Total general" si suman TODAS, 2026-only o no --
            # igual que grp25_ytd.sum()/grp25_full.sum() en la version
            # original, que no estan acotados a las categorias de grp26).
            cur.execute(
                f"""SELECT {col_grupo} AS cat,
                      coalesce(sum(total) FILTER (
                          WHERE ano = %(ano_act)s AND (mes < %(mes_actual)s OR (mes = %(mes_actual)s AND dia <= %(dia_actual)s))
                      ), 0) AS vta,
                      coalesce(sum(total) FILTER (
                          WHERE ano = %(ano_ant)s AND (mes < %(mes_actual)s OR (mes = %(mes_actual)s AND dia <= %(dia_actual)s))
                      ), 0) AS vta25_ytd,
                      coalesce(sum(total) FILTER (WHERE ano = %(ano_ant)s), 0) AS vta25_full,
                      count(*) FILTER (WHERE ano = %(ano_act)s) AS n26
                    FROM v_ventas
                    WHERE ano IN (%(ano_ant)s, %(ano_act)s) AND {col_grupo} IS NOT NULL {frag_filtros}
                    GROUP BY {col_grupo}""",
                params,
            )
            filas_raw = cur.fetchall()

    total_26     = sum(float(fr["vta"])        for fr in filas_raw)
    v25_ytd_tot  = sum(float(fr["vta25_ytd"])  for fr in filas_raw)
    v25_full_tot = sum(float(fr["vta25_full"]) for fr in filas_raw)

    filas_data = sorted((fr for fr in filas_raw if fr["n26"] > 0), key=lambda fr: -float(fr["vta"]))

    filas = []
    for fr in filas_data:
        vta      = float(fr["vta"])
        vta25    = float(fr["vta25_ytd"])
        vta25_fy = float(fr["vta25_full"])
        prom   = round(vta   / meses_elapsed, 0) if meses_elapsed > 0 else 0
        prom25 = round(vta25 / meses_elapsed, 0) if meses_elapsed > 0 else 0
        proy   = round(vta   / meses_elapsed * 12, 0) if meses_elapsed > 0 else 0
        filas.append({
            "categoria":          str(fr["cat"]),
            "vta_acum":           round(vta,     0),
            "vta_acum_ant":       round(vta25,   0),
            "pct_crec":           var_pct(vta, vta25),
            "pct_mkt_share":      round(vta / total_26 * 100, 1) if total_26 > 0 else 0,
            "promedio_venta":     prom,
            "promedio_venta_ant": prom25,
            "proyeccion":         proy,
            "vta_cierre_ant":     round(vta25_fy, 0),
        })

    total = {
        "categoria":          "Total general",
        "vta_acum":           round(total_26,    0),
        "vta_acum_ant":       round(v25_ytd_tot, 0),
        "pct_crec":           var_pct(total_26, v25_ytd_tot),
        "pct_mkt_share":      100.0,
        "promedio_venta":     round(total_26    / meses_elapsed, 0) if meses_elapsed > 0 else 0,
        "promedio_venta_ant": round(v25_ytd_tot / meses_elapsed, 0) if meses_elapsed > 0 else 0,
        "proyeccion":         round(total_26    / meses_elapsed * 12, 0) if meses_elapsed > 0 else 0,
        "vta_cierre_ant":     round(v25_full_tot, 0),
    }

    return {
        "kpis":            kpis,
        "total":           total,
        "filas":           filas,
        "categoria":       categoria,
        "categoria_label": CATEGORIAS_VTA.get(categoria, ("Marca",))[0],
    }


def get_vta_mes_mg_acum_pg(filtros=None, fecha_corte=None):
    f = filtros or {}
    frag_filtros, params = _filtros_vta_sql(f)
    categoria = f.get("categoria", "marca")
    col_grupo = _col_grupo_pg(categoria)

    with db.conexion_pool() as conn:
        with conn.cursor() as cur:
            fecha_datos = _fecha_datos_pg(cur, fecha_corte)
            # Año actual = el de la fecha de datos (o de corte): con un corte en
            # 2025 la pantalla muestra 2025 contra 2024, y en enero 2027 pasa sola.
            ano_act = fecha_datos.year
            ano_ant = ano_act - 1
            params.update({"ano_act": ano_act, "ano_ant": ano_ant})
            mes_actual = fecha_datos.month
            dia_actual = fecha_datos.day
            mes_anterior = mes_actual - 1 if mes_actual > 1 else 12
            params.update({"mes_actual": mes_actual, "dia_actual": dia_actual, "mes_anterior": mes_anterior,
                           "dia_mes_ant": dia_corte_mes_anterior(fecha_datos)})
            # Reutilizado en cada "WHERE ano = 2026" de esta funcion --
            # todas son sumas YTD 2026, necesitan el mismo tope de dia
            # para respetar la fecha de corte elegida (ver _fecha_datos_pg).
            corte_2026 = "(mes < %(mes_actual)s OR (mes = %(mes_actual)s AND dia <= %(dia_actual)s))"

            cur.execute(
                f"""SELECT
                      coalesce(sum(total) FILTER (WHERE ano = %(ano_act)s AND {corte_2026}), 0) AS v_ano_26,
                      coalesce(sum(total) FILTER (
                          WHERE ano = %(ano_ant)s AND (mes < %(mes_actual)s OR (mes = %(mes_actual)s AND dia <= %(dia_actual)s))
                      ), 0) AS v_ano_25,
                      coalesce(sum(total) FILTER (WHERE ano = %(ano_act)s AND mes = %(mes_actual)s AND dia <= %(dia_actual)s), 0) AS v_mes_26,
                      coalesce(sum(total) FILTER (WHERE ano = %(ano_ant)s AND mes = %(mes_actual)s AND dia <= %(dia_actual)s), 0) AS v_mes_25,
                      coalesce(sum(total) FILTER (WHERE ano = %(ano_act)s AND mes = %(mes_anterior)s AND dia <= %(dia_mes_ant)s), 0) AS v_mes_ant
                    FROM v_ventas
                    WHERE ano IN (%(ano_ant)s, %(ano_act)s) {frag_filtros}""",
                params,
            )
            r = cur.fetchone()
            v_ano_26  = float(r["v_ano_26"])
            v_ano_25  = float(r["v_ano_25"])
            v_mes_26  = float(r["v_mes_26"])
            v_mes_25  = float(r["v_mes_25"])
            v_mes_ant = float(r["v_mes_ant"])

            kpis = {
                "v_ano_actual":        round(v_ano_26, 0),
                "v_ano_anterior":      round(v_ano_25, 0),
                "var_ano":             var_pct(v_ano_26, v_ano_25),
                "v_mes_actual":        round(v_mes_26, 0),
                "v_mes_ant_ano":       round(v_mes_25, 0),
                "var_mes_ano":         var_pct(v_mes_26, v_mes_25),
                "v_mes_ant_mes":       round(v_mes_ant, 0),
                "var_mes_mes":         var_pct(v_mes_26, v_mes_ant),
                "fecha_datos":         fecha_datos.strftime("%d/%m/%Y"),
                "mes_nombre":          MESES.get(mes_actual, ""),
                "mes_anterior_nombre": MESES.get(mes_anterior, ""),
                "ano_actual":          ano_act,
                "ano_anterior":        ano_ant,
            }

            grp_cat_mes, grp_total_rows, tot_mes, tot_vta, tot_mg = _agregado_por_cat_y_mes(
                cur, col_grupo, corte_2026, frag_filtros, params
            )
            meses_con_datos = sorted(tot_mes)
            nombres_meses = [MESES.get(m, str(m)) for m in meses_con_datos]
            total_por_mes = {m: round(v, 0) for m, (v, _) in tot_mes.items()}
            grp_mes = {k: v for k, (v, _) in grp_cat_mes.items()}

    filas_mensual = []
    for row in grp_total_rows:
        cat = row["cat"]
        fila = {"categoria": str(cat)}
        for m in meses_con_datos:
            fila[f"m{m}"] = round(grp_mes.get((cat, m), 0.0), 0)
        filas_mensual.append(fila)

    total_mensual = {"categoria": "Total general"}
    for m in meses_con_datos:
        total_mensual[f"m{m}"] = total_por_mes.get(m, 0.0)

    filas_acum = []
    for row in grp_total_rows:
        vta = float(row["vta"])
        mg  = float(row["mg"])
        pct = round(mg / vta * 100, 1) if vta else 0.0
        filas_acum.append({"categoria": str(row["cat"]), "vta_acum": round(vta, 0), "mg_acum": round(mg, 0), "pct_mg": pct})

    total_acum = {
        "categoria": "Total general",
        "vta_acum":  round(tot_vta, 0),
        "mg_acum":   round(tot_mg,  0),
        "pct_mg":    round(tot_mg / tot_vta * 100, 1) if tot_vta else 0.0,
    }

    return {
        "kpis":            kpis,
        "meses":           meses_con_datos,
        "nombres_meses":   nombres_meses,
        "total_mensual":   total_mensual,
        "filas_mensual":   filas_mensual,
        "total_acum":      total_acum,
        "filas_acum":      filas_acum,
        "categoria_label": CATEGORIAS_VTA.get(categoria, ("Marca",))[0],
    }


def get_vta_mg_mensual_pg(filtros=None, fecha_corte=None):
    f = filtros or {}
    frag_filtros, params = _filtros_vta_sql(f)
    categoria = f.get("categoria", "marca")
    col_grupo = _col_grupo_pg(categoria)

    with db.conexion_pool() as conn:
        with conn.cursor() as cur:
            fecha_datos = _fecha_datos_pg(cur, fecha_corte)
            # Año actual = el de la fecha de datos (o de corte): con un corte en
            # 2025 la pantalla muestra 2025 contra 2024, y en enero 2027 pasa sola.
            ano_act = fecha_datos.year
            ano_ant = ano_act - 1
            params.update({"ano_act": ano_act, "ano_ant": ano_ant})
            mes_actual = fecha_datos.month
            dia_actual = fecha_datos.day
            mes_anterior = mes_actual - 1 if mes_actual > 1 else 12
            params.update({"mes_actual": mes_actual, "dia_actual": dia_actual, "mes_anterior": mes_anterior,
                           "dia_mes_ant": dia_corte_mes_anterior(fecha_datos)})
            corte_2026 = "(mes < %(mes_actual)s OR (mes = %(mes_actual)s AND dia <= %(dia_actual)s))"

            cur.execute(
                f"""SELECT
                      coalesce(sum(total) FILTER (WHERE ano = %(ano_act)s AND {corte_2026}), 0) AS v_ano_26,
                      coalesce(sum(total) FILTER (
                          WHERE ano = %(ano_ant)s AND (mes < %(mes_actual)s OR (mes = %(mes_actual)s AND dia <= %(dia_actual)s))
                      ), 0) AS v_ano_25,
                      coalesce(sum(total) FILTER (WHERE ano = %(ano_act)s AND mes = %(mes_actual)s AND dia <= %(dia_actual)s), 0) AS v_mes_26,
                      coalesce(sum(total) FILTER (WHERE ano = %(ano_ant)s AND mes = %(mes_actual)s AND dia <= %(dia_actual)s), 0) AS v_mes_25,
                      coalesce(sum(total) FILTER (WHERE ano = %(ano_act)s AND mes = %(mes_anterior)s AND dia <= %(dia_mes_ant)s), 0) AS v_mes_ant
                    FROM v_ventas
                    WHERE ano IN (%(ano_ant)s, %(ano_act)s) {frag_filtros}""",
                params,
            )
            r = cur.fetchone()
            v_ano_26  = float(r["v_ano_26"])
            v_ano_25  = float(r["v_ano_25"])
            v_mes_26  = float(r["v_mes_26"])
            v_mes_25  = float(r["v_mes_25"])
            v_mes_ant = float(r["v_mes_ant"])

            kpis = {
                "v_ano_actual":        round(v_ano_26, 0),
                "v_ano_anterior":      round(v_ano_25, 0),
                "var_ano":             var_pct(v_ano_26, v_ano_25),
                "v_mes_actual":        round(v_mes_26, 0),
                "v_mes_ant_ano":       round(v_mes_25, 0),
                "var_mes_ano":         var_pct(v_mes_26, v_mes_25),
                "v_mes_ant_mes":       round(v_mes_ant, 0),
                "var_mes_mes":         var_pct(v_mes_26, v_mes_ant),
                "fecha_datos":         fecha_datos.strftime("%d/%m/%Y"),
                "mes_nombre":          MESES.get(mes_actual, ""),
                "mes_anterior_nombre": MESES.get(mes_anterior, ""),
                "ano_actual":          ano_act,
                "ano_anterior":        ano_ant,
            }

            grp_mes, grp_total_rows, tot_mes, tot_vta, tot_mg = _agregado_por_cat_y_mes(
                cur, col_grupo, corte_2026, frag_filtros, params
            )
            meses_con_datos = sorted(tot_mes)
            nombres_meses = [MESES.get(m, str(m)) for m in meses_con_datos]

    filas_mensual = []
    for row in grp_total_rows:
        cat = row["cat"]
        fila = {"categoria": str(cat)}
        for m in meses_con_datos:
            v, g = grp_mes.get((cat, m), (0.0, 0.0))
            fila[f"vta_{m}"] = round(v, 0)
            fila[f"mg_{m}"]  = round(g, 0)
            fila[f"pct_{m}"] = round(g / v * 100, 1) if v else 0.0
        filas_mensual.append(fila)

    total_mensual = {"categoria": "Total general"}
    for m in meses_con_datos:
        v, g = tot_mes.get(m, (0.0, 0.0))
        total_mensual[f"vta_{m}"] = round(v, 0)
        total_mensual[f"mg_{m}"]  = round(g, 0)
        total_mensual[f"pct_{m}"] = round(g / v * 100, 1) if v else 0.0

    total_acum = {
        "categoria": "Total general",
        "vta_acum":  round(tot_vta, 0),
        "mg_acum":   round(tot_mg,  0),
        "pct_mg":    round(tot_mg / tot_vta * 100, 1) if tot_vta else 0.0,
    }

    filas_acum = []
    for row in grp_total_rows:
        v = float(row["vta"])
        g = float(row["mg"])
        filas_acum.append({
            "categoria": str(row["cat"]),
            "vta_acum":  round(v, 0),
            "mg_acum":   round(g, 0),
            "pct_mg":    round(g / v * 100, 1) if v else 0.0,
        })

    return {
        "kpis":            kpis,
        "meses":           meses_con_datos,
        "nombres_meses":   nombres_meses,
        "total_mensual":   total_mensual,
        "filas_mensual":   filas_mensual,
        "total_acum":      total_acum,
        "filas_acum":      filas_acum,
        "categoria_label": CATEGORIAS_VTA.get(categoria, ("Marca",))[0],
    }


def get_vta_mg_pg(filtros=None, fecha_corte=None):
    """Equivalente Postgres de get_vta_mg() en data_loader.py."""
    f = filtros or {}
    frag_filtros, params = _filtros_vta_sql(f)
    categoria = f.get("categoria", "marca")
    col_grupo = _col_grupo_pg(categoria)

    with db.conexion_pool() as conn:
        with conn.cursor() as cur:
            fecha_datos = _fecha_datos_pg(cur, fecha_corte)
            # Año actual = el de la fecha de datos (o de corte): con un corte en
            # 2025 la pantalla muestra 2025 contra 2024, y en enero 2027 pasa sola.
            ano_act = fecha_datos.year
            ano_ant = ano_act - 1
            params.update({"ano_act": ano_act, "ano_ant": ano_ant})
            mes_actual = fecha_datos.month
            dia_actual = fecha_datos.day
            mes_anterior = mes_actual - 1 if mes_actual > 1 else 12
            params.update({"mes_actual": mes_actual, "dia_actual": dia_actual, "mes_anterior": mes_anterior,
                           "dia_mes_ant": dia_corte_mes_anterior(fecha_datos)})
            corte_2026 = "(mes < %(mes_actual)s OR (mes = %(mes_actual)s AND dia <= %(dia_actual)s))"

            inicio_ano    = date(ano_act, 1, 1)
            doy           = (fecha_datos - inicio_ano).days + 1
            meses_elapsed = doy * 12 / 365.0

            cur.execute(
                f"""SELECT
                      coalesce(sum(total) FILTER (WHERE ano = %(ano_act)s AND {corte_2026}), 0) AS v_ano_26,
                      coalesce(sum(total) FILTER (
                          WHERE ano = %(ano_ant)s AND (mes < %(mes_actual)s OR (mes = %(mes_actual)s AND dia <= %(dia_actual)s))
                      ), 0) AS v_ano_25,
                      coalesce(sum(total) FILTER (WHERE ano = %(ano_act)s AND mes = %(mes_actual)s AND dia <= %(dia_actual)s), 0) AS v_mes_26,
                      coalesce(sum(total) FILTER (WHERE ano = %(ano_ant)s AND mes = %(mes_actual)s AND dia <= %(dia_actual)s), 0) AS v_mes_25,
                      coalesce(sum(total) FILTER (WHERE ano = %(ano_act)s AND mes = %(mes_anterior)s AND dia <= %(dia_mes_ant)s), 0) AS v_mes_ant
                    FROM v_ventas
                    WHERE ano IN (%(ano_ant)s, %(ano_act)s) {frag_filtros}""",
                params,
            )
            r = cur.fetchone()
            v_ano_26  = float(r["v_ano_26"])
            v_ano_25  = float(r["v_ano_25"])
            v_mes_26  = float(r["v_mes_26"])
            v_mes_25  = float(r["v_mes_25"])
            v_mes_ant = float(r["v_mes_ant"])

            kpis = {
                "v_ano_actual":        round(v_ano_26, 0),
                "v_ano_anterior":      round(v_ano_25, 0),
                "var_ano":             var_pct(v_ano_26, v_ano_25),
                "v_mes_actual":        round(v_mes_26, 0),
                "v_mes_ant_ano":       round(v_mes_25, 0),
                "var_mes_ano":         var_pct(v_mes_26, v_mes_25),
                "v_mes_ant_mes":       round(v_mes_ant, 0),
                "var_mes_mes":         var_pct(v_mes_26, v_mes_ant),
                "fecha_datos":         fecha_datos.strftime("%d/%m/%Y"),
                "mes_nombre":          MESES.get(mes_actual, ""),
                "mes_anterior_nombre": MESES.get(mes_anterior, ""),
                "ano_actual":          ano_act,
                "ano_anterior":        ano_ant,
            }

            cur.execute(
                f"""SELECT {col_grupo} AS cat,
                      coalesce(sum(total) FILTER (WHERE ano = %(ano_act)s AND {corte_2026}), 0) AS vta,
                      coalesce(sum(total) FILTER (
                          WHERE ano = %(ano_ant)s AND (mes < %(mes_actual)s OR (mes = %(mes_actual)s AND dia <= %(dia_actual)s))
                      ), 0) AS vta25_ytd,
                      coalesce(sum(utilidad_bruta) FILTER (WHERE ano = %(ano_act)s AND {corte_2026}), 0) AS mg,
                      coalesce(sum(utilidad_bruta) FILTER (
                          WHERE ano = %(ano_ant)s AND (mes < %(mes_actual)s OR (mes = %(mes_actual)s AND dia <= %(dia_actual)s))
                      ), 0) AS mg25_ytd,
                      coalesce(sum(total) FILTER (WHERE ano = %(ano_act)s AND mes = %(mes_actual)s AND dia <= %(dia_actual)s), 0) AS vta_mes,
                      coalesce(sum(total) FILTER (WHERE ano = %(ano_ant)s AND mes = %(mes_actual)s AND dia <= %(dia_actual)s), 0) AS vta_mes_ant,
                      coalesce(sum(utilidad_bruta) FILTER (WHERE ano = %(ano_act)s AND mes = %(mes_actual)s AND dia <= %(dia_actual)s), 0) AS mg_mes,
                      count(*) FILTER (WHERE ano = %(ano_act)s) AS n26
                    FROM v_ventas
                    WHERE ano IN (%(ano_ant)s, %(ano_act)s) AND {col_grupo} IS NOT NULL {frag_filtros}
                    GROUP BY {col_grupo}""",
                params,
            )
            filas_raw = cur.fetchall()

    total_26        = sum(float(fr["vta"])         for fr in filas_raw)
    vta_acum_ant_tot = sum(float(fr["vta25_ytd"])  for fr in filas_raw)
    mg_acum_tot      = sum(float(fr["mg"])         for fr in filas_raw)
    mg_acum_ant_tot  = sum(float(fr["mg25_ytd"])   for fr in filas_raw)
    mg_mes_tot       = sum(float(fr["mg_mes"])     for fr in filas_raw)

    def _fila(cat, vta, vta_ant, mg, mg_ant, v_mes, v_mes_ant, m_mes):
        prom        = round(vta    / meses_elapsed, 0) if meses_elapsed > 0 else 0
        prom_ant    = round(vta_ant/ meses_elapsed, 0) if meses_elapsed > 0 else 0
        mg_prom     = round(mg     / meses_elapsed, 0) if meses_elapsed > 0 else 0
        mg_prom_ant = round(mg_ant / meses_elapsed, 0) if meses_elapsed > 0 else 0
        return {
            "categoria":     str(cat),
            "vta_mes":       round(v_mes, 0),
            "vta_mes_ant":   round(v_mes_ant, 0),
            "vta_acum":      round(vta, 0),
            "vta_acum_ant":  round(vta_ant, 0),
            "pct_crec":      var_pct(vta, vta_ant),
            "pct_mkt_share": round(vta / total_26 * 100, 1) if total_26 > 0 else 0,
            "pct_mg_acum":   round(mg / vta * 100, 1) if vta else 0.0,
            "vta_prom":      prom,
            "vta_prom_ant":  prom_ant,
            "mg_mes":        round(m_mes, 0),
            "pct_mg":        round(m_mes / v_mes * 100, 1) if v_mes else 0.0,
            "mg_acum":       round(mg, 0),
            "mg_prom":       mg_prom,
            "mg_prom_ant":   mg_prom_ant,
            "pct_crec_mg":   var_pct(mg, mg_ant),
        }

    filas_data = sorted((fr for fr in filas_raw if fr["n26"] > 0), key=lambda fr: -float(fr["vta"]))
    filas = [
        _fila(
            fr["cat"], float(fr["vta"]), float(fr["vta25_ytd"]),
            float(fr["mg"]), float(fr["mg25_ytd"]),
            float(fr["vta_mes"]), float(fr["vta_mes_ant"]), float(fr["mg_mes"]),
        )
        for fr in filas_data
    ]

    total = _fila(
        "Total general", total_26, vta_acum_ant_tot,
        mg_acum_tot, mg_acum_ant_tot,
        v_mes_26, v_mes_25, mg_mes_tot,
    )
    total["pct_mkt_share"] = 100.0

    return {
        "kpis":            kpis,
        "total":           total,
        "filas":           filas,
        "categoria":       categoria,
        "categoria_label": CATEGORIAS_VTA.get(categoria, ("Marca",))[0],
    }


# ══════════════════════════════════════════════════════
#  Margen ajustado al reporte "Margen por vendedor" del ERP (migracion 015)
# ══════════════════════════════════════════════════════
def leer_margen_erp_excel(ruta):
    """Lee el reporte del ERP: una fila por vendedor, columna 'Total anual'
    y despues tres columnas por mes desde enero (Importe de Ventas,
    Ganancia bruta, % de ganancia bruta). Devuelve [(mes, vendedor,
    venta, ganancia)], solo los meses con dato."""
    import io as _io
    import openpyxl
    # Se lee desde memoria: openpyxl en modo read_only deja el archivo
    # abierto, y en Windows eso impide borrar el temporal si hay un error.
    with open(ruta, "rb") as fh:
        ws = openpyxl.load_workbook(_io.BytesIO(fh.read()), data_only=True, read_only=True).worksheets[0]
    encabezado = next(ws.iter_rows(min_row=1, max_row=1, values_only=True), ())
    textos = [str(c or "").strip().lower() for c in encabezado]
    # Primera fila del reporte: "Nombre de empleado del departamento de
    # ventas", "Total anual", y por mes "Importe de Ventas", "Ganancia
    # bruta", "% de ganancia bruta".
    if len(textos) < 4 or "total" not in textos[1] or "importe" not in textos[2] or "ganancia" not in textos[3]:
        raise ValueError("No es el reporte \"Margen por vendedor\" del ERP: la primera fila debe traer "
                         "el nombre del vendedor, 'Total anual' y luego 'Importe de Ventas', "
                         "'Ganancia bruta' y '% de ganancia bruta' por mes.")
    filas = []
    for row in ws.iter_rows(min_row=2, values_only=True):
        if not row or not row[0] or not str(row[0]).strip():
            continue
        for m in range(12):
            i = 2 + 3 * m
            if i + 1 >= len(row):
                break
            venta, ganancia = row[i], row[i + 1]
            if venta is None and ganancia is None:
                continue
            filas.append((m + 1, str(row[0]).strip(), float(venta or 0), float(ganancia or 0)))
    return filas


def cargar_margen_erp_pg(filas, ano, cargado_por="admin"):
    """Reemplaza el reporte del ERP de ese año en margen_erp y recalcula
    los factores. Un solo commit: son unos cientos de filas."""
    with db.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM margen_erp WHERE ano = %s", (ano,))
            cur.executemany(
                """INSERT INTO margen_erp (ano, mes, vendedor, venta, ganancia, cargado_por)
                   VALUES (%s, %s, %s, %s, %s, %s)""",
                [(ano, mes, vend, venta, gan, cargado_por) for mes, vend, venta, gan in filas],
            )
        conn.commit()
    return recalcular_ajuste_margen_erp_pg(ano)


def _corte_reporte_erp(cur, ano):
    """Ultimo dia que cubre el reporte de margen del ERP. El reporte no trae
    fechas: si se descarga en la manana llega hasta ayer, si se descarga en
    la tarde trae tambien el dia de hoy (caso real 2026-11-05: el ajuste
    sumo dos veces la venta del dia de la carga, +$21 MM). Se elige entre el
    dia anterior a la carga y el dia de la carga, el que deja la venta de
    Musa360 de ese mes mas cerca del total del ERP. Por eso hay que volver a
    calcularlo cada vez que entra venta (ver sincronizar_ventas_pg)."""
    cur.execute(
        """SELECT (max(cargado_en) AT TIME ZONE 'America/Santiago')::date AS d
             FROM margen_erp WHERE ano = %s""",
        (ano,),
    )
    carga = cur.fetchone()["d"]
    if carga is None:
        return None
    hasta = carga - timedelta(days=1)
    if carga.year != ano:
        return hasta
    cur.execute("SELECT sum(venta) AS v FROM margen_erp WHERE ano = %s AND mes = %s", (ano, carga.month))
    erp_mes = cur.fetchone()["v"]
    if erp_mes is None:
        return hasta
    cur.execute(
        """SELECT coalesce(sum(total) FILTER (WHERE fecha_conta <= %(ayer)s), 0) AS ayer,
                  coalesce(sum(total) FILTER (WHERE fecha_conta <= %(hoy)s), 0) AS hoy
             FROM ventas WHERE ano = %(ano)s AND mes = %(mes)s""",
        {"ayer": hasta, "hoy": carga, "ano": ano, "mes": carga.month},
    )
    m = cur.fetchone()
    if abs(float(erp_mes) - float(m["hoy"])) < abs(float(erp_mes) - float(m["ayer"])):
        return carga
    return hasta


def recalcular_ajuste_margen_erp_pg(ano):
    """Factor de costo por vendedor y mes para que el margen de Musa360
    quede en el % de margen del ERP (ver migracion 015):
        factor = venta_musa * (1 - ganancia_erp / venta_erp) / costo_musa
    Solo donde la venta y el costo de Musa360 y la venta del ERP son
    positivos; el resto queda sin fila (factor 1). Hay que volver a
    correrlo si se recarga la venta de un mes que ya tiene reporte."""
    with db.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM ajuste_costo_erp WHERE ano = %s", (ano,))
            cur.execute(
                """INSERT INTO ajuste_costo_erp (ano, mes, vendedor, factor)
                   SELECT v.ano, v.mes, v.vendedor,
                          sum(v.total) * (1 - e.ganancia / e.venta) / sum(v.costo_total)
                     FROM ventas v
                     JOIN margen_erp e ON e.ano = v.ano AND e.mes = v.mes AND e.vendedor = trim(v.vendedor)
                    WHERE v.ano = %(ano)s AND e.venta > 0
                    GROUP BY v.ano, v.mes, v.vendedor, e.ganancia, e.venta
                   HAVING sum(v.total) > 0 AND sum(v.costo_total) > 0""",
                {"ano": ano},
            )
            n = cur.rowcount
            cur.execute("SELECT min(factor) mn, max(factor) mx FROM ajuste_costo_erp WHERE ano = %s", (ano,))
            r = cur.fetchone()
            # Migracion 023: lo que aun difiere del ERP (venta, y el margen que
            # arrastra esa venta) va como una linea "AJUSTE ERP" por vendedor y
            # mes, para que Musa360 muestre la venta y el margen del ERP. El mes
            # del reporte se compara solo hasta el ultimo dia que trae el
            # reporte: lo que se suba despues suma normal.
            hasta = _corte_reporte_erp(cur, ano)
            cur.execute("DELETE FROM ajuste_venta_erp WHERE ano = %s", (ano,))
            cur.execute(
                """WITH corte AS (SELECT %(hasta)s::date AS hasta),
                   mu AS (
                       SELECT v.mes, trim(v.vendedor) AS vt, max(v.vendedor) AS vendedor,
                              sum(v.total) AS venta,
                              sum(v.total - v.costo_total * coalesce(a.factor, 1)) AS ganancia,
                              mode() WITHIN GROUP (ORDER BY v.sucursal) AS sucursal
                         FROM ventas v
                         CROSS JOIN corte
                         LEFT JOIN ajuste_costo_erp a ON a.ano = v.ano AND a.mes = v.mes AND a.vendedor = v.vendedor
                        WHERE v.ano = %(ano)s AND v.fecha_conta <= corte.hasta AND v.vendedor IS NOT NULL
                        GROUP BY v.mes, trim(v.vendedor)),
                   er AS (SELECT mes, vendedor AS vt, venta, ganancia FROM margen_erp WHERE ano = %(ano)s),
                   dif AS (
                       SELECT coalesce(er.mes, mu.mes) AS mes, coalesce(mu.vendedor, er.vt) AS vendedor,
                              coalesce(mu.sucursal, 'SI-STK') AS sucursal,
                              coalesce(er.venta, 0) - coalesce(mu.venta, 0) AS venta,
                              coalesce(er.ganancia, 0) - coalesce(mu.ganancia, 0) AS ganancia
                         FROM er FULL JOIN mu ON mu.mes = er.mes AND mu.vt = er.vt
                        WHERE coalesce(er.mes, mu.mes) IN (SELECT DISTINCT mes FROM margen_erp WHERE ano = %(ano)s))
                   INSERT INTO ajuste_venta_erp (ano, mes, vendedor, fecha, sucursal, venta, ganancia)
                   SELECT %(ano)s, dif.mes, dif.vendedor,
                          least((make_date(%(ano)s, dif.mes, 1) + interval '1 month - 1 day')::date, corte.hasta),
                          dif.sucursal, dif.venta, dif.ganancia
                     FROM dif CROSS JOIN corte
                    WHERE abs(dif.venta) >= 1 OR abs(dif.ganancia) >= 1""",
                {"ano": ano, "hasta": hasta},
            )
            n_ajuste = cur.rowcount
        conn.commit()
    return {"ajustados": n, "factor_min": float(r["mn"] or 1), "factor_max": float(r["mx"] or 1),
            "ajustes_venta": n_ajuste}


def estado_margen_erp_pg(ano):
    """Para la pantalla "Margen ERP": cuando se cargo el reporte de ese año,
    quien lo cargo, y por mes la venta y el margen del ERP contra la venta
    y el margen (ya ajustado) de Musa360."""
    with db.conexion_pool() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT max(cargado_en) AS cargado_en, max(cargado_por) AS cargado_por,
                          count(*) AS filas, count(DISTINCT vendedor) AS vendedores
                     FROM margen_erp WHERE ano = %s""",
                (ano,),
            )
            carga = cur.fetchone()
            cur.execute("SELECT count(*) AS n FROM ajuste_costo_erp WHERE ano = %s", (ano,))
            ajustados = cur.fetchone()["n"]
            cur.execute(
                """SELECT mes, sum(venta) AS venta, sum(ganancia) AS ganancia
                     FROM margen_erp WHERE ano = %s GROUP BY mes""",
                (ano,),
            )
            erp = {r["mes"]: r for r in cur.fetchall()}
            cur.execute(
                """SELECT mes, sum(total) AS venta, sum(utilidad_bruta) AS margen
                     FROM v_ventas WHERE ano = %s GROUP BY mes""",
                (ano,),
            )
            musa = {r["mes"]: r for r in cur.fetchall()}

    meses = []
    for mes in sorted(set(erp) | set(musa)):
        e, m = erp.get(mes), musa.get(mes)
        ev = float(e["venta"]) if e else None
        eg = float(e["ganancia"]) if e else None
        mv = float(m["venta"]) if m else 0.0
        mg = float(m["margen"]) if m else 0.0
        meses.append({
            "mes": mes,
            "mes_nombre": MESES.get(mes, str(mes)),
            "venta_erp": round(ev, 0) if e else None,
            "margen_erp": round(eg, 0) if e else None,
            "pct_erp": round(eg / ev * 100, 2) if e and ev else None,
            "venta_musa": round(mv, 0),
            "margen_musa": round(mg, 0),
            "pct_musa": round(mg / mv * 100, 2) if mv else None,
            "ajustado": e is not None,
        })
    return {
        "ano": ano,
        "cargado_en": carga["cargado_en"].isoformat() if carga["cargado_en"] else None,
        "cargado_por": carga["cargado_por"],
        "filas": carga["filas"],
        "vendedores": carga["vendedores"],
        "ajustados": ajustados,
        "meses": meses,
    }


def asignar_vendedor_home(vendedor, sucursal, vigente_desde=None, updated_by="admin"):
    """Asigna o cambia la sucursal 'home' de un vendedor en vendedor_home.
    Como sucursal_logica/vendedor_rpt se calculan al consultar (ver
    v_ventas, migrations/003_vendedor_home.sql), esto reacomoda TODA la
    historia de venta del vendedor al instante -- no hace falta
    resincronizar ni una fila de ventas.

    vigente_desde (opcional): fecha desde la cual aplica esta sucursal
    -- uso para traspasos (alguien que vendia por la bodega compartida
    SI-STK sin sucursal propia y luego empezo a vender por el codigo
    propio de otra sucursal); antes de esa fecha, sus ventas por SI-STK
    caen al default en vez de reatribuirse a el."""
    db.execute(
        """INSERT INTO vendedor_home (vendedor, sucursal, vigente_desde, updated_by)
           VALUES (%(vendedor)s, %(sucursal)s, %(desde)s, %(by)s)
           ON CONFLICT (vendedor) DO UPDATE SET
             sucursal = excluded.sucursal,
             vigente_desde = excluded.vigente_desde,
             updated_at = now(),
             updated_by = excluded.updated_by""",
        {"vendedor": vendedor, "sucursal": sucursal, "desde": vigente_desde, "by": updated_by},
    )


def quitar_vendedor_home(vendedor):
    """Saca a un vendedor de vendedor_home -- toda su venta (pasada y
    futura, si sigue apareciendo con ese nombre en el SAP) cae en
    'OTROS' via v_ventas. Mismo efecto que un vendedor que dejo la
    empresa (ver CLAUDE.md, casos EMA SEPULVEDA TUREN / IGOR MOYA)."""
    db.execute("DELETE FROM vendedor_home WHERE vendedor = %s", (vendedor,))


def reemplazar_vendedor(nombre_viejo, nombre_nuevo, sucursal, vigente_desde=None, updated_by="admin"):
    """Reemplazo de personal en el mismo puesto (ej. alguien deja la
    empresa y otra persona toma su cartera): nombre_viejo deja de tener
    sucursal home (su historia cae en 'OTROS' automaticamente),
    nombre_nuevo se asigna como home de `sucursal`, y las metas/NE x
    Facturar que tenia asignadas nombre_viejo pasan a nombre_nuevo
    (mismo puesto, mismo objetivo/negocio pendiente). No toca ninguna
    fila de ventas.

    Paso manual aparte (no automatizado aqui, es un archivo local, no
    Postgres): correr generar_plantilla_ne.py despues de actualizar
    data_loader.VEND_HOME si se quiere que la PLANTILLA de
    NE_x_Facturar.xlsx (la que edita el gerente comercial) tambien
    muestre el nombre nuevo en vez de solo la fila ya renombrada en
    Postgres."""
    quitar_vendedor_home(nombre_viejo)
    asignar_vendedor_home(nombre_nuevo, sucursal, vigente_desde, updated_by)
    db.execute("UPDATE metas SET vendedor = %s WHERE vendedor = %s", (nombre_nuevo, nombre_viejo))
    db.execute("UPDATE ne_x_facturar SET vendedor = %s, updated_at = now() WHERE vendedor = %s", (nombre_nuevo, nombre_viejo))


def _roster_por_sucursal(cur):
    """(sucursal -> [vendedores]) desde vendedor_home, ordenado por
    ORDEN_SUCURSALES y alfabetico dentro de cada sucursal. Fuente unica
    del roster para las tablas web de NE/Metas -- un vendedor nuevo
    (agregado via asignar_vendedor_home) aparece solo, sin regenerar
    nada a mano."""
    cur.execute("SELECT vendedor, sucursal FROM vendedor_home")
    por_suc = {}
    for f in cur.fetchall():
        por_suc.setdefault(f["sucursal"], []).append(f["vendedor"])
    orden_suc = {s: i for i, s in enumerate(ORDEN_SUCURSALES)}
    return {suc: sorted(vends) for suc, vends in sorted(por_suc.items(), key=lambda kv: orden_suc.get(kv[0], 99))}


def get_ne_x_facturar_pg(filtro_sucursal=None):
    """Roster completo (vendedor_home + una fila 'OTROS' por sucursal,
    igual que generar_plantilla_ne.py) con el monto NE actual -- 0 si
    nunca se cargo nada para ese vendedor.

    filtro_sucursal (Jefe de Sucursal, ej. German=MT) reduce el roster
    a solo esa sucursal -- cada Jefe carga sus propios NE, no ve ni
    puede tocar los de otra sucursal."""
    permitidas = None
    if filtro_sucursal:
        permitidas = set(filtro_sucursal) if isinstance(filtro_sucursal, (list, tuple, set)) else {filtro_sucursal}

    with db.conexion_pool() as conn:
        with conn.cursor() as cur:
            roster = _roster_por_sucursal(cur)
            cur.execute("SELECT sucursal, vendedor, monto_ne FROM ne_x_facturar")
            montos = {(f["sucursal"], f["vendedor"]): float(f["monto_ne"]) for f in cur.fetchall()}

    filas = []
    for suc, vendedores in roster.items():
        if permitidas is not None and suc not in permitidas:
            continue
        for vend in vendedores:
            filas.append({"sucursal": suc, "vendedor": vend, "monto_ne": montos.get((suc, vend), 0.0)})
        filas.append({"sucursal": suc, "vendedor": "OTROS", "monto_ne": montos.get((suc, "OTROS"), 0.0)})
    return filas


def guardar_ne_x_facturar_pg(filas, updated_by="admin", sucursales_permitidas=None):
    """filas: [{sucursal, vendedor, monto_ne}, ...] -- upsert completo.

    sucursales_permitidas (Jefe de Sucursal) descarta -- del lado del
    servidor, no solo en la pantalla -- cualquier fila que no sea de
    su propia sucursal, aunque llegue en el request."""
    if sucursales_permitidas is not None:
        permitidas = set(sucursales_permitidas) if isinstance(sucursales_permitidas, (list, tuple, set)) else {sucursales_permitidas}
        filas = [f for f in filas if f["sucursal"] in permitidas]

    sql = """INSERT INTO ne_x_facturar (sucursal, vendedor, monto_ne, updated_by)
             VALUES (%(sucursal)s, %(vendedor)s, %(monto_ne)s, %(by)s)
             ON CONFLICT (sucursal, vendedor) DO UPDATE SET
               monto_ne = excluded.monto_ne, updated_at = now(), updated_by = excluded.updated_by"""
    params = [
        {"sucursal": f["sucursal"], "vendedor": f["vendedor"], "monto_ne": f["monto_ne"], "by": updated_by}
        for f in filas
    ]
    with db.get_connection() as conn:
        with conn.cursor() as cur:
            cur.executemany(sql, params)
        conn.commit()
    return len(filas)


def _norm_rut(codigo):
    """Normaliza un codigo de cliente para poder calzarlo aunque venga
    con distinto formato: saca el prefijo C, puntos, guiones y los ceros
    a la izquierda. Debe dar lo MISMO que la expresion equivalente de
    v_ventas (ver migrations/012) -- caso real que lo hace necesario:
    C9713599-1 en el Excel contra C09713599-1 en ventas."""
    s = str(codigo).strip().upper()
    if s.startswith("C"):
        s = s[1:]
    return s.replace(".", "").replace("-", "").lstrip("0")


def cargar_clientes_distribucion_pg(df, actualizado_por="admin"):
    """Reemplaza la lista de clientes de Distribucion con la del Excel
    (columnas "Codigo SN" / "Nombre SN" del export de SAP).

    Reemplazo completo y no upsert: el Excel es la lista maestra, asi
    que un cliente que el usuario saco de la planilla tiene que dejar de
    estar marcado. El DELETE y el INSERT van en la misma transaccion
    para no dejar la lista vacia si el insert falla.

    Devuelve cuantos quedaron y cuantos de esos tienen ventas cargadas
    -- los que no las tienen igual se guardan (son altas de SAP que
    todavia no compran; quedan marcadas solas cuando compren)."""
    col_cod = next((c for c in df.columns if "digo" in str(c).lower() or str(c).strip().lower() in ("codigo", "rut")), None)
    if col_cod is None:
        raise ValueError("El archivo no tiene una columna de codigo de cliente (se esperaba algo como 'Codigo SN').")
    col_nom = next((c for c in df.columns if "nombre" in str(c).lower()), None)

    vistos = {}
    for _, fila in df.iterrows():
        codigo = str(fila[col_cod]).strip()
        if not codigo or codigo.lower() == "nan":
            continue
        vistos[codigo] = {
            "codigo": codigo,
            "rut": _norm_rut(codigo),
            "nombre": str(fila[col_nom]).strip() if col_nom is not None and str(fila[col_nom]).lower() != "nan" else None,
            "by": actualizado_por,
        }
    filas = list(vistos.values())
    if not filas:
        raise ValueError("El archivo no trae ningun codigo de cliente valido.")

    with db.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM clientes_distribucion")
            cur.executemany(
                """INSERT INTO clientes_distribucion (codigo_cliente, rut_norm, nombre_cliente, actualizado_por)
                   VALUES (%(codigo)s, %(rut)s, %(nombre)s, %(by)s)""",
                filas,
            )
            # ventas.es_distribucion esta materializada (migracion 013:
            # calcularla al vuelo con el regexp del RUT costaba ~700 ms
            # en CADA consulta de CADA reporte comercial). El trigger la
            # mantiene para las filas nuevas, pero al cambiar la lista
            # maestra hay que recalcular lo ya cargado -- en la misma
            # transaccion que el reemplazo, para que la lista y la marca
            # nunca queden desfasadas.
            cur.execute(
                # OJO alias vx: sin el, codigo_cliente dentro del EXISTS se
                # resolvia como cd.codigo_cliente (clientes_distribucion
                # tiene esa columna) y la condicion era siempre verdadera
                # -> marcaba TODAS las ventas como distribucion (bug del
                # 20-10-2026, corregido 27-12-2026).
                """UPDATE ventas v
                      SET es_distribucion = nueva.marca
                     FROM (SELECT vx.id, exists (
                               SELECT 1 FROM clientes_distribucion cd
                                WHERE cd.rut_norm = ventas_rut_norm(vx.codigo_cliente)
                           ) AS marca FROM ventas vx) AS nueva
                    WHERE v.id = nueva.id AND v.es_distribucion IS DISTINCT FROM nueva.marca"""
            )
        conn.commit()

    with db.conexion_pool() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(DISTINCT codigo_cliente) AS n FROM v_ventas WHERE es_distribucion")
            con_ventas = cur.fetchone()["n"]

    return {"guardados": len(filas), "con_ventas": con_ventas, "sin_ventas": len(filas) - con_ventas}


def get_clientes_distribucion_pg():
    """Lista actual, con la marca de si ese cliente tiene ventas
    cargadas -- para que la pantalla muestre cuales estan 'durmiendo'."""
    with db.conexion_pool() as conn:
        with conn.cursor() as cur:
            # El calce va por RUT normalizado, igual que en v_ventas: si
            # se compara el codigo tal cual, un cliente cuyo codigo
            # difiere solo en el cero a la izquierda aparece como "sin
            # ventas" aunque si las tenga.
            cur.execute(
                """WITH con_ventas AS (
                       SELECT DISTINCT
                              ltrim(regexp_replace(upper(coalesce(codigo_cliente, '')), '^C|[.-]', '', 'g'), '0') AS rut_norm
                         FROM ventas
                   )
                   SELECT c.codigo_cliente, c.nombre_cliente, c.actualizado_en, c.actualizado_por,
                          (cv.rut_norm IS NOT NULL) AS tiene_ventas
                     FROM clientes_distribucion c
                     LEFT JOIN con_ventas cv ON cv.rut_norm = c.rut_norm
                    ORDER BY c.nombre_cliente NULLS LAST, c.codigo_cliente"""
            )
            filas = cur.fetchall()
    return [
        {
            "codigo_cliente": f["codigo_cliente"],
            "nombre_cliente": f["nombre_cliente"],
            "tiene_ventas":   f["tiene_ventas"],
            "actualizado_en": f["actualizado_en"].strftime("%d/%m/%Y %H:%M") if f["actualizado_en"] else None,
            "actualizado_por": f["actualizado_por"],
        }
        for f in filas
    ]


def get_metas_roster_pg(ano, mes):
    """Roster de vendedor_home (sin fila OTROS, igual que metas.xlsx
    hoy) con la meta guardada para (ano, mes) -- 0 si no hay nada
    cargado aun para ese mes."""
    with db.conexion_pool() as conn:
        with conn.cursor() as cur:
            roster = _roster_por_sucursal(cur)
            cur.execute("SELECT sucursal, vendedor, meta FROM metas WHERE ano = %s AND mes = %s", (ano, mes))
            metas_actual = {(f["sucursal"], f["vendedor"]): float(f["meta"]) for f in cur.fetchall()}

    filas = []
    for suc, vendedores in roster.items():
        for vend in vendedores:
            filas.append({"sucursal": suc, "vendedor": vend, "meta": metas_actual.get((suc, vend), 0.0)})
    return filas


def guardar_metas_pg(ano, mes, filas):
    """filas: [{sucursal, vendedor, meta}, ...] -- upsert completo para
    ese (ano, mes)."""
    sql = """INSERT INTO metas (ano, mes, sucursal, vendedor, meta)
             VALUES (%(ano)s, %(mes)s, %(sucursal)s, %(vendedor)s, %(meta)s)
             ON CONFLICT (ano, mes, sucursal, vendedor) DO UPDATE SET meta = excluded.meta"""
    params = [
        {"ano": ano, "mes": mes, "sucursal": f["sucursal"], "vendedor": f["vendedor"], "meta": f["meta"]}
        for f in filas
    ]
    with db.get_connection() as conn:
        with conn.cursor() as cur:
            cur.executemany(sql, params)
        conn.commit()


def get_roster_vendedor_home_pg():
    """Contenido actual de vendedor_home, ordenado por sucursal
    (ORDEN_SUCURSALES) y alfabetico -- para mostrar en la pantalla de
    gestion de vendedores."""
    with db.conexion_pool() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT vendedor, sucursal, vigente_desde FROM vendedor_home")
            filas = cur.fetchall()
    orden_suc = {s: i for i, s in enumerate(ORDEN_SUCURSALES)}
    filas = sorted(filas, key=lambda f: (orden_suc.get(f["sucursal"], 99), f["vendedor"]))
    return [
        {
            "vendedor": f["vendedor"],
            "sucursal": f["sucursal"],
            "vigente_desde": f["vigente_desde"].isoformat() if f["vigente_desde"] else None,
        }
        for f in filas
    ]


def get_vendedores_con_venta_pg():
    """Todo nombre de VENDEDOR (crudo, tal cual SAP) que aparece en
    ventas, con su venta total y filas -- para el buscador/autocomplete
    de la pantalla de gestion de vendedores. Un nombre elegido de aqui
    hace match exacto garantizado (evita errores de tipeo al mover/
    reemplazar a alguien); un nombre que NO aparece aqui es un
    vendedor nuevo sin ventas registradas todavia."""
    with db.conexion_pool() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT vendedor, sum(total) AS venta, count(*) AS n_filas
                    FROM ventas WHERE vendedor IS NOT NULL
                    GROUP BY vendedor ORDER BY vendedor"""
            )
            filas = cur.fetchall()
    return [
        {"vendedor": f["vendedor"], "venta": float(f["venta"]), "n_filas": f["n_filas"]}
        for f in filas
    ]


def estado_datos_pg(umbral_habiles=None):
    """Cuantos dias habiles lleva Comercial sin datos nuevos.

    POR QUE NO SIRVE LA FECHA DE CORTE: el corte avanza solo todos los
    dias -- el cron /api/cron/confirmar_fecha (y antes la tarea del PC)
    marca los dias sin ventas como "dato final" a proposito, para que
    las comparaciones no se queden congeladas. Asi que el corte avanza
    igual aunque no llegue un solo archivo, y como señal de atraso no
    sirve: nunca se dispararia.

    La señal real es max(fecha_conta) en ventas. Verificado contra la
    historia: de los 187 dias habiles transcurridos en 2026, CERO
    quedaron sin ninguna venta. Con 6 sucursales vendiendo, un dia
    habil sin filas significa que el archivo no se subio, no que no se
    vendio.

    umbral_habiles: a partir de cuantos dias habiles de atraso se avisa.
    Por defecto 2 (configurable con ALERTA_DIAS_HABILES), para tolerar
    el rezago normal de un dia entre que se cierra la venta y alguien
    exporta el archivo de SAP.
    """
    if umbral_habiles is None:
        try:
            umbral_habiles = int(os.environ.get("ALERTA_DIAS_HABILES", "2"))
        except ValueError:
            umbral_habiles = 2
    # Un umbral de 0 avisaria estando al dia, con un mensaje sin sentido
    # ("0 dias habiles sin datos"). El minimo util es 1.
    umbral_habiles = max(int(umbral_habiles), 1)

    hoy = _hoy_chile()
    with db.conexion_pool() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT max(fecha_conta) AS f FROM ventas")
            ultima = cur.fetchone()["f"]
            if ultima is None:
                return {"ok": False, "alerta": True, "atraso_habiles": None,
                        "ultima_venta": None,
                        "mensaje": "No hay ninguna venta cargada en la base."}

            # El calendario de feriados esta cargado hasta cierta fecha
            # (hoy, hasta el 31-12-2026). Si se acaba, se cuenta
            # lunes-viernes en vez de fallar o de dar 0 atraso callado:
            # sobrecontaria un feriado, no lo dejaria pasar.
            cur.execute("SELECT max(fecha) AS f FROM dias_habiles_cl")
            cubre_hasta = cur.fetchone()["f"]
            con_feriados = cubre_hasta is not None and cubre_hasta >= hoy

            if con_feriados:
                cur.execute(
                    """SELECT count(*) AS n FROM dias_habiles_cl
                        WHERE es_habil AND fecha > %(desde)s AND fecha < %(hasta)s""",
                    {"desde": ultima, "hasta": hoy})
            else:
                cur.execute(
                    """SELECT count(*) AS n
                         FROM generate_series(%(desde)s::date + 1, %(hasta)s::date - 1,
                                              interval '1 day') d
                        WHERE extract(isodow FROM d) <= 5""",
                    {"desde": ultima, "hasta": hoy})
            atraso = int(cur.fetchone()["n"])

    alerta = atraso >= umbral_habiles
    if alerta:
        plural = "dias habiles" if atraso != 1 else "dia habil"
        mensaje = ("No se carga venta desde el %s: %d %s sin datos."
                   % (ultima.strftime("%d-%m-%Y"), atraso, plural))
    else:
        mensaje = "Datos al dia (ultima venta cargada: %s)." % ultima.strftime("%d-%m-%Y")

    return {"ok": True, "alerta": alerta, "atraso_habiles": atraso,
            "ultima_venta": ultima.isoformat(), "umbral": umbral_habiles,
            "calendario_con_feriados": con_feriados, "mensaje": mensaje}


def confirmar_fecha_pg(fecha, updated_by="actualizar_diario"):
    """Equivalente Postgres de escribir data/comercial/fecha_confirmada.txt
    -- upsert en control_datos (area='comercial'). GREATEST() lo hace
    avanzar-solamente/idempotente: llamarlo con una fecha menor a la ya
    guardada no la retrocede, asi que es seguro llamarlo todos los dias
    aunque no haya cambiado nada (ver docstring de
    data_loader.confirmar_dia_sin_ventas)."""
    db.execute(
        """INSERT INTO control_datos (area, fecha_confirmada, updated_by)
           VALUES ('comercial', %(fecha)s, %(by)s)
           ON CONFLICT (area) DO UPDATE SET
             fecha_confirmada = GREATEST(control_datos.fecha_confirmada, excluded.fecha_confirmada),
             updated_at = now(),
             updated_by = excluded.updated_by""",
        {"fecha": fecha, "by": updated_by},
    )
