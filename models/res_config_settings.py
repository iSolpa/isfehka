from odoo import models, fields, api, _
from odoo.exceptions import ValidationError

class ResConfigSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    # HKA Fields
    isfehka_token_empresa = fields.Char(
        string='HKA Token Empresa',
        config_parameter='isfehka.token_empresa'
    )
    isfehka_token_password = fields.Char(
        string='HKA Token Password',
        config_parameter='isfehka.token_password'
    )
    isfehka_wsdl_url = fields.Char(
        string='HKA WSDL URL',
        config_parameter='isfehka.wsdl_url'
    )
    isfehka_test_mode = fields.Boolean(
        string='Test Mode',
        config_parameter='isfehka.test_mode'
    )
    
    isfehka_auto_send_on_post = fields.Boolean(
        related='company_id.hka_auto_send_on_post',
        string='Enviar a HKA al Confirmar',
        readonly=False,
        help='Enviar automáticamente facturas de cliente a HKA al confirmarlas.')

    isfehka_default_tipo_documento = fields.Selection(
        related='company_id.hka_default_tipo_documento',
        string='Tipo de Documento por Defecto',
        readonly=False,
        help='Tipo de documento por defecto para facturas electrónicas de esta compañía')
    
    # No config_parameter on purpose: the generic settings code would write back whatever the page
    # was showing, and invoices move the counter by SQL while the page is open (#2538).
    isfehka_next_number = fields.Char(
        string='Próximo Número Fiscal HKA',
        help='Próximo número de documento fiscal a utilizar (10 dígitos). '
             'Debe ser mayor que cualquier número ya utilizado en el sistema HKA.'
    )
    # What the page was showing when it opened: tells "not touched" from "typed a lower number".
    isfehka_next_number_loaded = fields.Char(string='Número fiscal al abrir la página')

    @api.constrains('isfehka_next_number')
    def _check_isfehka_next_number(self):
        """Format only. The comparison with the live counter is in set_values, under a lock."""
        for record in self:
            number = record.isfehka_next_number
            if not number:
                continue
            if not (number.isascii() and number.isdigit()):
                raise ValidationError(_('El número fiscal debe contener solo dígitos.'))
            if len(number) != 10:
                raise ValidationError(_('El número fiscal debe tener exactamente 10 dígitos.'))
            if int(number) < 1:
                raise ValidationError(_('El número fiscal debe ser mayor que 0.'))

    def _isfehka_read_next_number(self, lock=False):
        """The counter as it is in the database. get_param() is cached and invoices bypass that cache."""
        ICP = self.env['ir.config_parameter'].sudo()
        ICP.flush_model(['key', 'value'])
        self.env.cr.execute(
            "SELECT value FROM ir_config_parameter WHERE key = 'isfehka.next_number'"
            + (" FOR UPDATE" if lock else ""))
        row = self.env.cr.fetchone()
        return row[0] if row else False

    def _isfehka_save_next_number(self):
        """Write the counter only if the user changed it, and never downwards."""
        self.ensure_one()
        number = self.isfehka_next_number
        if number and number == self.isfehka_next_number_loaded:
            return  # not touched: no write and no lock, a sale may be taking a number right now
        if not number:
            raise ValidationError(_('El próximo número fiscal no puede quedar vacío.'))
        current = self._isfehka_read_next_number(lock=True)
        if number == current:
            return
        if current and int(number) < int(current):
            raise ValidationError(_(
                'El próximo número fiscal no puede bajar: ya va por %(current)s y se intentó guardar %(number)s. '
                'Recargue la página de Ajustes y vuelva a intentarlo.', current=current, number=number))
        ICP = self.env['ir.config_parameter'].sudo()
        ICP.invalidate_model(['value'])  # set_param compares with the record cache
        ICP.set_param('isfehka.next_number', number)

    @api.model
    def get_values(self):
        res = super(ResConfigSettings, self).get_values()
        ICP = self.env['ir.config_parameter'].sudo()
        next_number = self._isfehka_read_next_number()
        res.update(
            isfehka_token_empresa=ICP.get_param('isfehka.token_empresa'),
            isfehka_token_password=ICP.get_param('isfehka.token_password'),
            isfehka_wsdl_url=ICP.get_param('isfehka.wsdl_url'),
            isfehka_test_mode=ICP.get_param('isfehka.test_mode', 'False').lower() == 'true',
            isfehka_next_number=next_number or '0000000001',
            isfehka_next_number_loaded=next_number,
        )
        return res

    def set_values(self):
        super(ResConfigSettings, self).set_values()
        ICP = self.env['ir.config_parameter'].sudo()
        ICP.set_param('isfehka.token_empresa', self.isfehka_token_empresa)
        ICP.set_param('isfehka.token_password', self.isfehka_token_password)
        ICP.set_param('isfehka.wsdl_url', self.isfehka_wsdl_url)
        ICP.set_param('isfehka.test_mode', str(self.isfehka_test_mode)) 
        self._isfehka_save_next_number()
