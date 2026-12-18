-- =====================================================================
-- 031 - Agendamiento de despachos y retiros (2026-12-18)
--
-- Por que: los vendedores agendaban despachos en un formulario de Google
-- que llenaba una planilla publica (con direcciones y telefonos de
-- clientes). Desde ahora se agendan en Musa360. Proceso independiente:
-- NO se cruza con ventas/OV/maestros, es solo lo que el vendedor escribe.
-- Etapa 2: panel de gestion de Logistica (estados, chofer, reprogramar).
--
-- Estados: solicitado -> en_preparacion -> asignado -> en_ruta ->
--          realizado | no_realizado ; cancelado (lo cancela quien lo pidio
--          mientras siga 'solicitado').
-- =====================================================================

begin;

create table if not exists despacho (
    id               bigint generated always as identity primary key,
    tipo             text not null,          -- despacho_cliente | retiro_proveedor | devolucion_proveedor
    fecha_entrega    date not null,
    nombre           text not null,          -- cliente o proveedor, tal como lo escribe el vendedor
    documento        text not null,          -- OV / OC
    sucursal         text not null,          -- origen: CH LC MR MT SI MP
    direccion        text not null,
    comuna           text not null,
    hora_inicio      time not null,
    hora_cierre      time not null,
    contacto         text not null,
    telefono         text not null,
    observaciones    text,
    estado           text not null default 'solicitado',
    chofer           text,
    motivo           text,                   -- si no_realizado: comercial | logistico | bodega
    solicitante      text not null,          -- usuario de Musa360
    solicitante_nombre text,
    creado_en        timestamptz not null default now(),
    actualizado_en   timestamptz not null default now(),
    actualizado_por  text
);

create index if not exists despacho_fecha_idx       on despacho (fecha_entrega);
create index if not exists despacho_solicitante_idx on despacho (solicitante);
create index if not exists despacho_estado_idx      on despacho (estado);

create table if not exists despacho_evento (
    id            bigint generated always as identity primary key,
    despacho_id   bigint not null references despacho(id) on delete cascade,
    usuario       text not null,
    estado_desde  text,
    estado_hasta  text,
    comentario    text,
    creado_en     timestamptz not null default now()
);

create index if not exists despacho_evento_idx on despacho_evento (despacho_id);

commit;
