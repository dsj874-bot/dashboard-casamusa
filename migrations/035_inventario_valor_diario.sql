-- Valor total del inventario por dia (2026-12-22), para el resumen de la gerencia.
-- Todas las bodegas (incluye ST-Transito / Servicio Tecnico, E-commerce,
-- Mercado Libre Full, Oficina) con su stock + transito, valorizado a CUP.
-- SOLO Merma queda afuera (pedido de D. Sepulveda 22-12-2026).
-- Va en tabla aparte: nivel_servicio_historico se lee fila por fila como
-- sucursales (Adquisiciones, Forecast) y una fila extra se colaria ahi.
create table if not exists inventario_valor_diario (
    fecha           date primary key,
    valor           numeric not null,   -- stock + transito, sin Merma
    valor_stock     numeric not null,
    valor_transito  numeric not null,
    valor_merma     numeric not null,   -- solo informativo, no se suma
    capturado_en    timestamptz not null default now()
);
