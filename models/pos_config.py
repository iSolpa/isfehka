from odoo import models, fields, api, _
from odoo.exceptions import ValidationError

class PosConfig(models.Model):
    _inherit = 'pos.config'

    hka_pos_code = fields.Char(
        string='HKA POS Code',
        default='001',
        help='Point of Sale code for HKA integration (3 digits)'
    )

    use_hka_pdf_receipt = fields.Boolean(
        string='Use HKA PDF Receipt',
        default=False,
        help='When enabled, the POS will use the PDF receipt from HKA instead of the default receipt format'
    )

    hka_tipo_documento = fields.Selection([
        ('01', 'Factura de Operación Interna'),
        ('02', 'Factura de Importación'),
        ('03', 'Factura de Exportación'),
        ('04', 'Nota de Crédito'),
        ('05', 'Nota de Débito'),
        ('06', 'Nota de Crédito Genérica'),
        ('07', 'Nota de Débito Genérica'),
        ('08', 'Factura de Zona Franca'),
        ('09', 'Factura de Reembolso')
    ], string='Tipo de Documento por Defecto', default='01', required=True,
        help='Tipo de documento por defecto para facturas generadas desde este punto de venta')

    hka_naturaleza_operacion = fields.Selection([
        ('01', 'Venta'),
        ('02', 'Exportación'),
        ('03', 'Transferencia'),
        ('04', 'Devolución')
    ], string='Naturaleza de Operación por Defecto', default='01', required=True,
        help='Naturaleza de operación por defecto para facturas generadas desde este punto de venta')

    hka_check_partner_data = fields.Boolean(
        string='Revisar datos del cliente antes de cobrar',
        default=False,
        help='Si la orden lleva factura y al cliente le faltan datos para la factura '
             'electrónica, la caja no deja cobrar y dice qué falta. No aplica a devoluciones '
             'y, sin conexión con el servidor, deja pasar la venta.'
    )

    @api.constrains('hka_pos_code')
    def _check_hka_pos_code(self):
        for config in self:
            if config.hka_pos_code and (not config.hka_pos_code.isdigit() or len(config.hka_pos_code) != 3):
                raise ValidationError(_('HKA POS Code must be exactly 3 digits'))