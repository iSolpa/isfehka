import logging
from unittest.mock import MagicMock, patch

import requests

from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.exceptions import UserError
from odoo.tests import tagged

from odoo.addons.isfehka.models import hka_service as hka_service_module
from odoo.addons.isfehka.models.hka_service import HKATimeoutError

TOKEN = 'secret_token_empresa_2355'


@tagged('post_install', '-at_install')
class TestHkaTimeout(AccountTestInvoicingCommon):
    """HKA call timeout + credential masking (#2355). No test reaches HKA."""

    @classmethod
    def setUpClass(cls, chart_template_ref=None):
        super().setUpClass(chart_template_ref=chart_template_ref)
        cls.env.user.groups_id |= cls.env.ref('isfehka.group_isfehka_manager')
        cls.config = cls.env['isfehka.configuration'].create({
            'name': 'Timeout test',
            'token_empresa': TOKEN,
            'token_password': 'secret_password_2355',
            'wsdl_url': 'https://example.invalid/Service.svc?singleWsdl',
            'next_number': '0000000100',
            'request_timeout': 7,
        })
        cls.env.company.hka_configuration_id = cls.config

    def _service(self):
        return self.env['hka.service'].with_company(self.env.company)

    def test_default_timeout_is_20(self):
        config = self.env['isfehka.configuration'].create({
            'name': 'Default', 'token_empresa': 'a', 'token_password': 'b'})
        self.assertEqual(config.request_timeout, 20)

    def test_client_uses_configured_timeout(self):
        with patch.object(hka_service_module.zeep, 'Client') as client:
            self._service().get_client()
        transport = client.call_args.kwargs['transport']
        self.assertEqual(transport.load_timeout, 7)
        self.assertEqual(transport.operation_timeout, 7)

    def _send_with_side_effect(self, exc):
        client = MagicMock()
        client.service.Enviar.side_effect = exc
        Service = type(self.env['hka.service'])
        with patch.object(Service, 'get_client', return_value=client):
            return self._service().send_invoice({'documento': {}}, skip_documents=True)

    def test_read_timeout_raises_hka_timeout(self):
        with self.assertRaises(HKATimeoutError):
            self._send_with_side_effect(requests.exceptions.ReadTimeout('read timed out'))

    def test_connect_timeout_is_a_plain_failure(self):
        # Nothing reached HKA: the normal failure path (number released) applies.
        with self.assertRaises(UserError) as ctx:
            self._send_with_side_effect(requests.exceptions.ConnectTimeout('connect timed out'))
        self.assertNotIsInstance(ctx.exception, HKATimeoutError)

    def test_token_never_logged(self):
        client = MagicMock()
        client.service.Enviar.return_value = MagicMock(codigo='200', mensaje='ok')
        Service = type(self.env['hka.service'])
        with patch.object(Service, 'get_client', return_value=client), \
                self.assertLogs('odoo.addons.isfehka.models.hka_service', level=logging.INFO) as logs:
            self._service().send_invoice({'documento': {}}, skip_documents=True)
        self.assertTrue(logs.output)
        self.assertFalse(any(TOKEN in line for line in logs.output))

    def _send_response(self, response):
        client = MagicMock()
        client.service.Enviar.return_value = response
        Service = type(self.env['hka.service'])
        with patch.object(Service, 'get_client', return_value=client):
            return self._service().send_invoice({'documento': {}}, skip_documents=True)

    def test_code_201_without_cufe_is_a_failure(self):
        # Real HKA answer on 2026-12-13 (#2355), which used to be stored as 'sent'.
        result = self._send_response(MagicMock(
            codigo='201', resultado='error', mensaje='Error al procesar solicitud.', cufe=None, qr=None))
        self.assertFalse(result['success'])
        self.assertIn('201', result['message'])
        self.assertIn('CUFE', result['message'])

    def test_code_200_with_empty_cufe_is_a_failure(self):
        result = self._send_response(MagicMock(codigo='200', mensaje='ok', cufe='', qr=''))
        self.assertFalse(result['success'])

    def test_code_200_with_cufe_is_a_success(self):
        result = self._send_response(MagicMock(codigo='200', mensaje='ok', cufe='FE01200000', qr='https://qr',
                                               infoRuc=None))
        self.assertTrue(result['success'])
        self.assertEqual(result['data']['cufe'], 'FE01200000')

    def test_timeout_keeps_fiscal_number_on_invoice(self):
        move = self.env['account.move'].create({
            'move_type': 'out_invoice',
            'partner_id': self.partner_a.id,
            'invoice_line_ids': [(0, 0, {'name': 'x', 'quantity': 1, 'price_unit': 10})],
        })
        Move = type(move)
        Service = type(self.env['hka.service'])
        Config = type(self.config)
        cr = self.env.cr
        with patch.object(Move, '_validate_hka_data', return_value=True), \
                patch.object(Move, '_get_hka_configuration', return_value=self.config), \
                patch.object(Move, '_prepare_hka_data', return_value={'documento': {}}), \
                patch.object(Service, 'send_invoice', side_effect=HKATimeoutError('HKA no respondió en 7 segundos.')), \
                patch.object(Config, 'release_reserved_number') as release, \
                patch.object(cr, 'commit'), patch.object(cr, 'rollback'), \
                patch.object(Config, 'get_and_increment_next_number', return_value='0000000100'):
            # Not assertRaises: Odoo's version rolls back to a savepoint, which would undo
            # the very writes checked below.
            error = None
            try:
                move._send_to_hka()
            except UserError as e:
                error = e
        self.assertTrue(error)
        release.assert_not_called()
        self.assertEqual(move.hka_status, 'error')
        self.assertEqual(move.numero_documento_fiscal, '0000000100')
        self.assertIn('0000000100', move.hka_message)
