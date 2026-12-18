import logging

from odoo import models, fields, api, _
from odoo.exceptions import ValidationError, UserError

_logger = logging.getLogger(__name__)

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

    @api.model
    def _isfehka_is_not_registered(self, result):
        """HKA/DGI answer for a RUC unknown under the tipoRuc sent (codigo 102,
        mensaje '|0640 - CONTRIBUYENTE NO INSCRITO|')."""
        return '0640' in str(result.get('message') or '')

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

        hka_service = self.env['hka.service']
        tipo = self.tipo_contribuyente
        result = hka_service.verify_ruc(self.ruc, tipo)
        if not result['success'] and self._isfehka_is_not_registered(result):
            # "0640 CONTRIBUYENTE NO INSCRITO" also means "not registered with THIS
            # tipoRuc": a company stored as Natural (or the reverse) fails with a valid
            # RUC. Try the other type once and keep it if DGI accepts it (#2414).
            other = '2' if tipo == '1' else '1'
            retry = hka_service.verify_ruc(self.ruc, other)
            if retry['success']:
                _logger.info('isfehka: RUC %s of partner %s verified as tipoRuc %s (was %s)',
                             self.ruc, self.id, other, tipo)
                result, tipo = retry, other

        if result['success']:
            vals = {
                'ruc_verified': True,
                'ruc_verification_date': fields.Datetime.now(),
                'dv': result['data'].get('dv', ''),
            }
            if tipo != self.tipo_contribuyente:
                vals['tipo_contribuyente'] = tipo
                vals['tipo_cliente_fe'] = '01'
            elif not self.tipo_cliente_fe:
                vals['tipo_cliente_fe'] = '01'
            self.write(vals)
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': _('Éxito'),
                    'message': _('RUC verificado exitosamente'),
                    'type': 'success',
                }
            }
        if self._isfehka_is_not_registered(result):
            raise UserError(_('%(msg)s\nSe consultó el RUC %(ruc)s como Natural y como Jurídico y la DGI '
                              'no lo reconoce con ninguno. Revise el RUC contra la constancia de la DGI.',
                              msg=(result['message'] or '').strip(' |\r\n'), ruc=self.ruc))
        raise UserError(result['message'])

    # --- FE defaults for contacts created/edited outside the form (#2414) ---------
    # The onchanges above only run in the form view. A contact created by RPC/import
    # kept tipo_contribuyente='1' (the default) and an empty tipo_cliente_fe, so an
    # S.A./INC. was verified as Natural and DGI answered "0640 CONTRIBUYENTE NO INSCRITO".
    # The form always sends both fields, so these only fill what the caller left out.

    _FE_TRIGGER_FIELDS = ('ruc', 'tipo_contribuyente', 'is_company', 'company_type', 'country_id')

    @api.model
    def _isfehka_vals_is_company(self, vals, default=False):
        if 'company_type' in vals:
            return vals['company_type'] == 'company'
        if 'is_company' in vals:
            return bool(vals['is_company'])
        return default

    @api.model
    def _isfehka_infer_tipo_contribuyente(self, is_company, ruc):
        """'2' (Jurídico) for a company whose RUC is not a personal cedula, else '1'."""
        if not is_company:
            return '1'
        if ruc and self.env['account.move']._hka_cedula(ruc):
            return '1'  # persona natural con aviso de operación: RUC = cédula
        return '2'

    @api.model
    def _isfehka_derive_tipo_cliente_fe(self, tipo_contribuyente, ruc, country, current=False):
        """Same rule as _onchange_country_id + _onchange_contribuyente_data."""
        if country and country.code != 'PA':
            return '04'
        if current == '04':
            return current
        if ruc == 'CF':
            return '02'
        if tipo_contribuyente == '2' or ruc:
            return '01'
        return current

    @api.model_create_multi
    def create(self, vals_list):
        default_country = self._fields['country_id'].default(self) if self._fields['country_id'].default else False
        for vals in vals_list:
            if vals.get('ruc'):
                vals['ruc'] = vals['ruc'].strip()
            ruc = vals.get('ruc') or False
            if 'tipo_contribuyente' not in vals and self._isfehka_vals_is_company(vals):
                vals['tipo_contribuyente'] = self._isfehka_infer_tipo_contribuyente(True, ruc)
            if 'tipo_cliente_fe' not in vals:
                country = (self.env['res.country'].browse(vals['country_id']) if vals.get('country_id')
                           else (default_country if 'country_id' not in vals else False))
                if isinstance(country, int):
                    country = self.env['res.country'].browse(country)
                tipo = vals.get('tipo_contribuyente') or self._fields['tipo_contribuyente'].default(self)
                derived = self._isfehka_derive_tipo_cliente_fe(tipo, ruc, country)
                if derived:
                    vals['tipo_cliente_fe'] = derived
        return super().create(vals_list)

    def write(self, vals):
        if vals.get('ruc'):
            vals['ruc'] = vals['ruc'].strip()
            # Only reset verification fields if they're not being explicitly set
            if 'ruc_verified' not in vals:
                vals['ruc_verified'] = False
            if 'ruc_verification_date' not in vals:
                vals['ruc_verification_date'] = False
        # The core write may consume keys of ``vals`` (is_company...): keep our own copy.
        orig_vals = dict(vals)
        res = super().write(vals)
        if any(f in orig_vals for f in self._FE_TRIGGER_FIELDS) and not self.env.context.get('isfehka_no_fe_defaults'):
            self._isfehka_fill_fe_defaults(orig_vals)
        return res

    def _isfehka_fill_fe_defaults(self, vals):
        """After a write that did not set them explicitly, fill tipo_contribuyente /
        tipo_cliente_fe per record. Never overrides an explicit value in ``vals``,
        never touches a verified RUC's tipo_contribuyente."""
        for partner in self:
            upd = {}
            # Judge by the record, not by vals: the core may write is_company in a
            # separate call from ruc. Only ever upgrades Natural -> Jurídico, for an
            # unverified company whose RUC is not a cedula.
            if ('tipo_contribuyente' not in vals and partner.is_company
                    and partner.tipo_contribuyente == '1' and not partner.ruc_verified
                    and any(f in vals for f in ('ruc', 'is_company', 'company_type'))
                    and self._isfehka_infer_tipo_contribuyente(True, partner.ruc) == '2'):
                upd['tipo_contribuyente'] = '2'
            if 'tipo_cliente_fe' not in vals:
                tipo = upd.get('tipo_contribuyente', partner.tipo_contribuyente)
                derived = self._isfehka_derive_tipo_cliente_fe(
                    tipo, partner.ruc, partner.country_id, partner.tipo_cliente_fe)
                if derived and derived != partner.tipo_cliente_fe and (
                        not partner.tipo_cliente_fe or derived == '04'):
                    upd['tipo_cliente_fe'] = derived
            if upd:
                super(ResPartner, partner.with_context(isfehka_no_fe_defaults=True)).write(upd)

