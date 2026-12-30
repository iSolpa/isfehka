from unittest.mock import MagicMock, patch

import requests
import zeep
from urllib3.exceptions import MaxRetryError, NewConnectionError, ProtocolError

from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.exceptions import UserError
from odoo.tests import tagged

from odoo.addons.isfehka.models import hka_service as hka_service_module
from odoo.addons.isfehka.models.hka_service import HKAUnknownOutcomeError

TOKEN = 'secret_token_2355'
DOC = {'documento': {'codigoSucursalEmisor': '0000', 'datosTransaccion': {
    'tipoDocumento': '01', 'numeroDocumentoFiscal': '0000000100',
    'puntoFacturacionFiscal': '001', 'tipoEmision': '01'}}}


@tagged('post_install', '-at_install')
class TestHkaUnknownOutcome(AccountTestInvoicingCommon):
    """A fiscal number HKA may already have is never reused (#2355). No test reaches HKA."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        icp = cls.env['ir.config_parameter'].sudo()
        icp.set_param('isfehka.token_empresa', TOKEN)
        icp.set_param('isfehka.token_password', 'x')
        icp.set_param('isfehka.wsdl_url', 'https://example.invalid/?singleWsdl')
        icp.set_param('isfehka.next_number', '0000000100')
        cls.Service = type(cls.env['hka.service'])

    def _client(self, **enviar):
        client = MagicMock()
        client.service.Enviar = MagicMock(**enviar)
        return client

    def _ok(self):
        return MagicMock(codigo='200', mensaje='ok', cufe='FE-1', qr='q', infoRuc=None,
                         fechaRecepcionDGI='2026-11-06T11:52:41-05:00', nroProtocoloAutorizacion='1')

    def _move_send(self, get_client):
        """Run the real _send_to_hka + send_invoice. Returns (move, error)."""
        move = self.env['account.move'].create({
            'move_type': 'out_invoice', 'partner_id': self.partner_a.id,
            'invoice_line_ids': [(0, 0, {'name': 'x', 'quantity': 1, 'price_unit': 10})]})
        self.env.flush_all()
        cls, cr, error = type(move), self.env.cr, None
        with patch.object(cls, '_validate_hka_data', return_value=True), \
                patch.object(cls, '_prepare_hka_data', return_value=DOC), \
                patch.object(self.Service, 'get_client', side_effect=get_client), \
                patch.object(cr, 'commit', side_effect=self.env.flush_all), patch.object(cr, 'rollback'):
            try:
                move._send_to_hka()
            except UserError as e:
                error = e
        return move, error

    def _next(self):
        self.env.cr.execute("SELECT value FROM ir_config_parameter WHERE key='isfehka.next_number'")
        return self.env.cr.fetchone()[0]

    def test_no_answer_keeps_the_number(self):
        for exc in (requests.exceptions.ReadTimeout('t'),
                    requests.exceptions.ConnectionError(ProtocolError('aborted')),
                    zeep.exceptions.TransportError('bad gateway', status_code=502)):
            with self.subTest(exc=exc):
                before = int(self._next())
                move, error = self._move_send(lambda *a, e=exc: self._client(side_effect=e))
                self.assertTrue(error)
                self.assertEqual(int(self._next()), before + 1, 'number was released')
                self.assertEqual(move.hka_status, 'error')
                self.assertEqual(int(move.numero_documento_fiscal), before)
                self.assertIn(move.numero_documento_fiscal, move.hka_message)

    def test_never_sent_releases_the_number(self):
        refused = requests.exceptions.ConnectionError(
            MaxRetryError(None, '/', NewConnectionError(None, 'refused')))
        for exc in (requests.exceptions.ConnectTimeout('t'), refused):
            with self.subTest(exc=exc):
                before = self._next()
                _move, error = self._move_send(lambda *a, e=exc: self._client(side_effect=e))
                self.assertTrue(error)
                self.assertEqual(self._next(), before)

    def test_rejected_releases_the_number(self):
        before = self._next()
        _move, error = self._move_send(lambda *a: self._client(
            return_value=MagicMock(codigo='102', mensaje='rechazado', cufe=None, infoRuc=None)))
        self.assertTrue(error)
        self.assertEqual(self._next(), before)

    def test_download_failure_after_authorization_is_still_sent(self):
        # get_xml/pdf_document reconnect: that connection can fail once HKA has authorized.
        clients = [self._client(return_value=self._ok())]

        def get_client(*args):
            if clients:
                return clients.pop()
            raise UserError('Could not connect')
        before = int(self._next())
        move, error = self._move_send(get_client)
        self.assertFalse(error)
        self.assertEqual(move.hka_status, 'sent')
        self.assertEqual(move.hka_cufe, 'FE-1')
        self.assertEqual(int(self._next()), before + 1)

    def test_failure_before_saving_the_cufe_is_still_sent(self):
        before = int(self._next())
        with patch.object(type(self.env['account.move']), '_parse_hka_datetime', side_effect=ValueError('x')):
            move, error = self._move_send(lambda *a: self._client(return_value=self._ok()))
        self.assertFalse(error)
        self.assertEqual((move.hka_status, move.hka_cufe), ('sent', 'FE-1'))
        self.assertEqual(int(move.numero_documento_fiscal), before)
        self.assertEqual(int(self._next()), before + 1)

    def test_failure_after_saving_the_cufe_is_still_sent(self):
        before = int(self._next())
        with patch.object(type(self.env['account.move']), '_sync_cufe_to_pos_orders',
                          create=True, side_effect=ValueError('x')):
            move, error = self._move_send(lambda *a: self._client(return_value=self._ok()))
        self.assertFalse(error)
        self.assertEqual((move.hka_status, move.hka_cufe), ('sent', 'FE-1'))
        self.assertTrue(move.hka_fecha_recepcion_dgi)
        self.assertEqual(int(self._next()), before + 1)

    def test_success_code_without_cufe_is_a_failure(self):
        with patch.object(self.Service, 'get_client', return_value=self._client(
                return_value=MagicMock(codigo='201', mensaje='Error', cufe=None, infoRuc=None))):
            self.assertFalse(self.env['hka.service'].send_invoice(DOC)['success'])

    def test_timeout_setting(self):
        icp = self.env['ir.config_parameter'].sudo()
        for value, expected in ((False, 20), ('abc', 20), ('1', 20), ('45', 45)):
            icp.set_param('isfehka.request_timeout', value)
            with patch.object(hka_service_module.zeep, 'Client') as client:
                self.env['hka.service'].get_client()
            transport = client.call_args.kwargs['transport']
            self.assertEqual((transport.load_timeout, transport.operation_timeout), (expected, expected))

    def test_token_never_logged(self):
        with patch.object(self.Service, 'get_client', return_value=self._client(return_value=self._ok())), \
                self.assertLogs('odoo.addons.isfehka.models.hka_service', level='INFO') as logs:
            self.env['hka.service'].send_invoice(DOC)
        self.assertFalse(any(TOKEN in line for line in logs.output))

    def test_other_payment_description_length(self):
        info = self.env['account.move']._get_hka_forma_pago_info
        for name, expected in (('PayPal', 'Pago con PayPal'), ('X', 'Pago con X'),
                               ('PayPal en línea', 'PayPal en línea'),
                               (False, 'Otro metodo de pago'), ('  ', 'Otro metodo de pago'),
                               ('y' * 150, 'y' * 100)):
            self.assertEqual(info(payment_method_name=name, hka_payment_type='99'), ('99', expected))
        self.assertEqual(info(payment_method_name='PayPal', hka_payment_type='08'), ('08', ''))
