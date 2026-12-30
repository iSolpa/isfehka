from odoo.exceptions import ValidationError
from odoo.tests import Form, TransactionCase, tagged

KEY = 'isfehka.next_number'


@tagged('post_install', '-at_install')
class TestSettingsCounter(TransactionCase):
    """Saving Settings never moves the fiscal counter back to a used number (#2538)."""

    def setUp(self):
        super().setUp()
        self.icp = self.env['ir.config_parameter'].sudo()
        self.icp.set_param(KEY, '0000000162')
        self.env.flush_all()
        self.icp.get_param(KEY)  # warm the ormcache, as an open Settings page does

    def _issue(self, value='0000000163'):
        """What an invoice does: SQL, without touching any cache. A new request starts afterwards."""
        self.env.cr.execute("UPDATE ir_config_parameter SET value=%s WHERE key=%s", [value, KEY])
        self.env.invalidate_all()

    def _db(self):
        self.env.flush_all()
        self.env.cr.execute("SELECT value FROM ir_config_parameter WHERE key=%s", [KEY])
        row = self.env.cr.fetchone()
        return row and row[0]

    def _page(self):
        return Form(self.env['res.config.settings'])

    def test_page_opened_after_issuing(self):
        self._issue()
        page = self._page()
        self.assertEqual(page.isfehka_next_number, '0000000163')
        page.save().execute()
        self.assertEqual(self._db(), '0000000163')

    def test_page_opened_before_issuing_stale_cache(self):
        page = self._page()
        self._issue()
        page.save().execute()
        self.assertEqual(self._db(), '0000000163')

    def test_page_opened_before_issuing_fresh_cache(self):
        page = self._page()
        self._issue()
        self.env.registry.clear_cache('stable')
        page.save().execute()
        self.assertEqual(self._db(), '0000000163')

    def test_issued_between_save_and_execute(self):
        settings = self._page().save()
        self._issue()
        settings.execute()
        self.assertEqual(self._db(), '0000000163')

    def test_other_setting_saves_from_a_stale_page(self):
        page = self._page()
        self._issue()
        page.isfehka_wsdl_url = 'https://example.invalid/other?wsdl'
        page.save().execute()
        self.assertEqual(self.icp.get_param('isfehka.wsdl_url'), 'https://example.invalid/other?wsdl')
        self.assertEqual(self._db(), '0000000163')

    def test_number_released_while_page_open(self):
        self._issue()
        page = self._page()
        self._issue('0000000162')  # HKA rejected the document: its number went back to the pool
        page.save().execute()
        self.assertEqual(self._db(), '0000000162')

    def test_raise_on_purpose(self):
        self._issue()
        page = self._page()
        page.isfehka_next_number = '0000000200'
        page.save().execute()
        self.assertEqual(self._db(), '0000000200')
        self.assertEqual(self.icp.get_param(KEY), '0000000200')

    def test_lower_is_rejected(self):
        self._issue()
        page = self._page()
        page.isfehka_next_number = '0000000162'
        settings = page.save()
        with self.assertRaises(ValidationError):
            settings.execute()
        self.assertEqual(self._db(), '0000000163')

    def test_raise_overtaken_by_sales_is_rejected(self):
        page = self._page()
        page.isfehka_next_number = '0000000165'
        settings = page.save()
        self._issue('0000000170')
        with self.assertRaises(ValidationError):
            settings.execute()
        self.assertEqual(self._db(), '0000000170')

    def test_blank_is_rejected(self):
        page = self._page()
        page.isfehka_next_number = False
        settings = page.save()
        with self.assertRaises(ValidationError):
            settings.execute()
        self.assertEqual(self._db(), '0000000162')

    def test_bad_format_is_rejected(self):
        for bad in ('163', '00000001A3', '0000000000'):
            with self.subTest(bad), self.assertRaises(ValidationError):
                self.env['res.config.settings'].create({'isfehka_next_number': bad})

    def test_first_setup_creates_the_counter(self):
        self.icp.search([('key', '=', KEY)]).unlink()
        self._page().save().execute()
        self.assertEqual(self._db(), '0000000001')
