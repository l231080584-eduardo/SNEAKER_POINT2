import unittest
from decimal import Decimal
from unittest.mock import patch

import index


class CartDrawerTests(unittest.TestCase):
    def setUp(self):
        self.client = index.app.test_client()
        with self.client.session_transaction() as customer_session:
            customer_session.update(loggedin=True, role="customer", id_cliente=7, cart={})

    def test_cart_contents_returns_items_totals_and_count(self):
        item = {
            "cart_key": "3_8",
            "producto": {
                "nombre": "Modelo",
                "marca": "Marca",
                "imagen_url": "",
                "precio": Decimal("1250.00"),
                "stock": 5,
            },
            "talla_seleccionada": "8",
            "cantidad": 2,
            "subtotal": Decimal("2500.00"),
        }
        with patch.object(index, "_cart_details", return_value=([item], Decimal("2500.00"))):
            response = self.client.get("/cart/contents", headers={"Accept": "application/json"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["count"], 2)
        self.assertEqual(response.json["total"], 2500.0)
        self.assertEqual(response.json["items"][0]["cart_key"], "3_8")
        self.assertEqual(response.json["items"][0]["subtotal"], 2500.0)

    def test_cart_page_renders_drawer_without_removing_accessibility_controls(self):
        with patch.object(index, "_cart_details", return_value=([], Decimal("0.00"))):
            response = self.client.get("/carrito")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'aria-modal="true"', response.data)
        self.assertIn(b'data-cart-open', response.data)
        self.assertIn(b'data-a11y-toggle', response.data)

    def test_ajax_add_cart_updates_session_without_redirect(self):
        product = {
            "id_producto": 3,
            "nombre": "Modelo",
            "descripcion": "",
            "estilo": "",
            "stock": 5,
        }
        size = next(iter(index._shoe_size_options(False)))
        with patch.object(index, "_db_query", return_value=product):
            response = self.client.post(
                "/add_cart",
                data={"id_producto": "3", "cantidad": "2", "talla": size},
                headers={"Accept": "application/json"},
            )

        self.assertEqual(response.status_code, 200)
        with self.client.session_transaction() as customer_session:
            self.assertEqual(customer_session["cart"][f"3_{size}"], 2)

    def test_quantity_update_respects_stock_and_removes_at_zero(self):
        item = {
            "cart_key": "3_8",
            "producto": {
                "nombre": "Modelo",
                "marca": "Marca",
                "imagen_url": "",
                "precio": Decimal("1250.00"),
                "stock": 3,
            },
            "talla_seleccionada": "8",
            "cantidad": 3,
            "subtotal": Decimal("3750.00"),
        }
        with self.client.session_transaction() as customer_session:
            customer_session["cart"] = {"3_8": 2}

        with patch.object(index, "_db_query", return_value={"stock": 3}), patch.object(
            index, "_cart_details", return_value=([item], Decimal("3750.00"))
        ):
            updated = self.client.post(
                "/cart/update",
                json={"cart_key": "3_8", "quantity": 3},
                headers={"Accept": "application/json"},
            )
            overstock = self.client.post(
                "/cart/update",
                json={"cart_key": "3_8", "quantity": 4},
                headers={"Accept": "application/json"},
            )

        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json["count"], 3)
        self.assertEqual(overstock.status_code, 409)

        with patch.object(index, "_cart_details", return_value=([], Decimal("0.00"))):
            removed = self.client.post(
                "/cart/update",
                json={"cart_key": "3_8", "quantity": 0},
                headers={"Accept": "application/json"},
            )
        self.assertEqual(removed.status_code, 200)
        self.assertEqual(removed.json["count"], 0)

    def test_quantity_update_restores_cart_if_refresh_fails(self):
        with self.client.session_transaction() as customer_session:
            customer_session["cart"] = {"3_8": 1}

        with patch.object(index, "_db_query", return_value={"stock": 5}), patch.object(
            index, "_cart_details", side_effect=RuntimeError("database unavailable")
        ):
            response = self.client.post(
                "/cart/update",
                json={"cart_key": "3_8", "quantity": 2},
                headers={"Accept": "application/json"},
            )

        self.assertEqual(response.status_code, 500)
        with self.client.session_transaction() as customer_session:
            self.assertEqual(customer_session["cart"], {"3_8": 1})


if __name__ == "__main__":
    unittest.main()
