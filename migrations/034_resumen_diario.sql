-- Resumen diario de la gerencia (2026-12-19): se guarda calculado para que
-- los 6 usuarios que lo ven al entrar no recalculen todo cada vez.
-- huella = fechas maximas y conteos de las tablas que usa; si cambia
-- (se cargaron datos nuevos), se recalcula.
create table if not exists resumen_diario (
    fecha      date primary key,
    huella     text not null,
    datos      jsonb not null,
    creado_en  timestamptz not null default now()
);
