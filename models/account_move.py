from odoo import models, fields, api, _
from odoo.exceptions import UserError, ValidationError
from .hka_service import HKAUnknownOutcomeError
from datetime import datetime, timedelta
import pytz
import base64
from markupsafe import Markup
import logging

_logger = logging.getLogger(__name__)

class AccountMove(models.Model):
    _inherit = 'account.move'

    # HKA Fields
    hka_status = fields.Selection([
        ('draft', 'Borrador'),
        ('sent', 'Enviado'),
        ('cancelled', 'Anulado'),
        ('error', 'Error')
    ], string='Estado HKA', default='draft', tracking=True, copy=False)

    hka_cufe = fields.Char(
        string='CUFE',
        readonly=True,
        copy=False,
        help='Código Único de Factura Electrónica'
    )
    
    hka_qr = fields.Text(
        string='QR Code',
        readonly=True,
        copy=False,
        help='QR Code oficial de DGI para verificación de CUFE'
    )
    
    hka_nro_protocolo_autorizacion = fields.Char(
        string='Número de Protocolo de Autorización',
        readonly=True,
        copy=False,
        help='Número de protocolo de autorización de DGI'
    )
    
    hka_fecha_recepcion_dgi = fields.Datetime(
        string='Fecha de Recepción DGI',
        readonly=True,
        copy=False,
        help='Fecha de autorización ante la DGI'
    )

    hka_pdf = fields.Binary(
        string='PDF HKA',
        readonly=True,
        attachment=True,
        copy=False,
        help='PDF del documento fiscal'
    )

    hka_pdf_filename = fields.Char(
        string='Nombre PDF HKA',
        readonly=True,
        copy=False
    )

    hka_xml = fields.Binary(
        string='XML HKA',
        readonly=True,
        attachment=True,
        copy=False,
        help='XML del documento fiscal'
    )

    hka_xml_filename = fields.Char(
        string='Nombre XML HKA',
        readonly=True,
        copy=False
    )

    numero_documento_fiscal = fields.Char(
        string='Número Documento Fiscal',
        readonly=True,
        size=10,
        copy=False,
        help='Número del documento fiscal asignado por HKA'
    )

    hka_message = fields.Text(
        string='Mensaje HKA',
        readonly=True,
        copy=False
    )

    @api.model
    def _default_tipo_documento(self):
        move_type = self.env.context.get('default_move_type', 'entry')
        if move_type not in ('out_invoice', 'out_refund'):
            return False
        company_id = self.env.context.get('default_company_id') or self.env.company.id
        company = self.env['res.company'].browse(company_id)
        return company.hka_default_tipo_documento or '01'

    @api.model
    def _default_naturaleza_operacion(self):
        move_type = self.env.context.get('default_move_type', 'entry')
        if move_type not in ('out_invoice', 'out_refund'):
            return False
        return '01'

    tipo_documento = fields.Selection([
        ('01', 'Factura de Operación Interna'),
        ('02', 'Factura de Importación'),
        ('03', 'Factura de Exportación'),
        ('04', 'Nota de Crédito'),
        ('05', 'Nota de Débito'),
        ('06', 'Nota de Crédito Genérica'),
        ('07', 'Nota de Débito Genérica'),
        ('08', 'Factura de Zona Franca'),
        ('09', 'Factura de Reembolso')
    ], string='Tipo de Documento',
       default=lambda self: self._default_tipo_documento())

    naturaleza_operacion = fields.Selection([
        ('01', 'Venta'),
        ('02', 'Exportación'),
        ('03', 'Transferencia'),
        ('04', 'Devolución')
    ], string='Naturaleza de Operación',
       default=lambda self: self._default_naturaleza_operacion())

    motivo_anulacion = fields.Text(
        string='Motivo de Anulación',
        copy=False,
        help='Razón por la cual se anula el documento'
    )

    def _post(self, soft=True):
        """Override _post to optionally auto-send customer invoices to HKA.
        
        When hka_auto_send_on_post is enabled on the company, customer invoices
        are automatically sent to HKA after posting. This covers:
        - POS invoices (tipo_documento/naturaleza set from POS config)
        - Subscription renewals
        - Any other automated invoicing flow
        """
        moves = self
        if not self.env.context.get('isfehka_skip_precheck'):
            blocked = self._hka_precheck_blocked(soft)
            if blocked:
                if self.env.context.get('recurring_automatic'):
                    # Subscription cron: an exception here is rolled back together with any
                    # note we leave, and the cron then skips the contract silently while the
                    # draft exists. So keep these drafts unposted, say why on the invoice and
                    # let the contract stay in payment exception (#2414).
                    for move, errors in blocked:
                        move._hka_precheck_annotate(errors)
                    moves = self - self.browse([m.id for m, _e in blocked])
                else:
                    raise UserError(self._hka_precheck_message(blocked))
        res = super(AccountMove, moves)._post(soft)
        for move in res.filtered(lambda m: m._hka_should_auto_send()):
            # For POS invoices, apply tipo_documento/naturaleza from POS config
            if hasattr(move, 'pos_order_ids') and move.pos_order_ids:
                pos_order = move.pos_order_ids[0]
                if pos_order.config_id:
                    vals = {}
                    if pos_order.amount_total < 0:
                        vals['tipo_documento'] = '04'
                        vals['naturaleza_operacion'] = '04'
                    else:
                        if pos_order.config_id.hka_tipo_documento:
                            vals['tipo_documento'] = pos_order.config_id.hka_tipo_documento
                        if pos_order.config_id.hka_naturaleza_operacion:
                            vals['naturaleza_operacion'] = pos_order.config_id.hka_naturaleza_operacion
                    if vals:
                        move.write(vals)
            try:
                move._send_to_hka()
            except Exception as e:
                _logger.warning('Auto-send to HKA failed for %s: %s', move.name or move.id, e)
                move.write({
                    'hka_status': 'error',
                    'hka_message': str(e),
                })
        return res

    # --- FE pre-check before posting (#2414) -----------------------------------------
    # _validate_hka_data used to run only inside _send_to_hka, AFTER super()._post: an
    # invoice whose customer lacked provincia/distrito/corregimiento got posted, HKA
    # rejected it, and it stayed posted without CUFE (INV/2026/00136). The same check now
    # runs before posting for every invoice that would be auto-sent. POS invoices are
    # excluded: a POS sale must never be blocked (Talamanca), and _send_to_hka already
    # keeps the sale when the FE fails.

    def _hka_should_auto_send(self):
        self.ensure_one()
        return (self.move_type in ('out_invoice', 'out_refund')
                and self.hka_status != 'sent'
                and self.company_id.hka_auto_send_on_post
                and self.tipo_documento)

    def _hka_is_pos_invoice(self):
        self.ensure_one()
        return bool('pos_order_ids' in self._fields and self.pos_order_ids)

    def _hka_precheck_blocked(self, soft=True):
        """[(move, [errors])] for the drafts in self that would be posted now, then
        auto-sent to HKA, and that HKA would refuse for missing data."""
        today = fields.Date.context_today(self)
        blocked = []
        for move in self:
            if move.state != 'draft' or not move._hka_should_auto_send() or move._hka_is_pos_invoice():
                continue
            if soft and move.date and move.date > today:
                continue  # becomes auto_post; checked again when the cron posts it
            errors = move._hka_validation_errors()
            if errors:
                blocked.append((move, errors))
        return blocked

    def _hka_precheck_message(self, blocked):
        parts = []
        for move, errors in blocked:
            label = move.name if move.name and move.name != '/' else _('Factura borrador (id %s)', move.id)
            parts.append(_('%(inv)s — cliente %(partner)s:', inv=label, partner=move.partner_id.display_name)
                         + '\n' + '\n'.join('  • %s' % e for e in errors))
        return _('No se puede confirmar: la factura electrónica sería rechazada por HKA y quedaría '
                 'publicada sin CUFE. Corrija el contacto y vuelva a confirmar.') + '\n\n' + '\n\n'.join(parts)

    def _hka_precheck_annotate(self, errors):
        self.ensure_one()
        text = _('Factura no confirmada: la factura electrónica sería rechazada por HKA.') + '\n' + '\n'.join(errors)
        self.write({'hka_status': 'error', 'hka_message': text})
        self.message_post(body=Markup('<p>%s</p><ul>%s</ul>') % (
            _('Factura no confirmada automáticamente: la factura electrónica sería rechazada por HKA. '
              'Corrija el contacto y confírmela a mano.'),
            Markup('').join(Markup('<li>%s</li>') % e for e in errors)))
        _logger.warning('isfehka pre-check kept %s in draft: %s', self.id, '; '.join(map(str, errors)))

    @api.model
    def _parse_hka_datetime(self, value):
        """HKA ISO timestamp -> naive UTC, which is what an Odoo Datetime field stores.

        Dropping tzinfo without converting stored Panama wall-clock time in a UTC
        field, so everything reading it was 5 hours off (#2004). A value with no
        offset is Panama time.
        """
        if not value:
            return False
        try:
            parsed = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        except (ValueError, AttributeError) as e:
            _logger.warning("Could not parse HKA datetime '%s': %s", value, e)
            return False
        if parsed.tzinfo is None:
            parsed = pytz.timezone('America/Panama').localize(parsed)
        return parsed.astimezone(pytz.utc).replace(tzinfo=None)

    def _send_to_hka(self):
        """Send invoice to HKA"""
        self.ensure_one()
        if self.hka_status == 'sent':
            raise UserError(_('Esta factura ya ha sido enviada a HKA'))

        # Validate required data before sending
        self._validate_hka_data()

        # Get the next fiscal number if needed. Track what THIS call reserved so a failed
        # send can return it to the pool (see _release_fiscal_number) instead of leaving a
        # gap in the DGI sequence.
        reserved_fiscal_number = False
        if not self.numero_documento_fiscal:
            reserved_fiscal_number = self._get_next_fiscal_number()
            if not reserved_fiscal_number:
                raise UserError(_('No se pudo obtener el próximo número fiscal.'))
            self.numero_documento_fiscal = reserved_fiscal_number

        accepted = False
        try:
            hka_service = self.env['hka.service']
            invoice_data = self._prepare_hka_data()
            result = hka_service.send_invoice(invoice_data)

            if result['success']:
                accepted = True
                # First save the basic response data
                self.env.cr.commit()  # Commit the transaction to ensure we don't lose the CUFE
                # Parse the authorization date from HKA response
                fecha_recepcion = result['data'].get('fechaRecepcionDGI', '')
                parsed_fecha = self._parse_hka_datetime(fecha_recepcion)

                self.write({
                    'hka_status': 'sent',
                    'hka_cufe': result['data'].get('cufe', ''),
                    'hka_qr': result['data'].get('qr', ''),
                    'hka_nro_protocolo_autorizacion': result['data'].get('nroProtocoloAutorizacion', ''),
                    'hka_fecha_recepcion_dgi': parsed_fecha,
                    'hka_message': _('Documento enviado exitosamente'),
                })
                self.env.cr.commit()  # Commit the transaction to ensure we don't lose the status
                
                # Trigger sync to POS orders if isfehka_cafe module is installed
                try:
                    self._sync_cufe_to_pos_orders()
                except AttributeError:
                    # Method doesn't exist if isfehka_cafe module is not installed
                    pass

                try:
                    # Then handle PDF and XML files with proper filenames
                    pdf_filename = f'FACT_{self.numero_documento_fiscal}.pdf'
                    xml_filename = f'FACT_{self.numero_documento_fiscal}.xml'
                    
                    if result.get('pdf'):
                        self.write({
                            'hka_pdf': base64.b64encode(result['pdf']),
                            'hka_pdf_filename': pdf_filename,
                        })
                        self.env.cr.commit()  # Commit PDF separately

                    if result.get('xml'):
                        self.write({
                            'hka_xml': base64.b64encode(result['xml']),
                            'hka_xml_filename': xml_filename,
                        })
                        self.env.cr.commit()  # Commit XML separately

                except Exception as e:
                    _logger.error('Error saving PDF/XML files: %s', str(e))
                    # Don't raise the error since we already have the CUFE and status
                    self.write({
                        'hka_message': _('Documento enviado pero hubo un error al guardar PDF/XML: %s') % str(e)
                    })

            else:
                # In case of error, keep status as draft and log the error
                self.write({
                    'hka_status': 'draft',  # Keep as draft instead of error
                    'hka_message': result['message']
                })
                self.env.cr.rollback()  # Rollback transaction to ensure draft state
                raise UserError(result['message'])

        except HKAUnknownOutcomeError as e:
            # HKA may have registered this number. Do NOT release it (the next invoice would
            # reuse it) and keep it on THIS invoice, so a resend uses the same number instead
            # of filing the sale twice (#2355).
            number = reserved_fiscal_number or self.numero_documento_fiscal
            self.env.cr.rollback()
            msg = _('%(err)s El número fiscal %(num)s quedó reservado para esta factura: antes '
                    'de reenviarla, confirme en HKA si el documento quedó registrado (si ya '
                    'existe, use «Registrar documento HKA»).', err=str(e), num=number)
            self.write({
                'hka_status': 'error',
                'hka_message': msg,
                'numero_documento_fiscal': number,
            })
            self.env.cr.commit()
            raise UserError(msg) from e
        except Exception as e:
            if accepted:
                # HKA already authorized it: the number is used and this is not a failed
                # send. Raising would make the callers mark it 'error' (#2355).
                self._hka_keep_authorized(result['data'], self.numero_documento_fiscal, e)
                return
            # In case of any other error, keep as draft and rollback
            self.write({
                'hka_status': 'draft',  # Keep as draft instead of error
                'hka_message': str(e)
            })
            self.env.cr.rollback()  # Rollback transaction to ensure draft state
            # Return the reserved fiscal number to the pool so a rejected send does not
            # leave a permanent gap in the sequence (must run AFTER the rollback above).
            self._release_fiscal_number(reserved_fiscal_number)
            raise UserError(str(e))

    def _hka_keep_authorized(self, data, number, error):
        """A step failed after HKA authorized the invoice: keep it as sent, with its number
        and CUFE, whatever was or was not saved before the failure (#2355)."""
        self.ensure_one()
        _logger.error('HKA authorized %s (number %s, CUFE %s) but a later step failed: %s',
                      self.name, number, data.get('cufe'), error)
        self.env.cr.rollback()
        self.invalidate_recordset()
        if self.hka_status == 'sent' and self.hka_cufe:
            return
        self.write({
            'numero_documento_fiscal': number,
            'hka_status': 'sent',
            'hka_cufe': data.get('cufe', ''),
            'hka_qr': data.get('qr', ''),
            'hka_nro_protocolo_autorizacion': data.get('nroProtocoloAutorizacion', ''),
            'hka_message': _('Documento autorizado por HKA, pero falló un paso posterior: %s', error),
        })
        self.env.cr.commit()

    def button_cancel_hka(self):
        """Open the cancellation reason wizard"""
        self.ensure_one()
        if self.hka_status != 'sent':
            raise UserError(_('Solo se pueden anular documentos enviados'))

        return {
            'name': _('Motivo de Anulación'),
            'type': 'ir.actions.act_window',
            'res_model': 'account.move.cancel.reason',
            'view_mode': 'form',
            'target': 'new',
            'context': {
                'default_move_id': self.id,
            }
        }

    def action_cancel_hka(self):
        """Cancel document in HKA"""
        self.ensure_one()
        if not self.motivo_anulacion:
            raise UserError(_('Debe especificar el motivo de anulación'))

        if self.hka_status != 'sent':
            raise UserError(_('Solo se pueden anular documentos enviados'))

        try:
            hka_service = self.env['hka.service']
            cancel_data = self._prepare_cancel_data()
            result = hka_service.cancel_document(cancel_data)

            if result['success']:
                self.write({
                    'hka_status': 'cancelled',
                    'hka_message': _('Documento anulado exitosamente')
                })
            else:
                raise UserError(result['message'])

        except Exception as e:
            raise UserError(str(e))

    def button_register_hka_document(self):
        """Open wizard to register an existing HKA document without re-sending"""
        self.ensure_one()
        if self.state != 'posted':
            raise UserError(_('La factura debe estar confirmada antes de registrar el documento HKA.'))
        if self.hka_status == 'sent':
            raise UserError(_('Esta factura ya está registrada como enviada a HKA.'))
        return {
            'name': _('Registrar Documento Fiscal'),
            'type': 'ir.actions.act_window',
            'res_model': 'account.move.register.hka',
            'view_mode': 'form',
            'target': 'new',
            'context': {'default_move_id': self.id},
        }

    def button_send_to_hka(self):
        """Manual button to send invoice to HKA"""
        self.ensure_one()
        
        # Check if invoice is posted
        if self.state != 'posted':
            raise UserError(_('Solo se pueden enviar facturas confirmadas a HKA'))
        
        # Check if already sent
        if self.hka_status == 'sent':
            raise UserError(_('Esta factura ya ha sido enviada a HKA'))
        
        try:
            self._send_to_hka()
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': _('Éxito'),
                    'message': _('Factura enviada exitosamente a HKA'),
                    'type': 'success',
                    'sticky': False,
                }
            }
        except Exception as e:
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': _('Error'),
                    'message': str(e),
                    'type': 'danger',
                    'sticky': True,
                }
            }

    def _get_hka_branch(self):
        """Get the branch code to use for HKA integration"""
        self.ensure_one()
        
        if not self.company_id.hka_branch_code:
            raise UserError(_('Please configure an HKA Branch Code in company settings'))
        return self.company_id.hka_branch_code

    def _get_hka_pos_code(self):
        """Get the POS code to use for HKA integration"""
        self.ensure_one()
        
        # If invoice comes from POS
        if hasattr(self, 'pos_order_ids') and self.pos_order_ids:
            pos_config = self.pos_order_ids[0].config_id
            if pos_config.hka_pos_code:
                return pos_config.hka_pos_code

        # Fallback to company's POS code
        if not self.company_id.hka_pos_code:
            raise UserError(_('Please configure an HKA POS Code in company settings'))
        return self.company_id.hka_pos_code

    def _sanitize_hka_text(self, text, max_length=50):
        """Sanitize text for HKA integration with length enforcement and ASCII normalization"""
        import re
        import unicodedata
        if not text:
            return 'Descuento'
        
        # Normalize unicode characters to ASCII (e.g., "específicos" -> "especificos")
        # NFD = Canonical Decomposition, then filter out combining marks
        text = unicodedata.normalize('NFD', text)
        text = ''.join(char for char in text if unicodedata.category(char) != 'Mn')
        
        # Remove any special characters except alphanumeric, spaces, periods, and hyphens
        sanitized = re.sub(r'[^\w\s.-]', '', text)
        # Remove square brackets and their contents
        sanitized = re.sub(r'\[.*?\]', '', sanitized)
        # Replace multiple spaces with a single space and strip
        sanitized = ' '.join(sanitized.split())
        # Enforce maximum length
        sanitized = sanitized[:max_length] if sanitized else ''
        # If empty after sanitization, return default (also enforcing max length)
        return sanitized.strip() or 'Descuento'[:max_length]

    # Placeholder buyer names: they identify nobody, so they never travel to the PAC (#2183).
    _HKA_GENERIC_BUYER_NAMES = (
        'consumidor final', 'cliente final', 'cliente contado', 'cliente de contado',
        'a cliente contado', 'contado', 'cf',
    )

    def _hka_is_generic_buyer_name(self, name):
        """True when ``name`` is empty or a placeholder. DGI (ficha tecnica PAC 6.4.2): the
        receptor name of a consumidor final stays empty unless it is the buyer's real name."""
        import re
        normalized = ' '.join(re.sub(r'[^a-z0-9]+', ' ', (name or '').lower()).split())
        return not normalized or normalized in self._HKA_GENERIC_BUYER_NAMES

    # Panama personal ID: province (optionally AV/PI/NT) or PE/E/N, then tome and entry.
    _HKA_CEDULA_PATTERN = r'(?:PE|E|N|(?:1[0-3]|[1-9])(?:-?(?:AV|PI|NT))?)-\d{1,4}-\d{1,6}'

    def _hka_cedula(self, value):
        """``value`` as a cedula HKA can take for a consumidor final, or ''.

        HKA rejects the WHOLE document for a malformed numeroRUC but accepts junk digits
        (99999, 000-000-000), so only a well-formed cedula travels (#2183)."""
        import re
        cedula = re.sub(r'\s+', '', value or '').upper()
        if not re.fullmatch(self._HKA_CEDULA_PATTERN, cedula):
            return ''
        if any(not part.strip('0') for part in cedula.split('-')[-2:]):
            return ''
        return cedula

    def _hka_consumidor_cedula(self):
        """Cedula of a consumidor final identified by a real name, or ''."""
        partner = self.partner_id
        if partner.tipo_cliente_fe != '02' or self._hka_is_generic_buyer_name(partner.name):
            return ''
        return self._hka_cedula(partner.ruc)

    def _sanitize_hka_phone(self, phone, max_length=15):
        """Sanitize a phone number for HKA's telefono field.

        The DGI/HKA telefono field is a free string in the WSDL but is validated
        server-side (max length, effectively numeric). A raw phone with '+',
        letters, extensions or that is too long makes DGI reject the WHOLE
        document. The phone is NOT required (Consumidor Final sends ''), so we
        clean conservatively and, if the result is not a plausible number, send
        '' rather than fail the invoice.

        Strategy: strip separators to digits, drop a leading 507 country code, then
        re-format to the Panamanian hyphenated form DGI expects (NNNN-NNNN mobile,
        NNN-NNNN landline). If the result is not a plausible Panama number, send ''
        (the field is optional) rather than a value DGI will reject.
        """
        import re
        if not phone:
            return ''
        # Letters / extensions ("213-3003 ext 4", "x12") cannot be told apart from the real number
        # once stripped to digits -> omit (optional field) instead of sending a made-up value.
        if re.search(r'[A-Za-z#*]', phone):
            return ''
        digits = re.sub(r'[^0-9]', '', phone)
        # Drop a Panama country code if present (507 + 7 or 8 local digits).
        if digits.startswith('507') and len(digits) in (10, 11):
            digits = digits[3:]
        # DGI/HKA rejects a digits-only value ("El campo telefono1 es invalido"); it
        # expects the Panamanian hyphenated format (e.g. 6462-2875 mobile, 774-1234
        # landline), matching the emisor phone in every accepted FE.
        if len(digits) == 8:
            return f'{digits[:4]}-{digits[4:]}'
        if len(digits) == 7:
            return f'{digits[:3]}-{digits[3:]}'
        # Not a plausible Panama number -> omit rather than fail the whole document.
        return ''

    def _get_panama_datetime_str(self, dt=None):
        """Convert datetime to Panama timezone and format for HKA.
        
        Args:
            dt: datetime to convert. If None, uses current time.
                If naive (no tzinfo), assumes UTC.
        
        Returns:
            str: Formatted datetime string like '2026-01-13T02:45:51-05:00'
        """
        panama_tz = pytz.timezone('America/Panama')
        if dt is None:
            # Get current UTC time
            dt = datetime.utcnow()
        
        # Ensure datetime is timezone-aware (assume UTC if naive)
        if dt.tzinfo is None:
            dt = pytz.utc.localize(dt)
        
        # Convert to Panama timezone
        dt_panama = dt.astimezone(panama_tz)
        return dt_panama.strftime('%Y-%m-%dT%H:%M:%S-05:00')

    def _prepare_hka_data(self):
        """Prepare invoice data for HKA"""
        self.ensure_one()
        branch = self._get_hka_branch()
            
        data = {
            'documento': {
                'codigoSucursalEmisor': branch,
                'tipoSucursal': '1',
                'datosTransaccion': {
                    'tipoEmision': '01',
                    'tipoDocumento': self.tipo_documento,
                    'numeroDocumentoFiscal': self.numero_documento_fiscal,
                    'puntoFacturacionFiscal': self._get_hka_pos_code(),
                    'naturalezaOperacion': self.naturaleza_operacion,
                    'tipoOperacion': '1',
                    # destinoOperacion describes where the operation occurs,
                    # not the customer's nationality. A foreign customer may
                    # receive a Panama internal invoice; only document 03 is
                    # an export operation.
                    'destinoOperacion': '2' if self.tipo_documento == '03' else '1',
                    'formatoCAFE': '1',
                    'entregaCAFE': '1',
                    'envioContenedor': '1',
                    'procesoGeneracion': '1',
                    'tipoVenta': '',
                    'fechaEmision': self._get_panama_datetime_str(),
                    'fechaSalida': self._get_panama_datetime_str(),
                    'cliente': self._prepare_hka_client_data(),
                },
                'listaItems': {
                    'item': self._prepare_hka_items_data()
                },
                'totalesSubTotales': self._prepare_hka_totals_data()
            }
        }

        # Add referenced document data for credit notes
        if self.tipo_documento == '04' and self.reversed_entry_id:
            if not self.reversed_entry_id.hka_cufe:
                raise UserError(_('La factura referenciada debe tener un CUFE válido'))

            # Use the HKA reception date (when CUFE was generated) if available to match CUFE date
            # NOTE: After migration 19.0.1.0.7, hka_fecha_recepcion_dgi is stored correctly in UTC
            # We convert from UTC to Panama time for the API
            ref_dt = self.reversed_entry_id.hka_fecha_recepcion_dgi or self.reversed_entry_id.invoice_date
            if ref_dt:
                if isinstance(ref_dt, datetime):
                    # Convert from UTC to Panama time (add 5 hours to display as Panama local time)
                    # This is because Odoo stores naive datetime as UTC, and Panama is UTC-5
                    ref_dt_panama = ref_dt - timedelta(hours=5)
                    fecha_ref_str = ref_dt_panama.strftime('%Y-%m-%dT%H:%M:%S-05:00')
                else:
                    # It's a date (invoice_date), format as midnight Panama time
                    fecha_ref_str = ref_dt.strftime('%Y-%m-%dT00:00:00-05:00')
            else:
                fecha_ref_str = self._get_panama_datetime_str()

            data['documento']['datosTransaccion']['informacionInteres'] = 'Factura de nota de credito referenciada'
            data['documento']['datosTransaccion']['listaDocsFiscalReferenciados'] = {
                'docFiscalReferenciado': [{
                    'fechaEmisionDocFiscalReferenciado': fecha_ref_str,
                    'cufeFEReferenciada': self.reversed_entry_id.hka_cufe,
                    'nroFacturaPapel': '',
                    'nroFacturaImpFiscal': '',
                }]
            }

        return data

    def _get_next_fiscal_number(self):
        """Get and increment the next fiscal number using SQL for concurrency control."""
        self.ensure_one()
        if self.hka_status not in ('draft', 'error'):
            return False

        self.env.cr.execute("""
            SELECT value FROM ir_config_parameter 
            WHERE key = 'isfehka.next_number' 
            FOR UPDATE NOWAIT
        """)
        current_number = self.env.cr.fetchone()
        if not current_number:
            raise UserError(_('No se ha configurado el próximo número fiscal en los ajustes de HKA.'))
        
        next_number = current_number[0]
        # Update the next number immediately
        new_number = str(int(next_number) + 1).zfill(10)
        self.env.cr.execute("""
            UPDATE ir_config_parameter 
            SET value = %s 
            WHERE key = 'isfehka.next_number'
        """, [new_number])
        self.env.cr.commit()  # Commit the transaction to ensure the number is updated
        
        return next_number

    def _release_fiscal_number(self, reserved):
        """Return a reserved fiscal number to the pool after a FAILED HKA send, so a
        rejected FE does not leave a permanent gap in the DGI sequence. Only reclaims if
        the sequence has not advanced past our reservation (no other document took the
        next number); otherwise the gap is unavoidable and left for manual annulment."""
        if not reserved:
            return
        try:
            self.env.cr.execute(
                "SELECT value FROM ir_config_parameter WHERE key = 'isfehka.next_number' FOR UPDATE NOWAIT"
            )
            row = self.env.cr.fetchone()
            if row and int(row[0]) == int(reserved) + 1:
                self.env.cr.execute(
                    "UPDATE ir_config_parameter SET value = %s WHERE key = 'isfehka.next_number'",
                    [str(int(reserved)).zfill(10)],
                )
                self.env.cr.commit()
        except Exception as e:
            self.env.cr.rollback()
            _logger.warning('Could not release reserved fiscal number %s: %s', reserved, e)

    def _hka_country_name(self, country):
        """Full country name in Spanish when a Spanish language is active (HKA catalog)."""
        lang = self.env['res.lang'].search([('code', '=like', 'es%'), ('active', '=', True)], limit=1)
        return (country.with_context(lang=lang.code) if lang else country).name or ''

    def _prepare_hka_client_data(self):
        """Prepare client data for HKA"""
        partner = self.partner_id
        
        # Special case for Consumidor Final.
        # Also route a '02' (consumidor final) with an INCOMPLETE address here: DGI does
        # not require RUC/codigoUbicacion for '02', and an incomplete location would build
        # an invalid codigoUbicacion (e.g. "0-0-0") that DGI rejects. Contribuyentes and
        # other types keep the full-data path below and must supply a complete location.
        _loc_complete = bool(
            partner.state_id and partner.l10n_pa_distrito_id and partner.l10n_pa_corregimiento_id
        )
        # A '02' without a check digit (dv) also goes here: its RUC/cedula can't be sent
        # without a valid dv, and consumidor final doesn't need one.
        generic_name = self._hka_is_generic_buyer_name(partner.name)
        if partner.ruc == 'CF' or (
            partner.tipo_cliente_fe == '02' and (generic_name or not _loc_complete or not partner.dv)
        ):
            client = {
                'tipoClienteFE': '02',
                'direccion': '',
                'telefono1': '',
                'correoElectronico1': '',
                'pais': 'PA',
            }
            # razonSocial is omitted (not sent blank or as "CONSUMIDOR FINAL") for a generic buyer.
            if not generic_name:
                client['razonSocial'] = partner.name
            # The buyer's cedula travels without a check digit; HKA then requires tipoContribuyente (1 = natural).
            cedula = self._hka_consumidor_cedula()
            if cedula:
                client.update(numeroRUC=cedula, tipoContribuyente='1')
            return client
        
        # Special case for Extranjero
        if partner.tipo_cliente_fe == '04':
            return {
                'tipoClienteFE': '04',
                'tipoIdentificacion': partner.tipo_identificacion or '99',
                'nroIdentificacionExtranjero': partner.ruc,
                # HKA accepts paisExtranjero only for a passport, as the full country name.
                **({'paisExtranjero': self._hka_country_name(partner.country_id)}
                   if partner.tipo_identificacion == '01' and partner.country_id
                      and partner.country_id.code != 'PA' else {}),
                'razonSocial': partner.name,
                'correoElectronico1': partner.email or '',
                'telefono1': self._sanitize_hka_phone(partner.phone),
                'direccion': partner.street or '',
                # pais must be 'PA' when destinoOperacion=1 (operation inside Panama) and the
                # destination country when it is an export (doc 03, destino=2); if the
                # country has no code, HKA takes 'ZZ' + paisOtro.
                **({'pais': 'PA'} if self.tipo_documento != '03' else (
                    {'pais': partner.country_id.code} if partner.country_id.code
                    else {'pais': 'ZZ', 'paisOtro': partner.country_id.name or ''})),
            }
        
        # Regular case — requires a real check digit. Never send str(False) ("False"),
        # which DGI rejects as an out-of-range digitoVerificadorRUC.
        if not partner.dv:
            raise UserError(_('El dígito verificador (DV) del cliente %s es requerido '
                              'para la factura electrónica.') % partner.name)
        codigo_ubicacion = f"{partner.state_id.code or '0'}-{partner.l10n_pa_distrito_id.code or '0'}-{partner.l10n_pa_corregimiento_id.code or '0'}"
        
        return {
            'tipoClienteFE': partner.tipo_cliente_fe,
            'tipoContribuyente': partner.tipo_contribuyente,  
            'numeroRUC': partner.ruc,
            'digitoVerificadorRUC': str(partner.dv).zfill(2),  # Ensure 2 digits with left padding
            'razonSocial': partner.name,
            'direccion': partner.street,
            'codigoUbicacion': codigo_ubicacion,
            'provincia': partner.state_id.name,
            'distrito': partner.l10n_pa_distrito_id.name,
            'corregimiento': partner.l10n_pa_corregimiento_id.name,
            'correoElectronico1': partner.email or '',
            'telefono1': self._sanitize_hka_phone(partner.phone),
            'pais': 'PA',
        }

    def _is_discount_line(self, line):
        """Check if a line represents a discount (global, loyalty, or coupon)
        
        For regular invoices, discount lines have negative prices.
        For credit notes, we only check for explicitly marked discount products (not price sign).
        """
        if not line.product_id:
            return False
        
        # Check if product is marked as global discount in POS config
        if hasattr(line.product_id, 'is_global_discount') and line.product_id.is_global_discount:
            _logger.debug(f"Line {line.id} marked as global discount via product flag.")
            return True
        
        # Check if product is used in any POS global discount program
        if hasattr(self, 'pos_order_ids') and self.pos_order_ids:
            pos_config = self.pos_order_ids[0].config_id
            if hasattr(pos_config, 'discount_product_id') and pos_config.discount_product_id == line.product_id:
                _logger.debug(f"Line {line.id} marked as global discount via POS config.")
                return True
        
        # For regular invoices only: check if line has negative price (loyalty/coupon discount)
        # Do NOT use this logic for credit notes as all lines are positive in refunds
        if self.move_type == 'out_invoice':
            if line.price_unit < 0 or line.price_subtotal < 0:
                _logger.debug(f"Line {line.id} detected as loyalty/discount line (negative price: unit={line.price_unit}, subtotal={line.price_subtotal}).")
                return True
        
        return False


    def _prepare_hka_items_data(self):
        """Prepare invoice lines data for HKA"""
        items = []
        
        # First process regular lines
        for line in self.invoice_line_ids:
            # Skip lines with quantity 0 and discount lines (global, loyalty, coupon) for both invoices and credit notes
            if not line.quantity or self._is_discount_line(line):
                continue

            # Format numeric values according to HKA specifications
            cantidad = '{:.3f}'.format(line.quantity)  # N|13,3 format
            
            # Determine the original price and discount amount.
            # The FE must mirror the legal invoice: a discount exists only when Odoo records
            # one (explicit line.discount, or a discount-program/global/loyalty line handled
            # by _is_discount_line). A price below MSRP via a `with_discount` pricelist is a
            # price TIER, not a discount, so we must NOT infer one from lst_price — doing so
            # fabricates a phantom discount that diverges from the legal Odoo invoice (which
            # records price_unit net, discount 0). See task #629 /
            # docs/isfehka-pricelist-phantom-discount-advisory.md.
            original_price = line.price_unit
            discount_amount = 0.0

            # Explicit discount only: price_unit is before discount; compute the discount amount.
            if line.discount:
                discount_amount = (line.price_unit * line.discount) / 100
                _logger.debug(f"Line {line.id} has explicit discount: {line.discount}% on {line.price_unit}")

            precio_unitario = '{:.3f}'.format(original_price)
            precio_unitario_descuento = '{:.3f}'.format(discount_amount)

            # Calculate price after discount per unit
            price_after_discount = original_price - discount_amount

            # Calculate total price for the line (quantity × price after discount)
            precio_item = price_after_discount * line.quantity
            precio_item_str = '{:.2f}'.format(precio_item)

            # Calculate tax amount
            valor_itbms = line.price_total - line.price_subtotal
            valor_itbms_str = '{:.2f}'.format(valor_itbms)

            # Calculate total value including taxes
            valor_total = precio_item + valor_itbms
            valor_total_str = '{:.2f}'.format(valor_total)

            items.append({
                'descripcion': self._sanitize_hka_text(line.name),
                'cantidad': cantidad,
                'precioUnitario': precio_unitario,
                'precioUnitarioDescuento': precio_unitario_descuento,
                'precioItem': precio_item_str,
                'valorTotal': valor_total_str,
                'tasaITBMS': self._get_tax_rate(line),
                'valorITBMS': valor_itbms_str,
            })

        # Handle rounding (add rounding up as an extra item; rounding down is treated as discount in totals)
        rounding_amount = self.amount_total - sum(l.price_total for l in self.invoice_line_ids)
        if abs(rounding_amount) >= 0.01:
            if rounding_amount > 0:  # Rounding up - add as a line item
                items.append({
                    'descripcion': 'Ajuste por Redondeo',
                    'cantidad': '1.000',
                    'precioUnitario': '{:.3f}'.format(abs(rounding_amount)),
                    'precioUnitarioDescuento': '0.000',
                    'precioItem': '{:.2f}'.format(abs(rounding_amount)),
                    'valorTotal': '{:.2f}'.format(abs(rounding_amount)),
                    'tasaITBMS': '00',  # No tax
                    'valorITBMS': '0.00',
                })

        return items

    def _prepare_cancel_data(self):
        """Prepare cancellation data for HKA"""
        return {
            'datosDocumento': {
                'codigoSucursalEmisor': self._get_hka_branch(),
                'numeroDocumentoFiscal': self.numero_documento_fiscal,
                'puntoFacturacionFiscal': self._get_hka_pos_code(),
                'tipoDocumento': self.tipo_documento,
                'tipoEmision': '01',
            },
            'motivoAnulacion': self.motivo_anulacion,
        }

    def _get_hka_forma_pago_info(self, journal=None, payment_method_name=None, hka_payment_type=None, is_pos_cash=False):
        """Determine HKA formaPagoFact and descFormaPago for a payment.
        
        Priority:
        1. Explicitly configured hka_payment_type on the payment method/line/provider
        2. Infer from journal type (cash -> 02, bank -> 08)
        3. Infer from POS payment method characteristics
        4. Default to '02' (Efectivo) as safe fallback
        
        When formaPagoFact is '99' (Otro), descFormaPago is required by DGI
        and must be 10-100 characters.
        """
        forma_pago = hka_payment_type
        
        # If no explicit HKA type, infer from journal type
        if not forma_pago and journal:
            journal_type = journal.type if hasattr(journal, 'type') else None
            if journal_type == 'cash':
                forma_pago = '02'  # Efectivo
            elif journal_type == 'bank':
                forma_pago = '08'  # Transf/Deposito cta. Bancaria
        
        # POS cash-type payment methods default to cash
        if not forma_pago and is_pos_cash:
            forma_pago = '02'  # Efectivo
        
        # Final fallback: cash (safe default for manual/unmatched payments)
        if not forma_pago:
            forma_pago = '02'  # Efectivo
        
        # Build descFormaPago (only required when formaPagoFact = '99')
        desc_forma_pago = ''
        if forma_pago == '99':
            desc = (payment_method_name or '').strip() or 'Otro metodo de pago'
            # DGI (dFormaPagoDesc) and HKA require 10 to 100 characters: "PayPal" was
            # rejected. Do not pad with spaces, they may be trimmed before counting.
            if len(desc) < 10:
                desc = 'Pago con %s' % desc
            desc_forma_pago = desc[:100].strip()
        
        return forma_pago, desc_forma_pago

    def _prepare_hka_totals_data(self):
        """Compute totals, payments, and discounts for HKA payload."""
        self.ensure_one()

        # Items (already include rounding up if applicable)
        items_data = self._prepare_hka_items_data()

        # Calculate aggregates
        total_todos_items = sum(float(item['valorTotal']) for item in items_data)
        total_precio_neto = sum(float(item['precioItem']) for item in items_data)
        total_itbms = sum(float(item.get('valorITBMS', '0.00')) for item in items_data)

        # Calculate all discounts (global, loyalty, coupon)
        # Use price_total (tax-inclusive) to match montoDescuento below and totalTodosItems,
        # which is also tax-inclusive -- otherwise totalDescuento undercounts by the tax on
        # the discount and DGI rejects the document for totalDescuento != sum(montoDescuento).
        discount_lines = self.invoice_line_ids.filtered(lambda l: self._is_discount_line(l))
        total_discounts_amount = abs(sum(line.price_total for line in discount_lines))

        rounding_amount = self.amount_total - sum(l.price_total for l in self.invoice_line_ids)
        total_discounts = total_discounts_amount
        if rounding_amount < -0.01:  # Only add negative rounding (rounding down)
            total_discounts += abs(rounding_amount)

        # Totals
        total_factura = total_todos_items - total_discounts

        # Item count (include rounding up item if present)
        has_rounding_line = rounding_amount > 0.01
        regular_items = len(self.invoice_line_ids.filtered(lambda l: l.quantity > 0 and not self._is_discount_line(l)))
        total_items = regular_items + (1 if has_rounding_line else 0)

        # Prepare payment methods
        payment_methods = []
        total_payments = 0.0
        change_amount = 0.00

        if self.tipo_documento == '04':  # Credit note
            refund_amount = abs(total_factura)
            payment_methods.append({
                'formaPagoFact': '02',  # Cash for refunds
                'descFormaPago': '',
                'valorCuotaPagada': '{:.2f}'.format(refund_amount)
            })
            total_payments = refund_amount
        elif hasattr(self, 'pos_order_ids') and self.pos_order_ids:
            pos_order = self.pos_order_ids[0]
            change_payments = pos_order.payment_ids.filtered(lambda p: p.amount < 0)
            if change_payments:
                change_amount = abs(sum(change_payments.mapped('amount')))
            for payment in pos_order.payment_ids.filtered(lambda p: p.amount > 0):
                payment_method = payment.payment_method_id
                amount = payment.amount

                # Use configured HKA payment type, or infer from journal type
                is_pos_cash = not payment_method.is_cash_count and not getattr(payment_method, 'use_payment_terminal', False)
                forma_pago, desc_forma_pago = self._get_hka_forma_pago_info(
                    journal=payment_method.journal_id if hasattr(payment_method, 'journal_id') else None,
                    payment_method_name=payment_method.name,
                    hka_payment_type=payment_method.hka_payment_type or None,
                    is_pos_cash=is_pos_cash,
                )
                payment_methods.append({
                    'formaPagoFact': forma_pago,
                    'descFormaPago': desc_forma_pago,
                    'valorCuotaPagada': '{:.2f}'.format(amount)
                })
                total_payments += amount
        else:
            # Check for registered payments on the invoice (from sales orders, etc.)
            registered_payments = self._get_reconciled_payments()
            if registered_payments:
                for payment in registered_payments:
                    amount = payment.amount
                    # Check payment method line's hka_payment_type (configured on journal)
                    explicit_hka_type = None
                    if hasattr(payment, 'payment_method_line_id') and payment.payment_method_line_id:
                        explicit_hka_type = getattr(payment.payment_method_line_id, 'hka_payment_type', None)
                    
                    payment_method_name = payment.payment_method_line_id.name if payment.payment_method_line_id else payment.journal_id.name
                    forma_pago, desc_forma_pago = self._get_hka_forma_pago_info(
                        journal=payment.journal_id,
                        payment_method_name=payment_method_name,
                        hka_payment_type=explicit_hka_type,
                    )
                    payment_methods.append({
                        'formaPagoFact': forma_pago,
                        'descFormaPago': desc_forma_pago,
                        'valorCuotaPagada': '{:.2f}'.format(amount)
                    })
                    total_payments += amount
                # If payments don't cover full amount, add remaining as credit
                remaining = total_factura - total_payments
                if remaining > 0.01:
                    payment_methods.append({
                        'formaPagoFact': '01',  # Credit for unpaid portion
                        'descFormaPago': '',
                        'valorCuotaPagada': '{:.2f}'.format(remaining)
                    })
                    total_payments = total_factura
            else:
                # No payments registered - default to credit (unpaid invoice)
                payment_methods.append({
                    'formaPagoFact': '01',  # Credit - invoice not yet paid
                    'descFormaPago': '',
                    'valorCuotaPagada': '{:.2f}'.format(total_factura)
                })
                total_payments = total_factura

        data = {
            'totalPrecioNeto': '{:.2f}'.format(total_precio_neto),
            'totalITBMS': '{:.2f}'.format(total_itbms),
            'totalMontoGravado': '{:.2f}'.format(total_itbms),
            'totalDescuento': '{:.2f}'.format(total_discounts) if total_discounts > 0 else '',
            'totalFactura': '{:.2f}'.format(total_factura),
            'totalValorRecibido': '{:.2f}'.format(total_payments),
            'vuelto': '{:.2f}'.format(change_amount),
            'tiempoPago': '1',
            'nroItems': str(total_items),
            'totalTodosItems': '{:.2f}'.format(total_todos_items),
            'listaFormaPago': {
                'formaPago': payment_methods
            }
        }

        # Discount/bonification list
        discount_bonifications = []
        if discount_lines:
            for line in discount_lines:
                # Ensure we have a valid description for the discount
                desc_text = line.name or line.product_id.name or 'Descuento'
                sanitized_desc = self._sanitize_hka_text(desc_text, max_length=30)
                # Ensure the description is not empty after sanitization
                if not sanitized_desc or sanitized_desc.strip() == '':
                    sanitized_desc = 'Descuento'
                
                discount_bonifications.append({
                    'descDescuento': sanitized_desc,
                    'montoDescuento': '{:.2f}'.format(abs(line.price_total))  # Use price_total (with tax) to match totalDescuento
                })
        if rounding_amount < -0.01:
            discount_bonifications.append({
                'descDescuento': 'Ajuste por Redondeo',
                'montoDescuento': '{:.2f}'.format(abs(rounding_amount))
            })
        if discount_bonifications:
            data['listaDescBonificacion'] = {
                'descuentoBonificacion': discount_bonifications
            }

        return data

    def _get_tax_rate(self, line):
        """Get ITBMS tax rate for invoice line"""
        for tax in line.tax_ids:
            if tax.amount == 7:
                return '01'
            elif tax.amount == 10:
                return '02'
            elif tax.amount == 15:
                return '03'
        return '00' 

    def _prepare_hka_document(self):
        """Prepare the document for HKA submission."""
        self.ensure_one()
        
        # Only get a new number if we don't already have one
        if not self.numero_documento_fiscal:
            fiscal_number = self._get_next_fiscal_number()
            if not fiscal_number:
                raise UserError(_('No se pudo obtener el próximo número fiscal.'))
            self.numero_documento_fiscal = fiscal_number
        
        # Continue with existing preparation logic

    def get_hka_pdf_receipt(self):
        """Get the HKA PDF receipt for POS printing"""
        self.ensure_one()
        if not self.hka_pdf:
            return False
        return self.hka_pdf

    def _validate_hka_data(self):
        """Validate required data before sending to HKA"""
        self.ensure_one()
        errors = self._hka_validation_errors()
        if errors:
            raise ValidationError('\n'.join(errors))
        partner = self.partner_id
        if partner.tipo_cliente_fe == '04':
            # Mark the partner as verified for Extranjero clients if all validations pass
            partner.ruc_verified = True
            partner.ruc_verification_date = fields.Datetime.now()

    def _hka_validation_errors(self):
        """Errors that would stop the document at _send_to_hka, without writing anything.
        Shared by _validate_hka_data and the pre-post check (#2414)."""
        self.ensure_one()
        partner = self.partner_id
        errors = []

        # Validate move type
        if self.move_type not in ('out_invoice', 'out_refund'):
            return [_('Solo se pueden enviar facturas de cliente y notas de crédito a HKA.')]

        # Validate HKA document fields
        if not self.tipo_documento:
            errors.append(_('El tipo de documento es requerido para enviar a HKA.'))
        if not self.naturaleza_operacion:
            errors.append(_('La naturaleza de operación es requerida para enviar a HKA.'))

        # Validate partner RUC is verified
        # Extranjero has no DGI registry to verify against; it is validated below instead.
        if not partner.ruc_verified and partner.tipo_cliente_fe != '04':
            errors.append(_('El RUC del cliente debe estar verificado antes de enviar a HKA.'))

        # Validate credit note specific data
        if self.tipo_documento == '04':
            if not self.reversed_entry_id:
                errors.append(_('Debe seleccionar una factura a la cual aplicar la nota de crédito.'))
            elif not self.reversed_entry_id.hka_cufe:
                errors.append(_('La factura referenciada debe tener un CUFE válido.'))
            elif self.reversed_entry_id.hka_status != 'sent':
                errors.append(_('La factura referenciada debe estar en estado Enviado.'))
            elif self.reversed_entry_id.tipo_documento not in ['01', '02', '03', '08']:
                errors.append(_('La factura referenciada debe ser una factura (tipo 01, 02, 03, 08).'))

        # Special validation for Consumidor Final and Extranjero
        if partner.tipo_cliente_fe in ['02', '04']:
            if partner.tipo_cliente_fe == '02':
                # Historical behaviour, kept on purpose: for consumidor final the checks
                # above are not enforced (POS walk-in sales depend on it).
                return []
            if not self.invoice_line_ids:
                errors.append(_('La factura debe tener al menos una línea.'))
            if not partner.ruc:
                errors.append(_('El número de identificación extranjera es requerido.'))
            if not partner.name:
                errors.append(_('La razón social del cliente es requerida.'))
            if not partner.country_id:
                errors.append(_('El país es requerido.'))
            if not partner.tipo_identificacion:
                errors.append(_('El tipo de identificación del cliente extranjero es requerido.'))
            return errors

        # Regular validation
        if not partner.tipo_contribuyente:
            errors.append(_('El tipo de contribuyente del cliente es requerido.'))
        if not partner.tipo_cliente_fe:
            errors.append(_('El tipo de cliente FE es requerido.'))
        if not partner.ruc:
            errors.append(_('El RUC del cliente es requerido.'))
        if not partner.dv:
            errors.append(_('El dígito verificador del cliente es requerido.'))
        if not partner.name:
            errors.append(_('La razón social del cliente es requerida.'))
        if not partner.street:
            errors.append(_('La dirección del cliente es requerida.'))

        # Validate location data
        if not partner.state_id:
            errors.append(_('La provincia del cliente es requerida.'))
        if not partner.l10n_pa_distrito_id:
            errors.append(_('El distrito del cliente es requerido.'))
        if not partner.l10n_pa_corregimiento_id:
            errors.append(_('El corregimiento del cliente es requerido.'))

        # Validate invoice data
        if not self.invoice_line_ids:
            errors.append(_('La factura debe tener al menos una línea.'))

        return errors

    def _needs_documents(self):
        """Check if the invoice needs PDF or XML documents"""
        self.ensure_one()
        return (self.hka_status == 'sent' and 
                (not self.hka_pdf or not self.hka_xml))

    def action_get_documents(self):
        """Retrieve PDF and XML documents from HKA"""
        self.ensure_one()
        if self.hka_status != 'sent':
            raise UserError(_('Solo se pueden recuperar documentos de facturas enviadas'))

        try:
            hka_service = self.env['hka.service']
            datos_documento = {
                'codigoSucursalEmisor': self._get_hka_branch(),
                'tipoDocumento': self.tipo_documento,
                'numeroDocumentoFiscal': self.numero_documento_fiscal,
                'puntoFacturacionFiscal': self._get_hka_pos_code(),
                'tipoEmision': '01',
            }

            # Get PDF and XML
            pdf_data = hka_service.get_pdf_document(datos_documento)
            xml_data = hka_service.get_xml_document(datos_documento)

            # Update the record with any documents received
            update_vals = {}
            if pdf_data:
                update_vals.update({
                    'hka_pdf': base64.b64encode(pdf_data),
                    'hka_pdf_filename': f'FACT_{self.numero_documento_fiscal}.pdf'
                })
            if xml_data:
                update_vals.update({
                    'hka_xml': base64.b64encode(xml_data),
                    'hka_xml_filename': f'FACT_{self.numero_documento_fiscal}.xml'
                })

            if update_vals:
                self.write(update_vals)
                return {
                    'type': 'ir.actions.client',
                    'tag': 'display_notification',
                    'params': {
                        'title': _('Éxito'),
                        'message': _('Documentos recuperados exitosamente'),
                        'sticky': False,
                        'type': 'success',
                    }
                }
            else:
                return {
                    'type': 'ir.actions.client',
                    'tag': 'display_notification',
                    'params': {
                        'title': _('Advertencia'),
                        'message': _('No se pudieron recuperar los documentos'),
                        'sticky': False,
                        'type': 'warning',
                    }
                }

        except Exception as e:
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': _('Error'),
                    'message': str(e),
                    'sticky': True,
                    'type': 'danger',
                }
            }

    def _reverse_moves(self, default_values_list=None, cancel=False):
        """Override to handle HKA fields when creating credit notes"""
        if not default_values_list:
            default_values_list = [{} for move in self]

        for move, default_values in zip(self, default_values_list):
            # Clear HKA fields for credit notes
            default_values.update({
                'hka_status': 'draft',
                'hka_cufe': False,
                'hka_pdf': False,
                'hka_pdf_filename': False,
                'hka_xml': False,
                'hka_xml_filename': False,
                'numero_documento_fiscal': False,
                'hka_message': False,
                'tipo_documento': '04',  # Set document type to credit note
                'naturaleza_operacion': '04',  # Set nature to 'Devolución'
            })

        return super()._reverse_moves(default_values_list, cancel)
