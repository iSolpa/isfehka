from unittest.mock import MagicMock, patch

import requests
import zeep
from urllib3.exceptions import MaxRetryError, NewConnectionError, ProtocolError

from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.exceptions import UserError
from odoo.tests import tagged

DOC = {'documento': {'codigoSucursalEmisor': '0000', 'datosTransaccion': {
    'tipoDocumento': '01', 'numeroDocumentoFiscal': '0000000100',
    'puntoFacturacionFiscal': '001', 'tipoEmision': '01'}}}


@tagged('post_install', '-at_install')
class TestHkaUnknownOutcome(AccountTestInvoicingCommon):
    """A fiscal number HKA may already have is never reused (#2355). No test reaches HKA."""

    @classmethod
    def setUpClass(cls, chart_template_ref=None):
        super().setUpClass(chart_template_ref=chart_template_ref)
        cls.env.user.groups_id |= cls.env.ref('isfehka.group_isfehka_manager')
        cls.config = cls.env['isfehka.configuration'].create({
            'name': 'Unknown outcome test', 'token_empresa': 'a', 'token_password': 'b',
            'wsdl_url': 'https://example.invalid/Service.svc?singleWsdl',
            'next_number': '0000000100',
        })
        cls.env.company.hka_configuration_id = cls.config
        cls.Service = type(cls.env['hka.service'])

    def _client(self, **enviar):
        client = MagicMock()
        client.service.Enviar = MagicMock(**enviar)
        return client

    def _ok(self):
        return MagicMock(codigo='200', mensaje='ok', cufe='FE-1', qr='q', infoRuc=None,
                         fechaRecepcionDGI='2026-11-06T11:52:41-05:00', nroProtocoloAutorizacion='1')

    def _send(self, get_client, patches=()):
        """Run the real _send_to_hka + send_invoice. Returns (move, error, released)."""
        move = self.env['account.move'].create({
            'move_type': 'out_invoice', 'partner_id': self.partner_a.id,
            'invoice_line_ids': [(0, 0, {'name': 'x', 'quantity': 1, 'price_unit': 10})]})
        self.env.flush_all()
        Move, Config, cr, error = type(move), type(self.config), self.env.cr, None
        with patch.object(Move, '_validate_hka_data', return_value=True), \
                patch.object(Move, '_get_hka_configuration', return_value=self.config), \
                patch.object(Move, '_prepare_hka_data', return_value=DOC), \
                patch.object(self.Service, 'get_client', side_effect=get_client), \
                patch.object(Config, 'get_and_increment_next_number', return_value='0000000100'), \
                patch.object(Config, 'release_reserved_number') as release, \
                patch.object(cr, 'commit'), patch.object(cr, 'rollback'):
            for p in patches:
                p.start()
            try:
                move._send_to_hka()
            except UserError as e:
                error = e
            finally:
                for p in patches:
                    p.stop()
        return move, error, release.called

    def test_no_usable_answer_keeps_the_number(self):
        for exc in (requests.exceptions.ReadTimeout('t'),
                    requests.exceptions.ConnectionError(ProtocolError('aborted')),
                    zeep.exceptions.TransportError('bad gateway', status_code=502)):
            with self.subTest(exc=exc):
                move, error, released = self._send(lambda *a, e=exc: self._client(side_effect=e))
                self.assertTrue(error)
                self.assertFalse(released)
                self.assertEqual(move.hka_status, 'error')
                self.assertEqual(move.numero_documento_fiscal, '0000000100')
                self.assertIn('0000000100', move.hka_message)

    def test_never_sent_releases_the_number(self):
        refused = requests.exceptions.ConnectionError(
            MaxRetryError(None, '/', NewConnectionError(None, 'refused')))
        for exc in (requests.exceptions.ConnectTimeout('t'), refused):
            with self.subTest(exc=exc):
                _move, error, released = self._send(lambda *a, e=exc: self._client(side_effect=e))
                self.assertTrue(error)
                self.assertTrue(released)

    def test_rejected_releases_the_number(self):
        _move, error, released = self._send(lambda *a: self._client(
            return_value=MagicMock(codigo='102', mensaje='rechazado', cufe=None, infoRuc=None)))
        self.assertTrue(error)
        self.assertTrue(released)

    def test_download_failure_after_authorization_is_still_sent(self):
        clients = [self._client(return_value=self._ok())]

        def get_client(*args):
            if clients:
                return clients.pop()
            raise UserError('Could not connect')
        move, error, released = self._send(get_client)
        self.assertFalse(error)
        self.assertFalse(released)
        self.assertEqual(move.hka_status, 'sent')
        self.assertEqual(move.hka_cufe, 'FE-1')

    def test_later_failure_with_cufe_saved_is_still_sent(self):
        Move = type(self.env['account.move'])
        move, error, released = self._send(
            lambda *a: self._client(return_value=self._ok()),
            [patch.object(Move, '_sync_cufe_to_pos_orders', create=True, side_effect=ValueError('x'))])
        self.assertFalse(error)
        self.assertFalse(released)
        self.assertEqual(move.hka_status, 'sent')

    def test_cufe_not_saved_keeps_the_number_and_reports_the_cufe(self):
        Move = type(self.env['account.move'])
        real_write = Move.write

        def write(records, vals):
            if vals.get('hka_status') == 'sent' or 'hka_fecha_recepcion_dgi' in vals:
                raise ValueError('cannot save')
            return real_write(records, vals)
        move, error, released = self._send(
            lambda *a: self._client(return_value=self._ok()),
            [patch.object(Move, 'write', write),
             patch.object(Move, '_sync_cufe_to_pos_orders', create=True, side_effect=ValueError('x'))])
        self.assertIn('FE-1', str(error))
        self.assertFalse(released)
        self.assertEqual(move.hka_status, 'error')
        self.assertEqual(move.numero_documento_fiscal, '0000000100')

    def test_other_payment_description_length(self):
        info = self.env['account.move']._get_hka_forma_pago_info
        for name, expected in (('PayPal', 'Pago con PayPal'), ('X', 'Pago con X'),
                               ('PayPal en línea', 'PayPal en línea'),
                               (False, 'Otro metodo de pago'), ('  ', 'Otro metodo de pago'),
                               ('y' * 150, 'y' * 100)):
            self.assertEqual(info(payment_method_name=name, hka_payment_type='99'), ('99', expected))
