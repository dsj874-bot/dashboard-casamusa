-- Vendedor de la venta en cada despacho (2026-12-23, pedido de David): el
-- formulario lo exige; vendedor_usuario es la cuenta de Musa360 del
-- vendedor (si tiene) para que vea y siga el despacho en "Mis despachos"
-- aunque lo haya agendado otra persona (asistente, e-commerce, Logistica).
-- Los despachos anteriores quedan sin vendedor.
alter table despacho add column if not exists vendedor text;
alter table despacho add column if not exists vendedor_usuario text;
create index if not exists despacho_vendedor_usuario_idx on despacho (vendedor_usuario);
