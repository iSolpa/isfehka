from odoo import models, fields, api, _
from odoo.exceptions import ValidationError, UserError
import re


def hka_receptor_issues(partner, is_cedula):
    """What stops HKA from accepting an invoice for ``partner``: list of short Spanish texts
    a cashier can act on, empty when the data is complete (#2358).

    Read-only mirror of account.move._validate_hka_data and _prepare_hka_client_data; keep the
    three in step. ``is_cedula`` is account.move._hka_cedula, passed in so the rule also runs
    outside Odoo (see the #2358 backtest)."""
    ruc = (partner.ruc or '').strip()
    tipo = partner.tipo_cliente_fe
    if ruc == 'CF':
        if tipo == '02':
            return []
        return [_('Está como «CF» pero le falta el Tipo Cliente FE: abra el cliente y presione Guardar')]

    issues = []
    if not partner.name:
        issues.append(_('Nombre o razón social'))
    # HKA rejects the whole document for a malformed e-mail ("correoElectronico1 es inválido").
    if partner.email and not re.fullmatch(r'[^@\s,;]+@[^@\s,;]+\.[^@\s,;.]+', partner.email.strip()):
        issues.append(_('Correo mal escrito (corríjalo o bórrelo)'))

    if not tipo:
        issues.append(_('Tipo Cliente FE'))
    if tipo == '04':
        if not ruc:
            issues.append(_('Número de pasaporte o identificación (va en el campo RUC)'))
        if not partner.tipo_identificacion:
            issues.append(_('Tipo de identificación extranjera'))
        if not partner.country_id:
            issues.append(_('País'))
        elif partner.tipo_identificacion == '01' and partner.country_id.code == 'PA':
            # HKA: "El campo paisExtranjero es requerido".
            if is_cedula(ruc):
                issues.append(_('Tiene cédula panameña: cambie Tipo Cliente FE a Consumidor Final'))
            else:
                issues.append(_('País del pasaporte (está como Panamá)'))
        if 'NT' in ruc.upper() and is_cedula(ruc):
            # HKA 1622: an NT number is a Panama taxpayer, never an Extranjero receiver.
            issues.append(_('El número es de un contribuyente panameño (NT): cambie Tipo Cliente FE a Contribuyente'))
        return issues

    if tipo == '02':
        # A consumidor final needs no RUC, DV, address or verification: HKA accepts it with the
        # name alone, and _validate_hka_data returns before raising for this type.
        return issues

    if not partner.tipo_contribuyente:
        issues.append(_('Tipo Contribuyente (Natural o Jurídico)'))
    if not ruc:
        issues.append(_('RUC o cédula'))
    elif not partner.ruc_verified:
        issues.append(_('RUC sin verificar: presione Verificar'))
    if not partner.dv:
        issues.append(_('DV (sale solo al verificar el RUC)'))
    if not partner.street:
        issues.append(_('Dirección (campo Calle)'))
    if not partner.state_id:
        issues.append(_('Provincia (campo Estado)'))
    if not partner.l10n_pa_distrito_id:
        issues.append(_('Distrito'))
    if not partner.l10n_pa_corregimiento_id:
        issues.append(_('Corregimiento'))
    return issues


class ResPartner(models.Model):
    _inherit = 'res.partner'

    country_id = fields.Many2one(
        'res.country',
        string='Country',
        default=lambda self: self.env.ref('base.pa', raise_if_not_found=False) or 172
    )

    ruc = fields.Char(
        string='RUC',
        help='Registro Único de Contribuyente'
    )
    dv = fields.Char(
        string='DV',
        help='Dígito Verificador'
    )
    tipo_contribuyente = fields.Selection([
        ('1', 'Natural'),
        ('2', 'Jurídico')
    ], string='Tipo de Contribuyente', default='1')
    
    tipo_cliente_fe = fields.Selection([
        ('01', 'Contribuyente'),
        ('02', 'Consumidor Final'),
        ('03', 'Gobierno'),
        ('04', 'Extranjero')
    ], string='Tipo de Cliente FE',
        help='Tipo de receptor de la Factura Electrónica')

    tipo_identificacion = fields.Selection([
        ('01', 'Pasaporte'),
        ('02', 'Número Tributario Extranjero'),
        ('99', 'Otro'),
    ], string='Tipo de Identificación Extranjera', default='01',
       help='Para receptores Extranjero (tipo de cliente FE 04): qué documento '
            'identifica al cliente. El número se captura en el campo RUC.')

    ruc_verified = fields.Boolean(
        string='RUC Verificado',
        default=False,
        readonly=False
    )
    ruc_verification_date = fields.Datetime(
        string='Fecha de Verificación',
        readonly=False
    )

    # Location Fields
    l10n_pa_distrito_id = fields.Many2one('res.distrito.pa', 'Distrito',
        domain="[('state_id', '=', state_id)]")
    l10n_pa_corregimiento_id = fields.Many2one('res.corregimiento.pa', 'Corregimiento',
        domain="[('distrito_id', '=', l10n_pa_distrito_id)]")
    codigo_ubicacion = fields.Char('Código de Ubicación', compute='_compute_codigo_ubicacion', store=True)

    @api.depends('state_id', 'l10n_pa_distrito_id', 'l10n_pa_corregimiento_id')
    def _compute_codigo_ubicacion(self):
        """Compute location code in format provincia-distrito-corregimiento"""
        for partner in self:
            if partner.state_id and partner.l10n_pa_distrito_id and partner.l10n_pa_corregimiento_id:
                partner.codigo_ubicacion = f"{partner.state_id.code}-{partner.l10n_pa_distrito_id.code}-{partner.l10n_pa_corregimiento_id.code}"
            else:
                partner.codigo_ubicacion = False

    @api.onchange('state_id')
    def _onchange_state_id(self):
        """Clear distrito and corregimiento when provincia changes"""
        self.l10n_pa_distrito_id = False
        self.l10n_pa_corregimiento_id = False

    @api.onchange('l10n_pa_distrito_id')
    def _onchange_distrito_id(self):
        """Clear corregimiento when distrito changes"""
        self.l10n_pa_corregimiento_id = False

    @api.onchange('country_id')
    def _onchange_country_id(self):
        """Set tipo_cliente_fe to Extranjero when country is not Panama"""
        if self.country_id and self.country_id.code != 'PA':
            self.tipo_cliente_fe = '04'  # Extranjero
        elif self.tipo_cliente_fe == '04':
            self.tipo_cliente_fe = '02'  # Default back to Consumidor Final

    @api.onchange('tipo_contribuyente', 'ruc')
    def _onchange_contribuyente_data(self):
        """Update tipo_cliente_fe when tipo_contribuyente or RUC changes"""
        if self.tipo_cliente_fe == '04':
            return
        if self.tipo_contribuyente == '2' or (self.tipo_contribuyente == '1' and self.ruc):
            self.tipo_cliente_fe = '01'  # Contribuyente
        elif self.tipo_cliente_fe == '01':
            self.tipo_cliente_fe = '02'  # Default back to Consumidor Final

    @api.constrains('ruc', 'tipo_cliente_fe')
    def _check_ruc_format(self):
        """Check RUC format, allowing special case for Consumidor Final"""
        for partner in self:
            if partner.ruc:
                if partner.ruc == 'CF':  # Special case for Consumidor Final
                    continue
                if partner.tipo_cliente_fe == '04':
                    # Foreign ID (passport / foreign tax number): letters allowed.
                    ext_clean = partner.ruc.replace('-', '').replace(' ', '')
                    if not ext_clean.isalnum() or len(ext_clean) > 20:
                        raise ValidationError(_('La identificación extranjera debe ser alfanumérica '
                                                '(letras, números, guiones), máximo 20 caracteres'))
                    continue
                # Cedulas with letters (E-, PE-, N-, AV, PI, NT) are valid Panama IDs (#2183).
                if self.env['account.move']._hka_cedula(partner.ruc):
                    continue
                # Remove hyphens and spaces for validation
                ruc_clean = partner.ruc.replace('-', '').replace(' ', '')
                # Extract the base RUC number (before any hyphens)
                base_ruc = ruc_clean.split('-')[0] if '-' in partner.ruc else ruc_clean
                if not base_ruc.isdigit():
                    raise ValidationError(_('El RUC debe contener solo números, guiones y espacios'))
                if len(base_ruc) < 1 or len(base_ruc) > 20:
                    raise ValidationError(_('El número base del RUC debe tener entre 1 y 20 dígitos'))

    def hka_pos_missing_data(self):
        """Called by the POS before charging an invoiced order. Never writes."""
        self.ensure_one()
        return hka_receptor_issues(self, self.env['account.move']._hka_cedula)

    def action_verify_ruc(self):
        """Verify RUC with HKA service"""
        self.ensure_one()
        
        # Skip verification for Consumidor Final
        if self.ruc == 'CF':  
            self.write({
                'ruc_verified': True,
                'ruc_verification_date': fields.Datetime.now(),
                'dv': '00',
                'tipo_cliente_fe': '02',
            })
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': _('Éxito'),
                    'message': _('Cliente Consumidor Final verificado'),
                    'type': 'success',
                }
            }

        # Skip verification for Extranjero
        if self.tipo_cliente_fe == '04':
            self.write({
                'ruc_verified': True,
                'ruc_verification_date': fields.Datetime.now(),
                'dv': '00',  # Not applicable for foreign clients
            })
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': _('Éxito'),
                    'message': _('Cliente Extranjero verificado'),
                    'type': 'success',
                }
            }

        if not self.ruc or not self.tipo_contribuyente:
            raise UserError(_('Por favor ingrese el RUC y tipo de contribuyente'))

        company = self.company_id or self.env.company
        hka_service = self.env['hka.service'].with_company(company)
        result = hka_service.verify_ruc(self.ruc, self.tipo_contribuyente)

        if result['success']:
            self.write({
                'ruc_verified': True,
                'ruc_verification_date': fields.Datetime.now(),
                'dv': result['data'].get('dv', ''),
            })
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': _('Éxito'),
                    'message': _('RUC verificado exitosamente'),
                    'type': 'success',
                }
            }
        else:
            raise UserError(result['message'])

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get('ruc'):
                vals['ruc'] = vals['ruc'].strip()
        return super().create(vals_list)

    def write(self, vals):
        if vals.get('ruc'):
            vals['ruc'] = vals['ruc'].strip()
            # Only reset verification fields if they're not being explicitly set
            if 'ruc_verified' not in vals:
                vals['ruc_verified'] = False
            if 'ruc_verification_date' not in vals:
                vals['ruc_verification_date'] = False
        return super().write(vals) 
