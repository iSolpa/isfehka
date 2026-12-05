from odoo.addons.account.tests.common import AccountTestInvoicingCommon

from odoo.tests import tagged


@tagged('post_install', '-at_install')
class TestFeReceptor(AccountTestInvoicingCommon):
    """Receptor block sent to HKA (#2183). No test reaches HKA."""

    def _client(self, **vals):
        partner = self.env['res.partner'].create(vals)
        move = self.env['account.move'].new({'move_type': 'out_invoice', 'partner_id': partner.id})
        return move._prepare_hka_client_data()

    def test_generic_consumidor_final_sends_no_name_nor_id(self):
        for name in ('CONSUMIDOR FINAL', 'Consumidor  Final.', 'Cliente de Contado', 'A CLIENTE CONTADO'):
            client = self._client(name=name, ruc='CF', tipo_cliente_fe='02')
            self.assertEqual(client['tipoClienteFE'], '02')
            self.assertNotIn('razonSocial', client, name)
            self.assertNotIn('numeroRUC', client, name)

    def test_generic_name_without_cf_ruc(self):
        client = self._client(name='Consumidor Final', tipo_cliente_fe='02')
        self.assertNotIn('razonSocial', client)

    def test_real_buyer_name_is_kept(self):
        for vals in ({'ruc': 'CF'}, {}):
            client = self._client(name='Maria Contado Perez', tipo_cliente_fe='02', **vals)
            self.assertEqual(client['razonSocial'], 'Maria Contado Perez')

    def test_phone(self):
        clean = self.env['account.move']._sanitize_hka_phone
        self.assertEqual(clean('+507 213-3003'), '213-3003')
        self.assertEqual(clean('507 6689 0060'), '6689-0060')
        self.assertEqual(clean('213-3003 ext 4'), '')
        self.assertEqual(clean('123'), '')
