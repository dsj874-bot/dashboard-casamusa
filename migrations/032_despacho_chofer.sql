-- =====================================================================
-- 032 - Choferes para el panel de gestion de despachos (2026-12-18)
-- Lista que usa Logistica al asignar. Se siembra con los choferes activos
-- de la planilla desde oct-2026; si Logistica escribe uno nuevo, se agrega.
-- =====================================================================
begin;
create table if not exists despacho_chofer (
    nombre     text primary key,
    activo     boolean not null default true,
    creado_en  timestamptz not null default now()
);
insert into despacho_chofer (nombre) values ('Juan'), ('Carlos'), ('Mauro'), ('Diego'), ('Hernán')
on conflict do nothing;
commit;
