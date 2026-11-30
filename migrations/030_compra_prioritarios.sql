-- =====================================================================
-- 030 - Compra de prioritarios (2026-11-30)
--
-- Por que: Forecast > Plan de compra calculaba a nivel empresa, a 2 meses,
-- sin mirar cada sucursal ni las llegadas de Ascable (sugeria 11.800 m de
-- LH 2,5 blanco y 4.500 m de RV-K que ya venian en camino). El usuario fijo
-- las reglas el 30-11 (ver data_loader_compra_prioritarios_pg.py).
--
-- plan_llegada: lo que viene en camino fuera de las OC del ERP (pedidos
--   programados de Ascable). El calculo cubre solo hasta la fecha de llegada.
--   Se reemplaza subiendo un Excel desde la pantalla.
-- venta_suc_sin_proyectos: venta por sucursal de los prioritarios y sus
--   equivalentes, 12 meses cerrados sin facturas de proyecto, precalculada
--   cada noche por el cron confirmar_fecha (recorrer ventas tarda segundos).
-- =====================================================================

begin;

create table if not exists plan_llegada (
    id          serial primary key,
    codigo      bigint not null,
    proveedor   text,
    fecha       date not null,
    cantidad    numeric not null,
    nota        text,
    cargado_en  timestamptz not null default now(),
    cargado_por text
);
create index if not exists plan_llegada_codigo_idx on plan_llegada (codigo, fecha);

create table if not exists venta_suc_sin_proyectos (
    codigo       bigint not null,
    suc          text not null,
    v12          numeric not null default 0,
    v3           numeric not null default 0,
    desde        date not null,
    hasta        date not null,
    calculado_en timestamptz not null default now(),
    primary key (codigo, suc)
);

commit;
