from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestPosPartnerData(TransactionCase):
    """res.partner.hka_pos_missing_data: what the POS asks for before charging (#2358)."""

    def _missing(self, **vals):
        base = {'name': 'TEST #2358', 'country_id': self.env.ref('base.pa').id, 'email': False}
        partner = self.env['res.partner'].create({**base, **vals})
        return partner.hka_pos_missing_data()

    def test_complete_receivers_pass(self):
        self.assertFalse(self._missing(ruc='CF', dv='00', tipo_cliente_fe='02', ruc_verified=True))
        # A named consumidor final without RUC is accepted by HKA.
        self.assertFalse(self._missing(tipo_cliente_fe='02'))
        self.assertFalse(self._missing(tipo_cliente_fe='04', ruc='AB123', tipo_identificacion='01',
                                       country_id=self.env.ref('base.co').id))
        self.assertFalse(self._missing(tipo_cliente_fe='04', ruc='E-8-1234', tipo_identificacion='99'))

    def test_incomplete_receivers_are_listed(self):
        self.assertEqual(len(self._missing(ruc='CF', tipo_cliente_fe=False)), 1)
        contributor = ' '.join(self._missing(tipo_cliente_fe='01', tipo_contribuyente='1'))
        for word in ('RUC', 'DV', 'Dirección', 'Provincia', 'Distrito', 'Corregimiento'):
            self.assertIn(word, contributor)
        self.assertIn('pasaporte', ' '.join(self._missing(tipo_cliente_fe='04')))
        self.assertIn('Panamá', ' '.join(self._missing(tipo_cliente_fe='04', ruc='X1', tipo_identificacion='01')))
        self.assertIn('cédula panameña', ' '.join(self._missing(tipo_cliente_fe='04', ruc='E-8-1234', tipo_identificacion='01')))
        self.assertIn('NT', ' '.join(self._missing(
            tipo_cliente_fe='04', ruc='13-NT-2-123456', country_id=self.env.ref('base.co').id)))
        self.assertIn('Correo', ' '.join(self._missing(tipo_cliente_fe='02', email='a@hotmail,com')))
