from unittest.mock import patch

from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.exceptions import UserError
from odoo.tests import tagged

JURIDICO_RUC = '155747399-2-2024'
NOT_REGISTERED = {'success': False, 'code': '102', 'message': '|0640 - CONTRIBUYENTE NO INSCRITO|\r\n'}


@tagged('post_install', '-at_install')
class TestFePartnerDefaults(AccountTestInvoicingCommon):
    """FE fields of contacts created/edited outside the form (#2414). No test reaches HKA."""

    def _partner(self, **vals):
        return self.env['res.partner'].create({'name': 'X', **vals})

    def test_company_by_rpc_is_juridico_contribuyente(self):
        for flag in ({'is_company': True}, {'company_type': 'company'}):
            p = self._partner(ruc=JURIDICO_RUC, **flag)
            self.assertEqual((p.tipo_contribuyente, p.tipo_cliente_fe), ('2', '01'), flag)

    def test_company_without_ruc_is_juridico(self):
        p = self._partner(is_company=True)
        self.assertEqual((p.tipo_contribuyente, p.tipo_cliente_fe), ('2', '01'))

    def test_company_with_cedula_ruc_stays_natural(self):
        p = self._partner(is_company=True, ruc='8-123-456')
        self.assertEqual((p.tipo_contribuyente, p.tipo_cliente_fe), ('1', '01'))

    def test_explicit_values_win(self):
        p = self._partner(is_company=True, ruc=JURIDICO_RUC, tipo_contribuyente='1', tipo_cliente_fe='02')
        self.assertEqual((p.tipo_contribuyente, p.tipo_cliente_fe), ('1', '02'))

    def test_person_without_ruc_untouched(self):
        p = self._partner()
        self.assertEqual(p.tipo_contribuyente, '1')
        self.assertFalse(p.tipo_cliente_fe)

    def test_person_with_ruc_is_contribuyente(self):
        p = self._partner(ruc='8-123-456')
        self.assertEqual((p.tipo_contribuyente, p.tipo_cliente_fe), ('1', '01'))

    def test_consumidor_final_and_foreign(self):
        self.assertEqual(self._partner(ruc='CF').tipo_cliente_fe, '02')
        us = self.env.ref('base.us')
        p = self._partner(is_company=True, ruc='12-3456789', country_id=us.id)
        self.assertEqual(p.tipo_cliente_fe, '04')

    def test_write_fills_gaps_only(self):
        p = self._partner()
        p.write({'is_company': True, 'ruc': JURIDICO_RUC})
        self.assertEqual((p.tipo_contribuyente, p.tipo_cliente_fe), ('2', '01'))
        cf = self._partner(tipo_cliente_fe='02')
        cf.write({'ruc': '8-123-456'})
        self.assertEqual(cf.tipo_cliente_fe, '02', 'an existing tipo_cliente_fe is never overridden')

    def test_write_never_retypes_a_verified_ruc(self):
        p = self._partner(ruc=JURIDICO_RUC, tipo_contribuyente='1', tipo_cliente_fe='01')
        p.write({'ruc_verified': True})
        p.write({'is_company': True})
        self.assertEqual(p.tipo_contribuyente, '1')

    def test_partner_48_scenario_rpc_write(self):
        """Osteomed: created as a plain contact, then RUC/DV written by RPC."""
        p = self._partner(name='OSTEOMED, INC.', is_company=True)
        p.write({'ruc': JURIDICO_RUC, 'dv': '33', 'vat': JURIDICO_RUC})
        self.assertEqual((p.tipo_contribuyente, p.tipo_cliente_fe), ('2', '01'))


@tagged('post_install', '-at_install')
class TestFeVerifyRetry(AccountTestInvoicingCommon):

    def _verify(self, partner, answers):
        calls = []

        def fake(_self, ruc, tipo):
            calls.append(tipo)
            return answers[tipo]
        with patch.object(type(self.env['hka.service']), 'verify_ruc', fake):
            partner.action_verify_ruc()
        return calls

    def test_0640_as_natural_retries_as_juridico(self):
        p = self.env['res.partner'].create({
            'name': 'OSTEOMED, INC.', 'ruc': JURIDICO_RUC, 'tipo_contribuyente': '1', 'tipo_cliente_fe': False})
        calls = self._verify(p, {'1': NOT_REGISTERED,
                                 '2': {'success': True, 'data': {'dv': '33'}, 'message': 'ok'}})
        self.assertEqual(calls, ['1', '2'])
        self.assertTrue(p.ruc_verified)
        self.assertEqual((p.tipo_contribuyente, p.tipo_cliente_fe, p.dv), ('2', '01', '33'))

    def test_0640_with_both_types_explains(self):
        p = self.env['res.partner'].create({'name': 'Y', 'ruc': '1-1-1', 'tipo_contribuyente': '2'})
        with self.assertRaisesRegex(UserError, 'Natural y como Jurídico'):
            self._verify(p, {'1': NOT_REGISTERED, '2': NOT_REGISTERED})
        self.assertFalse(p.ruc_verified)
        self.assertEqual(p.tipo_contribuyente, '2')

    def test_other_errors_do_not_retry(self):
        p = self.env['res.partner'].create({'name': 'Z', 'ruc': JURIDICO_RUC, 'tipo_contribuyente': '2'})
        calls = []

        def fake(_self, ruc, tipo):
            calls.append(tipo)
            return {'success': False, 'code': '100', 'message': 'otro error'}
        with patch.object(type(self.env['hka.service']), 'verify_ruc', fake), \
                self.assertRaisesRegex(UserError, 'otro error'):
            p.action_verify_ruc()
        self.assertEqual(calls, ['2'])


@tagged('post_install', '-at_install')
class TestFePrecheck(AccountTestInvoicingCommon):
    """Invoices that HKA would refuse are not posted (#2414)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env.company.hka_auto_send_on_post = True
        corr = cls.env['res.corregimiento.pa'].search([], limit=1)
        cls.location = {
            'state_id': corr.distrito_id.state_id.id,
            'l10n_pa_distrito_id': corr.distrito_id.id,
            'l10n_pa_corregimiento_id': corr.id,
        }

    def _customer(self, **vals):
        return self.env['res.partner'].create({
            'name': 'OSTEOMED, INC.', 'is_company': True, 'ruc': JURIDICO_RUC,
            'street': 'Golden Point piso 20', **vals,
        })

    def _verified(self, p):
        p.write({'dv': '33', 'ruc_verified': True})
        return p

    def _invoice(self, partner):
        return self.env['account.move'].create({
            'move_type': 'out_invoice', 'partner_id': partner.id,
            'tipo_documento': '01', 'naturaleza_operacion': '01',
            'invoice_line_ids': [(0, 0, {'name': 'x', 'quantity': 1, 'price_unit': 10})],
        })

    def _patch_send(self):
        return patch.object(type(self.env['account.move']), '_send_to_hka', autospec=True)

    def test_missing_location_blocks_posting(self):
        """INV/2026/00136: no provincia/distrito/corregimiento."""
        move = self._invoice(self._verified(self._customer()))
        with self._patch_send() as send, self.assertRaisesRegex(UserError, 'corregimiento'):
            move.action_post()
        send.assert_not_called()
        self.assertEqual(move.state, 'draft')

    def test_unverified_ruc_blocks_posting(self):
        move = self._invoice(self._customer(dv='33', **self.location))
        with self._patch_send(), self.assertRaisesRegex(UserError, 'verificado'):
            move.action_post()
        self.assertEqual(move.state, 'draft')

    def test_complete_partner_posts_and_sends(self):
        move = self._invoice(self._verified(self._customer(**self.location)))
        with self._patch_send() as send:
            move.action_post()
        self.assertEqual(move.state, 'posted')
        send.assert_called_once()

    def test_subscription_cron_keeps_draft_with_visible_error(self):
        move = self._invoice(self._verified(self._customer()))
        with self._patch_send() as send:
            move.with_context(recurring_automatic=True).action_post()
        send.assert_not_called()
        self.assertEqual(move.state, 'draft')
        self.assertEqual(move.hka_status, 'error')
        self.assertIn('corregimiento', move.hka_message)
        self.assertIn('no confirmada', move.message_ids[0].body)

    def test_subscription_cron_posts_the_good_ones(self):
        bad = self._invoice(self._verified(self._customer()))
        good = self._invoice(self._verified(self._customer(**self.location)))
        with self._patch_send():
            (bad | good).with_context(recurring_automatic=True)._post()
        self.assertEqual((bad.state, good.state), ('draft', 'posted'))

    def test_pos_invoices_are_never_blocked(self):
        move = self._invoice(self._customer())
        with self._patch_send(), \
                patch.object(type(move), '_hka_is_pos_invoice', return_value=True):
            move.action_post()
        self.assertEqual(move.state, 'posted')

    def test_consumidor_final_not_blocked(self):
        cf = self.env['res.partner'].create({'name': 'CONSUMIDOR FINAL', 'ruc': 'CF', 'tipo_cliente_fe': '02'})
        move = self._invoice(cf)
        with self._patch_send():
            move.action_post()
        self.assertEqual(move.state, 'posted')

    def test_no_auto_send_no_check(self):
        self.env.company.hka_auto_send_on_post = False
        move = self._invoice(self._customer())
        with self._patch_send() as send:
            move.action_post()
        self.assertEqual(move.state, 'posted')
        send.assert_not_called()

    def test_escape_hatch(self):
        move = self._invoice(self._customer())
        with self._patch_send():
            move.with_context(isfehka_skip_precheck=True).action_post()
        self.assertEqual(move.state, 'posted')


@tagged('post_install', '-at_install')
class TestFePartnerDefaultsWrite(AccountTestInvoicingCommon):

    def test_ruc_written_on_existing_natural_company(self):
        """Partner 48 as it was: a company left Natural, RUC written later by RPC."""
        p = self.env['res.partner'].create({'name': 'OSTEOMED, INC.', 'is_company': True,
                                            'tipo_contribuyente': '1'})
        p.write({'ruc': JURIDICO_RUC, 'dv': '33'})
        self.assertEqual((p.tipo_contribuyente, p.tipo_cliente_fe), ('2', '01'))

    def test_cedula_company_is_not_upgraded(self):
        p = self.env['res.partner'].create({'name': 'Juan Perez', 'is_company': True,
                                            'tipo_contribuyente': '1'})
        p.write({'ruc': '8-123-456'})
        self.assertEqual(p.tipo_contribuyente, '1')

    def test_unrelated_write_does_not_retype(self):
        p = self.env['res.partner'].create({'name': 'ACME, S.A.', 'is_company': True,
                                            'tipo_contribuyente': '1', 'ruc': JURIDICO_RUC})
        p.write({'phone': '6000-0000'})
        self.assertEqual(p.tipo_contribuyente, '1')
