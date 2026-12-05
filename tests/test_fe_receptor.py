from odoo.tests import tagged
from odoo.tests.common import TransactionCase


@tagged('post_install', '-at_install')
class TestFeReceptor(TransactionCase):
    """Receptor block sent to HKA (#2183). No test reaches HKA."""

    def _client(self, **buyer):
        return self.env['isfe.driver.hka']._build_client(buyer)

    def test_generic_consumidor_final_sends_no_name_nor_id(self):
        for name in ('CONSUMIDOR FINAL', 'Consumidor  Final.', 'Cliente de Contado', 'A CLIENTE CONTADO', ''):
            client = self._client(name=name, ruc='CF', tipo_cliente_fe='02')
            self.assertEqual(client['tipoClienteFE'], '02')
            self.assertNotIn('razonSocial', client, name)
            self.assertNotIn('numeroRUC', client, name)

    def test_generic_name_with_full_data(self):
        client = self._client(name='Consumidor Final', ruc='99999', dv='00', tipo_cliente_fe='02',
                              state={'code': '8'}, distrito={'code': '8'}, corregimiento={'code': '1'})
        self.assertNotIn('razonSocial', client)
        self.assertNotIn('numeroRUC', client)

    def test_real_buyer_name_is_kept(self):
        client = self._client(name='Maria Contado Perez', ruc='CF', tipo_cliente_fe='02')
        self.assertEqual(client['razonSocial'], 'Maria Contado Perez')

    def test_phone(self):
        clean = self.env['isfe.driver.hka']._sanitize_phone
        self.assertEqual(clean('+507 213-3003'), '213-3003')
        self.assertEqual(clean('213-3003 ext 4'), '')
