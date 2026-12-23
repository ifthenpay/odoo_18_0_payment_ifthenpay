# -*- coding: utf-8 -*-
import hmac
import json
import logging
from urllib.parse import unquote
from werkzeug.exceptions import BadRequest
from odoo import http
from odoo.http import request
import requests
from odoo.tools.translate import _

_logger = logging.getLogger(__name__)


def _ifthenpay_normalize_ref(value):
    return unquote(str(value or '')).strip()


class IfthenpayController(http.Controller):

    @staticmethod
    def _ifthenpay_tx_matches(tx, tx_id_ifthen, return_tx):
        """ Ensure the ifthenpay transaction returned by the status API belongs to this Odoo
        transaction: paid to this shop's gateway key, same reference (OrderId), same amount,
        and the TransactionId has not already been used to confirm another Odoo transaction. """
        expected_key = (tx.provider_id.ifthenpay_gateway_key or '').strip()
        received_key = str(return_tx.get('GatewayKey') or '').strip()
        if not expected_key or not hmac.compare_digest(received_key.encode(), expected_key.encode()):
            _logger.warning("ifthenpay: txid %s was not paid to this shop's gateway key (transaction %s).",
                            tx_id_ifthen, tx.reference)
            return False

        order_id = _ifthenpay_normalize_ref(return_tx.get('OrderId'))
        if order_id != _ifthenpay_normalize_ref(tx.reference):
            _logger.warning("ifthenpay: OrderId %s does not match transaction %s (txid %s).",
                            order_id, tx.reference, tx_id_ifthen)
            return False

        try:
            ifthenpay_amount = float(return_tx.get('Amount') or 0)
        except (TypeError, ValueError):
            ifthenpay_amount = 0.0
        if abs(ifthenpay_amount - tx.amount) > 0.001:
            _logger.warning("ifthenpay: Amount %s does not match transaction %s amount %s (txid %s).",
                            return_tx.get('Amount'), tx.reference, tx.amount, tx_id_ifthen)
            return False

        already_used = request.env['payment.transaction'].sudo().search_count([
            ('provider_code', '=', 'ifthenpay'),
            ('provider_reference', '=', tx_id_ifthen),
            ('id', '!=', tx.id),
        ])
        if already_used:
            _logger.warning("ifthenpay: txid %s already used by another transaction (current %s).",
                            tx_id_ifthen, tx.reference)
            return False

        return True

    @http.route('/payment/ifthenpay/submit_payment', type='json', auth='public', csrf=False, website=True)
    def submit_payment(self, provider_id, method_code=None, tx_reference=None, extra_data=None):
        
        provider = request.env['payment.provider'].sudo().browse(int(provider_id))

        if not provider or provider.code != 'ifthenpay':
            _logger.error("ifthenpay: Provedor de pagamento invalido ou nao ifthenpay: %s", provider_id)
            return {'error': _('Invalid payment provider.')}

        tx_reference = extra_data.get('reference') if extra_data else tx_reference
        method_code = extra_data.get('method') if extra_data else method_code

        tx = request.env['payment.transaction'].sudo().search([
            ('reference', '=', tx_reference),
            ('provider_code', '=', 'ifthenpay')
        ], limit=1)

        if not tx:
            _logger.error("ifthenpay: Transacao nao encontrada para referencia %s", tx_reference)
            return {'error': _('Transaction not found.')}

        if method_code == 'ifthenpay' or not method_code:
            try:
                api_response = provider._ifthenpay_api_create_payment_pinpay(tx)
                redirect_url = api_response.get('payment_url')

                if not redirect_url:
                    raise Exception("URL de pagamento nao retornada pela ifthenpay.")

                return {'redirect_url': redirect_url}
            except Exception as e:
                _logger.exception("ifthenpay: Erro ao obter URL de pagamento externo para tx %s: %s", tx_reference, e)
                return {'error': str(e)}
        else:
            _logger.warning("ifthenpay: Metodo de pagamento nao suportado: %s", method_code)
            return {'error': _('Unsupported payment method.')}
    
    @http.route('/payment/ifthenpay/get_payment_methods_icons', type='json', auth='public', website=True)
    def ifthenpay_get_payment_methods_icons(self):
        provider = request.env['payment.provider'].sudo().search([('code', '=', 'ifthenpay')], limit=1)

        if not provider or not provider.ifthenpay_api_key:
            _logger.warning("NOT PROVIDER")
            return {'error': 'API Key for ifthenpay not configured.'}

        integration = provider._get_integration_api(provider.ifthenpay_api_key)
        if integration is None:
            _logger.warning("NONE INTEGRATION")
            return  {'error': 'Provider disable.'}
        
        url = f'https://api.ifthenpay.com/gateway/methods/available'

        accounts = integration.get('accountKeys')

        cleaned_lines = []
        for part in accounts.split(";"):
            cleaned_lines.append(part.strip()) 

        entidades = [item.split("|")[0] for item in cleaned_lines]
        entidades = [e.upper() for e in entidades]
        tem_numerico = any(e.isdigit() for e in entidades)

        try:
            response = requests.get(url, timeout=10)
            response.raise_for_status()
            data = response.json()

            if isinstance(data, list):
                data_filter = [
                    m for m in data
                    if m.get("Entity", "").upper() in entidades
                    or (tem_numerico and m.get("Entity", "").upper() == "MB")
                ]
                return {'success': True, 'data': data_filter}
            else:
                return {'error': 'Invalid API response from ifthenpay.', 'details': data}

        except requests.exceptions.RequestException as e:
            return {'error': f'Failed to connect to ifthenpay API: {e}'}
        except json.JSONDecodeError:
            return {'error': 'Invalid JSON response from ifthenpay API.'}

    # NOVA ROTA: Para a ifthenpay enviar o status de volta para o Odoo (Webhook / Notificacao)
    @http.route('/payment/ifthenpay/s2s_callback', type='http', auth='public', website=True, csrf=False)
    def ifthenpay_s2s_callback(self, **get_params):
        # Every rejection gets the same 400 response, so that a caller cannot tell an unknown
        # reference from a wrong anti-phishing key or a wrong amount.
        rejected = BadRequest("Error: Invalid request")
        try:
            reference = get_params.get('reference')
            tx_sudo = request.env['payment.transaction'].sudo().search([
                ('reference', '=', reference),
                ('provider_code', '=', 'ifthenpay'),
            ], limit=1) if reference else None
            if not tx_sudo:
                _logger.warning("ifthenpay_s2s_callback: Transacao nao encontrada para referencia %s.", reference)
                raise rejected

            # Check the anti-phishing key before touching the transaction, so that a forged
            # callback cannot change its state.
            api_key = tx_sudo.provider_id.ifthenpay_api_key or ''
            received_key = str(get_params.get('apk') or '')
            if not api_key or not hmac.compare_digest(received_key.encode(), api_key.encode()):
                _logger.warning("ifthenpay_s2s_callback: Token recebido NAO CORRESPONDE a API Key configurada para a transacao %s. POSSIVEL TENTATIVA DE FRAUDE.",
                                tx_sudo.reference)
                raise rejected

            tx_sudo._handle_notification_data('ifthenpay', get_params)

            # Not done after processing: the amount didn't match. The changes are rolled back with
            # the 400 response. An already confirmed transaction stays done and gets "OK".
            if tx_sudo.state != 'done':
                _logger.warning("ifthenpay_s2s_callback: Transacao %s nao confirmada (estado %s): %s",
                                tx_sudo.reference, tx_sudo.state, tx_sudo.state_message)
                raise rejected

            # The customer is usually not on the payment status page here (e.g. Multibanco or MB WAY
            # paid later): post-process (confirm the order) right away instead of waiting up to 10
            # minutes for the cron. Not done in the iframe flow, where the status page does it.
            if not tx_sudo.is_post_processed:
                request.env.ref('payment.cron_post_process_payment_tx')._trigger()
            return "OK"

        except BadRequest:
            raise
        except Exception as e:
            _logger.exception("ifthenpay_s2s_callback: Erro ao processar notificacao de pagamento: %s", e)
            raise rejected

    @http.route('/payment/ifthenpay/check_transaction_status', type='json', auth='public', website=True, csrf=False)
    def ifthenpay_check_transaction_status(self, tx_reference, **kwargs):
        tx = request.env['payment.transaction'].sudo().search([('reference', '=', tx_reference)], limit=1)
        
        if not tx:
            _logger.warning("ifthenpay_check_transaction_status: Transacao Odoo nao encontrada para referencia %s.", tx_reference)
            return {'status': 'error', 'message': _('Transaction not found.')}

        if tx.state == 'done':
            return {'status': 'success'}
        elif tx.state == 'pending':
            return {'status': 'pending'}
        elif tx.state == 'cancel':
            return {'status': 'error', 'message': _('Payment cancelled.')}
        elif tx.state == 'error':
            return {'status': 'error', 'message': _('Payment error.')}
        else: # draft, authorized, etc. - assume que não foi concluído ainda
            return {'status': 'processing', 'message': _('Awaiting payment confirmation.')}

    @http.route('/payment/ifthenpay/iframe_redirect', type='http', auth='public', website=True, csrf=False)
    def ifthenpay_iframe_redirect(self, **get_params):
        _logger.info("iframe_redirect recebido (dados): %s", get_params)
        # The params are passed as a JSON string rendered in a data attribute (escaped by QWeb),
        # never injected raw in a <script>: they come from the URL.
        return request.render('payment_ifthenpay_oficial.ifthenpay_iframe_redirect_template', {
            'params_json': json.dumps(get_params),
        })


    @http.route('/payment/ifthenpay/iframe_callback', type='http', auth='public', website=True, csrf=False)
    def ifthenpay_iframe_callback(self, **get_params):
        odoo_tx_reference = get_params.get('reference')
        odoo_amount = get_params.get('amount')
        return_status = get_params.get('status')

        tx_id_ifthen = get_params.get('txid')

        tx = request.env['payment.transaction'].sudo().search([
            ('reference', '=', odoo_tx_reference),
            ('amount', '=', odoo_amount),
            ('provider_code', '=', 'ifthenpay')
        ], limit=1)

        if not tx:
            _logger.error("ifthenpay_iframe_callback: Transacao Odoo ou token invalido para referencia %s.", odoo_tx_reference)
            return request.render(
                'payment_ifthenpay_oficial.ifthenpay_iframe_error_template', 
                {'message': _('Invalid or expired transaction.'), 'title': _('An error occurred while processing the payment:')}
            )

        provider = tx.provider_id
        if not provider:
            _logger.error("ifthenpay_iframe_callback: Provedor de pagamento nao encontrado para a transacao %s.", tx.reference)
            return request.render(
                'payment_ifthenpay_oficial.ifthenpay_iframe_error_template', 
                {'message': _('Payment provider configuration error.'), 'title': _('An error occurred while processing the payment:')}
            )
        
        # in the gateway, when clicking on complete, it falls into this route, 
        # so the status goes to pending because it was not necessarily paid when clicking on 'complete', so it waits for the callback route
        if return_status == 'cancel':
            tx._set_pending(state_message=_('Payment initiated with ifthenpay, awaiting confirmation.'))
            return request.render('payment_ifthenpay_oficial.ifthenpay_iframe_post_message_template', {
                'payment_status': 'pending',
                'message': _('Your payment is being processed and awaiting confirmation. Please wait.')
            })

        if return_status == 'error':
            _logger.warning("ifthenpay: Redirecionamento de ERRO recebido para transacao %s.", tx.reference)
            if tx.state not in ('cancel', 'error'): # Evita sobrescrever um estado final de 'cancel' ou 'error'
                tx._set_error(state_message=_('An error occurred while trying to process the payment with ifthenpay. Please try again.'))
            return request.render(
                'payment_ifthenpay_oficial.ifthenpay_iframe_post_message_template', 
                {'message': _('Payment provider configuration error.'), 'title': _('An error occurred while processing the payment:')}
            )

        if tx.state == 'draft':
            if tx_id_ifthen:
                try:
                    return_tx = tx._ifthenpay_poll_status(tx_id_ifthen)

                    if return_tx and self._ifthenpay_tx_matches(tx, tx_id_ifthen, return_tx):
                        # Paid according to the ifthenpay status API (any payment method).
                        tx.sudo()._handle_notification_data('ifthenpay', get_params)
                        return request.render('payment_ifthenpay_oficial.ifthenpay_iframe_post_message_template', {
                            'payment_status': 'success',
                            'message': _('Payment completed successfully!'),
                        })
                    else:
                        tx._set_pending(state_message=_('Payment initiated with ifthenpay, awaiting confirmation.'))

                except requests.exceptions.RequestException as e:
                    _logger.error("Erro inesperado ao verificar o status da transacao %s: %s", tx_id_ifthen, e)
                    tx._set_error(state_message=_('An unexpected error occurred: %s', e))
                    return request.render('payment_ifthenpay_oficial.ifthenpay_iframe_post_message_template', {
                        'payment_status': 'failed',
                        'message': _("There was an error in the payment."),
                    })
                except Exception as e:
                    _logger.error("Erro inesperado ao verificar o status da transacao %s: %s", tx_id_ifthen, e)
                    tx._set_error(state_message=_('An unexpected error occurred: %s', e))
                    return request.render('payment_ifthenpay_oficial.ifthenpay_iframe_post_message_template', {
                        'payment_status': 'failed',
                        'message': _("There was an error in the payment."),
                    })
            else:
                tx._set_pending(state_message=_('Payment initiated with ifthenpay, awaiting confirmation.'))

        payment_status = 'pending'
        message = _('Your payment is being processed and awaiting confirmation. Please wait.')

        if tx.state == 'done':
            payment_status = 'success'
            message = _('Payment completed successfully!')
        elif tx.state == 'cancel' or tx.state == 'error':
            payment_status = 'failed'
            message = tx.state_message or _('The payment failed or was cancelled.')

        return request.render('payment_ifthenpay_oficial.ifthenpay_iframe_post_message_template', {
            'payment_status': payment_status,
            'message': message,
        })