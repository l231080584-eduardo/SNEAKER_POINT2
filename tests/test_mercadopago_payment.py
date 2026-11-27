import unittest
from decimal import Decimal
from unittest.mock import Mock, patch

import index


class MercadoPagoPaymentTests(unittest.TestCase):
    def test_checkout_requires_public_return_url_before_creating_order(self):
        client = index.app.test_client()
        with client.session_transaction() as browser_session:
            browser_session.update(
                loggedin=True,
                role="customer",
                id_cliente=7,
                checkout_totp_verified=True,
                cart={"3_27.5": 1},
            )

        with (
            patch.object(index, "mp_sdk", Mock()),
            patch.object(index, "MP_BASE_URL", ""),
        ):
            response = client.post(
                "/pago/mercadopago/crear",
                headers={"Accept": "application/json"},
            )

        self.assertEqual(response.status_code, 503)
        self.assertIn("MERCADOPAGO_BASE_URL", response.json["error"])

    def test_returning_after_webhook_approval_clears_customer_cart(self):
        connection = Mock()
        cursor = Mock()
        paid_order = {
            "id_pedido": 42,
            "estado": "pagado",
            "total": Decimal("3599.00"),
        }

        with index.app.test_request_context("/pago/mercadopago/exito"):
            index.session["cart"] = {"3_27.5": 2, "9_8": 1}
            index.session["mp_pending_order_carts"] = {"42": {"3_27.5": 1}}
            with (
                patch.object(index, "get_conn", return_value=connection),
                patch.object(index, "_cursor", return_value=cursor),
                patch.object(index, "_execute"),
                patch.object(index, "_fetchone", return_value=paid_order),
            ):
                success, message = index._update_order_payment_status(
                    42,
                    "payment-123",
                    "approved",
                    customer_id=7,
                    amount="3599.00",
                    currency="MXN",
                )

            self.assertTrue(success)
            self.assertEqual(message, "El pedido ya fue pagado")
            self.assertEqual(index.session["cart"], {"3_27.5": 1, "9_8": 1})
            self.assertNotIn("mp_pending_order_carts", index.session)
            connection.commit.assert_called_once()

    def test_cart_read_removes_paid_items_after_webhook(self):
        with index.app.test_request_context("/cart/contents"):
            index.session.update(
                role="customer",
                id_cliente=7,
                cart={"3_27.5": 1},
                mp_pending_order_carts={"42": {"3_27.5": 1}},
            )
            with patch.object(index, "_db_query", return_value={"estado": "pagado"}):
                items, total = index._cart_details()

            self.assertEqual(items, [])
            self.assertEqual(total, 0)
            self.assertNotIn("cart", index.session)
            self.assertNotIn("mp_pending_order_carts", index.session)


if __name__ == "__main__":
    unittest.main()
