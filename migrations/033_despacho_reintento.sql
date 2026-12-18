-- =====================================================================
-- 033 - Reintento automatico de despachos (2026-12-18, regla de David)
--
-- Un despacho que no se realiza en su dia pasa SOLO al dia siguiente de
-- reparto (lun-sab) como URGENTE, sin reagendar. El intento fallido queda
-- como no_realizado (cuenta como incumplido en los indicadores) y se crea
-- un despacho nuevo enlazado (origen_id) con intento + 1.
-- Si el dia termina con el despacho abierto (sin marcar realizado / no
-- realizado), se cierra como no_realizado motivo 'sin_cerrar' y pasa igual.
-- =====================================================================
begin;
alter table despacho add column if not exists intento        int not null default 1;
alter table despacho add column if not exists urgente        boolean not null default false;
alter table despacho add column if not exists fecha_original date;
alter table despacho add column if not exists origen_id      bigint references despacho(id);
alter table despacho add column if not exists reintento_id   bigint references despacho(id);
create index if not exists despacho_pendiente_rodar_idx on despacho (fecha_entrega) where reintento_id is null;
commit;
