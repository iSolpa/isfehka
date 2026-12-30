from odoo import models, fields, api, _
from odoo.exceptions import UserError
import zeep
from zeep.transports import Transport
import requests
from urllib3.exceptions import NewConnectionError
import logging
import base64

_logger = logging.getLogger(__name__)

DEFAULT_REQUEST_TIMEOUT = 20  # seconds; see isfehka.configuration.request_timeout (#2355)
TOKEN_MASK = '***MASKED***'


def _outcome_is_unknown(exc):
    """True when ``exc``, raised while calling Enviar, leaves the result in doubt."""
    if isinstance(exc, (requests.exceptions.ConnectTimeout, requests.exceptions.SSLError,
                        requests.exceptions.ProxyError)):
        return False  # the invoice never left this server
    if isinstance(exc, requests.exceptions.ConnectionError):
        cause = exc.args[0] if exc.args else None
        # Refused or name not resolved: not sent. Anything else (reset, closed): in doubt.
        return not isinstance(getattr(cause, 'reason', None), NewConnectionError)
    return isinstance(exc, (requests.exceptions.ReadTimeout,
                            requests.exceptions.ChunkedEncodingError,
                            zeep.exceptions.TransportError,
                            zeep.exceptions.XMLSyntaxError))


class HKATimeoutError(UserError):
    """HKA accepted the request but did not answer in time. The outcome is UNKNOWN:
    HKA may have registered the document, so the reserved fiscal number must not be
    handed to another invoice (#2355)."""

class HKAService(models.AbstractModel):
    _name = 'hka.service'
    _description = 'HKA Web Service Integration'

    name = fields.Char(string='Name', default='HKA Service')

    def _get_configuration(self):
        """Return the configuration set for the current company"""
        company = self.env.company
        config = company.hka_configuration_id
        if not config:
            raise UserError(_('Configure un conjunto de credenciales HKA para la compañía %s.')
                            % company.display_name)
        return config

    def get_client(self):
        """Get configured SOAP client for HKA service"""
        config = self._get_configuration()
        wsdl_url = config.wsdl_url
        if not wsdl_url:
            raise UserError(_('WSDL URL not configured. Please configure it in Electronic Invoice settings.'))
        
        timeout = config.request_timeout or DEFAULT_REQUEST_TIMEOUT
        try:
            # timeout = WSDL download, operation_timeout = every SOAP call. Without them a
            # silent HKA blocks the POS request indefinitely (#2355).
            return zeep.Client(wsdl=wsdl_url,
                               transport=Transport(timeout=timeout, operation_timeout=timeout))
        except Exception as e:
            _logger.error('Error creating SOAP client: %s', str(e))
            raise UserError(_('Could not connect to HKA service: %s') % str(e))

    def get_credentials(self):
        """Get HKA credentials from settings"""
        config = self._get_configuration()
        return {
            'tokenEmpresa': config.token_empresa,
            'tokenPassword': config.token_password,
        }

    @api.model
    def verify_ruc(self, ruc, tipo_ruc):
        """Verify RUC number with HKA service"""
        client = self.get_client()
        credentials = self.get_credentials()
        
        try:
            # Log request data for debugging
            if self.env.user.has_group('base.group_no_one'):
                _logger.info('ISFEHKA RUC Verification Request: %s', {
                    'tokenEmpresa': TOKEN_MASK,
                    'tipoRuc': tipo_ruc,
                    'ruc': ruc,
                })

            response = client.service.ConsultarRucDV(
                consultarRucDVRequest={
                    'tokenEmpresa': credentials['tokenEmpresa'],
                    'tokenPassword': credentials['tokenPassword'],
                    'tipoRuc': tipo_ruc,
                    'ruc': ruc,
                }
            )
            return self._process_response(response)
        except Exception as e:
            _logger.error('RUC verification error: %s', str(e))
            raise UserError(_('Error verifying RUC: %s') % str(e))

    def send_invoice(self, invoice_data, skip_documents=False):
        """Send invoice to HKA
        
        Args:
            invoice_data: Invoice data to send
            skip_documents: If True, skip PDF/XML retrieval (for async processing)
        """
        client = self.get_client()
        credentials = self.get_credentials()
        
        try:
            # Log request data for debugging (always log, but mask token for non-technical users)
            import json
            log_data = {
                'tokenEmpresa': TOKEN_MASK,  # never log credentials (#2355)
                'documento': invoice_data
            }
            _logger.info('ISFEHKA Request Data: %s', json.dumps(log_data, indent=2, ensure_ascii=False, default=str))

            # Update request structure to match WSDL exactly
            try:
                response = client.service.Enviar(
                    tokenEmpresa=credentials['tokenEmpresa'],
                    tokenPassword=credentials['tokenPassword'],
                    documento=invoice_data.get('documento', {})  # Get the documento object directly
                )
            except requests.exceptions.ReadTimeout:
                raise  # handled below with its own message
            except Exception as e:
                if _outcome_is_unknown(e):
                    _logger.error('Invoice submission without a usable answer: %s', e)
                    raise HKATimeoutError(_('Se cortó la comunicación con HKA durante el envío.')) from e
                raise
            result = self._process_response(response)

            # A fiscal invoice exists only if HKA returns a CUFE. On 2026-12-13 HKA answered
            # codigo 201 "Error al procesar solicitud" with cufe=None; _process_response reads
            # 201 as success, so five POS sales were marked 'sent' with no CUFE/QR while HKA
            # had no such document (#2355). Without a CUFE the send failed.
            if result.get('success') and not (result.get('data') or {}).get('cufe'):
                codigo = getattr(response, 'codigo', '?')
                _logger.error('HKA Enviar returned codigo %s without CUFE: %s', codigo, result.get('message'))
                result = {
                    'success': False,
                    'message': _('HKA no autorizó la factura (código %(codigo)s: %(msg)s) y no devolvió '
                                 'CUFE. El documento no quedó registrado; puede reenviarse.',
                                 codigo=codigo, msg=result.get('message') or '-'),
                }

            # If invoice was sent successfully, get XML and PDF (unless skipped)
            if result.get('success') and not skip_documents:
                documento = invoice_data['documento']  # Get first level
                datos_transaccion = documento['datosTransaccion']  # Get second level
                
                datos_documento = {
                    'codigoSucursalEmisor': documento['codigoSucursalEmisor'],
                    'tipoDocumento': datos_transaccion['tipoDocumento'],
                    'numeroDocumentoFiscal': datos_transaccion['numeroDocumentoFiscal'],
                    'puntoFacturacionFiscal': datos_transaccion['puntoFacturacionFiscal'],
                    'tipoEmision': datos_transaccion['tipoEmision'],
                }
                
                # Log the extracted datos_documento for debugging
                if self.env.user.has_group('base.group_no_one'):
                    _logger.info('ISFEHKA Extracted Document Data for PDF/XML: %s', datos_documento)
                
                # Already authorized: a failed download must never look like a failed send.
                for key, download in (('xml', self.get_xml_document), ('pdf', self.get_pdf_document)):
                    try:
                        result[key] = download(datos_documento)
                    except Exception as e:
                        _logger.error('HKA %s download failed after authorization: %s', key, e)
                        result[key] = False
            
            return result
        except HKATimeoutError:
            raise
        except requests.exceptions.ReadTimeout as e:
            # The request reached HKA; only the answer is missing. ConnectTimeout is NOT
            # caught here: then nothing was sent and the normal failure path is safe.
            timeout = self._get_configuration().request_timeout or DEFAULT_REQUEST_TIMEOUT
            _logger.error('Invoice submission timed out after %ss: %s', timeout, str(e))
            raise HKATimeoutError(_('HKA no respondió en %s segundos.') % timeout)
        except Exception as e:
            _logger.error('Invoice submission error: %s', str(e))
            raise UserError(_('Error sending invoice: %s') % str(e))

    def cancel_document(self, cancel_data):
        """Cancel document in HKA service"""
        client = self.get_client()
        credentials = self.get_credentials()
        
        try:
            # Log request data for debugging
            if self.env.user.has_group('base.group_no_one'):
                _logger.info('ISFEHKA Cancel Request: %s', {
                    'tokenEmpresa': TOKEN_MASK,
                    'documento': cancel_data
                })

            response = client.service.AnulacionDocumento(
                tokenEmpresa=credentials['tokenEmpresa'],
                tokenPassword=credentials['tokenPassword'],
                motivoAnulacion=cancel_data.get('motivoAnulacion'),
                datosDocumento=cancel_data.get('datosDocumento')
            )
            result = self._process_response(response)
            
            # If document was cancelled successfully, get XML and PDF of cancellation
            if result.get('success'):
                result['xml'] = self.get_xml_document(cancel_data.get('datosDocumento'))
                result['pdf'] = self.get_pdf_document(cancel_data.get('datosDocumento'))
            
            return result
        except Exception as e:
            _logger.error('Document cancellation error: %s', str(e))
            raise UserError(_('Error cancelling document: %s') % str(e))

    def get_pdf_document(self, datos_documento):
        """Get PDF document from HKA service"""
        client = self.get_client()
        credentials = self.get_credentials()
        
        try:
            # Log request data for debugging
            if self.env.user.has_group('base.group_no_one'):
                _logger.info('ISFEHKA PDF Request Data: %s', {
                    'tokenEmpresa': TOKEN_MASK,
                    'datosDocumento': datos_documento
                })

            # According to WSDL, DescargaPDF expects tokenEmpresa, tokenPassword and datosDocumento
            response = client.service.DescargaPDF(
                tokenEmpresa=credentials['tokenEmpresa'],
                tokenPassword=credentials['tokenPassword'],
                datosDocumento=datos_documento
            )
            
            # Check response structure from WSDL
            if response and hasattr(response, 'codigo') and response.codigo in ['200', '201']:
                # Log success response
                if self.env.user.has_group('base.group_no_one'):
                    _logger.info('ISFEHKA PDF Response: %s', response)
                
                # WSDL shows documento is base64 encoded string
                if hasattr(response, 'documento') and response.documento:
                    # Convert from base64 string to bytes
                    try:
                        return base64.b64decode(response.documento)
                    except Exception as e:
                        _logger.error('Error decoding PDF base64: %s', str(e))
                        return False
                _logger.warning('PDF document not found in response')
            else:
                _logger.warning('Invalid response from HKA PDF service: %s', 
                              getattr(response, 'mensaje', 'Unknown error'))
            return False
        except Exception as e:
            _logger.error('PDF download error: %s', str(e))
            return False

    def get_xml_document(self, datos_documento):
        """Get XML document from HKA service"""
        client = self.get_client()
        credentials = self.get_credentials()
        
        try:
            # Log request data for debugging
            if self.env.user.has_group('base.group_no_one'):
                _logger.info('ISFEHKA XML Request Data: %s', {
                    'tokenEmpresa': TOKEN_MASK,
                    'datosDocumento': datos_documento
                })

            # According to WSDL, DescargaXML expects tokenEmpresa, tokenPassword and datosDocumento
            response = client.service.DescargaXML(
                tokenEmpresa=credentials['tokenEmpresa'],
                tokenPassword=credentials['tokenPassword'],
                datosDocumento=datos_documento
            )
            
            # Check response structure from WSDL
            if response and hasattr(response, 'codigo') and response.codigo in ['200', '201']:
                # Log success response
                if self.env.user.has_group('base.group_no_one'):
                    _logger.info('ISFEHKA XML Response: %s', response)
                
                # WSDL shows documento is base64 encoded string
                if hasattr(response, 'documento') and response.documento:
                    # Convert from base64 string to bytes
                    try:
                        return base64.b64decode(response.documento)
                    except Exception as e:
                        _logger.error('Error decoding XML base64: %s', str(e))
                        return False
                _logger.warning('XML document not found in response')
            else:
                _logger.warning('Invalid response from HKA XML service: %s', 
                              getattr(response, 'mensaje', 'Unknown error'))
            return False
        except Exception as e:
            _logger.error('XML download error: %s', str(e))
            return False

    def _process_response(self, response):
        """Process HKA service response"""
        import json
        # Always log response for debugging
        try:
            response_dict = {
                'codigo': getattr(response, 'codigo', None),
                'resultado': getattr(response, 'resultado', None),
                'mensaje': getattr(response, 'mensaje', None),
                'cufe': getattr(response, 'cufe', None),
                'qr': getattr(response, 'qr', None),
                'fechaRecepcionDGI': getattr(response, 'fechaRecepcionDGI', None),
                'nroProtocoloAutorizacion': getattr(response, 'nroProtocoloAutorizacion', None),
                'fechaLimite': getattr(response, 'fechaLimite', None),
            }
            _logger.info('ISFEHKA Response: %s', json.dumps(response_dict, indent=2, ensure_ascii=False, default=str))
        except Exception as e:
            _logger.warning('Could not serialize response for logging: %s', e)
            _logger.info('ISFEHKA Response: %s', response)

        # Check if response has codigo field
        if hasattr(response, 'codigo'):
            # Success codes are '200' or '201'
            if response.codigo in ['200', '201']:
                data = {}
                
                # Handle RUC verification response
                if hasattr(response, 'infoRuc') and response.infoRuc:
                    data = {
                        'dv': response.infoRuc.dv,
                        'razonSocial': response.infoRuc.razonSocial,
                        'tipoRuc': response.infoRuc.tipoRuc,
                        'ruc': response.infoRuc.ruc,
                    }
                
                # Handle invoice submission response
                elif hasattr(response, 'cufe'):
                    data = {
                        'cufe': response.cufe,
                        'qr': getattr(response, 'qr', ''),
                        'fechaRecepcionDGI': getattr(response, 'fechaRecepcionDGI', ''),
                        'nroProtocoloAutorizacion': getattr(response, 'nroProtocoloAutorizacion', ''),
                    }

                return {
                    'success': True,
                    'data': data,
                    'message': getattr(response, 'mensaje', 'Success')
                }
            else:
                return {
                    'success': False,
                    'message': getattr(response, 'mensaje', 'Error processing request')
                }

        return {
            'success': False,
            'message': _('Invalid response from HKA service')
        } 

    def _get_tax_rate(self, line):
        """Get ITBMS tax rate for invoice line"""
        for tax in line.tax_ids:
            if tax.amount == 7:
                return '01'  # 7%
            elif tax.amount == 10:
                return '02'  # 10%
            elif tax.amount == 15:
                return '03'  # 15%
        return '00'  # Exempt 
