import unittest
from unittest.mock import patch

import index


class CustomerPhoneTests(unittest.TestCase):
    def test_normalizes_ten_digit_numbers_to_mexican_e164(self):
        self.assertEqual(index._normalize_mx_phone("5512345678"), "+525512345678")
        self.assertEqual(index._normalize_mx_phone("+52 55 1234 5678"), "+525512345678")
        self.assertEqual(index._normalize_mx_phone("52 (55) 1234-5678"), "+525512345678")

    def test_rejects_non_mexican_or_incomplete_numbers(self):
        self.assertIsNone(index._normalize_mx_phone("+1 202 555 0100"))
        self.assertIsNone(index._normalize_mx_phone("551234567"))

    def test_registration_stores_phone_with_country_code(self):
        client = index.app.test_client()

        with patch.object(index, "_db_query") as db_query:
            response = client.post("/registro", data={
                "nombre": "Prueba",
                "apellido": "Usuario",
                "telefono": "5512345678",
                "correo": "phone-test@example.com",
                "contraseña": "Password123!",
            })

        self.assertEqual(response.status_code, 302)
        insert = next(
            call for call in db_query.call_args_list
            if "INSERT INTO clientes" in call.args[0]
        )
        self.assertEqual(insert.args[1][-1], "+525512345678")

if __name__ == "__main__":
    unittest.main()
