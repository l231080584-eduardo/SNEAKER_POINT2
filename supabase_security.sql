ALTER TABLE public.clientes ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.codigos_otp ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.productos ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.proveedores ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.productos_proveedor ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.pedidos ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.ventas ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE
    public.clientes,
    public.codigos_otp,
    public.productos,
    public.proveedores,
    public.productos_proveedor,
    public.pedidos,
    public.ventas
FROM anon, authenticated;

REVOKE ALL ON SEQUENCE
    public.clientes_id_clientes_seq,
    public.codigos_otp_id_seq,
    public.productos_id_producto_seq,
    public.proveedores_id_proveedor_seq,
    public.productos_proveedor_id_producto_proveedor_seq,
    public.pedidos_id_pedido_seq,
    public.ventas_id_ventas_seq
FROM anon, authenticated;
