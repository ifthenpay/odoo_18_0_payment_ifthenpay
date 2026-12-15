# -*- coding: utf-8 -*-
import ipaddress
import json
import requests
from odoo import models, fields, api, _
from odoo.exceptions import UserError
from urllib.parse import quote, urlparse
import logging

from odoo.addons.payment_ifthenpay_oficial import const

_logger = logging.getLogger(__name__)

class PaymentProvider(models.Model):
    _inherit = 'payment.provider'

    code = fields.Selection(
        selection_add=[('ifthenpay', 'ifthenpay gateway')], 
        ondelete={'ifthenpay': 'set default'}
    )
    
    # --- Campos de Configuração da ifthenpay ---
    # Field labels and help texts are exported for translation automatically: no `_()` here.
    ifthenpay_api_key = fields.Char("APIToken (backoffice)", required_if_provider='ifthenpay', groups='base.group_user', help="The APIToken provided by ifthenpay.")
    ifthenpay_email_account = fields.Char(
        string="E-mail",
        help="The public business email solely used to identify the account with ifthenpay",
        default=lambda self: self.env.company.email,
        readonly=True
    )
    ifthenpay_store_name = fields.Char("Store name", groups='base.group_user', help="Name of your store.", readonly=True)
    ifthenpay_gateway_key = fields.Char("Gateway Key", groups='base.group_user', required_if_provider='ifthenpay', help="Gateway Key provided by ifthenpay.", readonly=True)
    ifthenpay_expiry_days = fields.Char("Deadline", groups='base.group_user', help="Payment link expiration period.", readonly=True)
    url_base = fields.Char("URL", groups='base.group_user', help="Store URL.", readonly=True)
    ifthenpay_accounts_info = fields.Text(
        string="Accounts",
        help="List of accounts or data provided by ifthenpay. One per line.",
        readonly=True
    )

    @staticmethod
    def _ifthenpay_is_public_url(url):
        """ Whether `url` is an http(s) URL that ifthenpay and the customers can reach: not
        localhost, a single-label host name or a private/loopback/link-local IP address. """
        try:
            parsed = urlparse(url or '')
            host = parsed.hostname or ''
        except ValueError:
            return False
        if parsed.scheme not in ('http', 'https') or not host:
            return False
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            return host != 'localhost' and not host.endswith('.localhost') and '.' in host
        return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_unspecified)

    def _ifthenpay_get_base_url(self):
        """ Return the URL of this Odoo, without trailing slash: the URL of the current request,
        else the provider's website domain, else `web.base.url`.

        When that URL is not public (e.g. Odoo configured through localhost or the internal
        network), the store URL of the ifthenpay backoffice is used instead, if it is public:
        otherwise ifthenpay could not call the callback and the customer could not come back. """
        self.ensure_one()
        base_url = (self.get_base_url() or '').rstrip('/')
        if not self._ifthenpay_is_public_url(base_url):
            store_url = (self.url_base or '').strip().rstrip('/')
            if store_url and '://' not in store_url:
                store_url = 'https://' + store_url  # Typed by hand in the backoffice.
            if self._ifthenpay_is_public_url(store_url):
                _logger.info("ifthenpay: URL %s is not public, using the store URL %s instead.",
                             base_url, store_url)
                return store_url
        return base_url

    def _get_api_url(self):
        self.ensure_one()
        if self.state not in const.ACTIVE_STATES:
            return None
        return 'https://api.ifthenpay.com/gateway/pinpay/'

    def _get_supported_currencies(self):
        """ Override of `payment` to return the supported currencies. """
        supported_currencies = super()._get_supported_currencies()
        if self.code == 'ifthenpay':
            supported_currencies = supported_currencies.filtered(
                lambda c: c.name in const.SUPPORTED_CURRENCIES
            )
        return supported_currencies

    def _get_default_payment_method_codes(self):
        """ Override of `payment` to return the default payment method codes. """
        default_codes = super()._get_default_payment_method_codes()
        if self.code != 'ifthenpay':
            return default_codes
        return const.DEFAULT_PAYMENT_METHOD_CODES

    def _ifthenpay_api_create_payment_pinpay(self, transaction):
        """
        Makes a call to the ifthenpay API to generate the payment URL.
        :param transaction: The payment.transaction record.
        :return: A dictionary with the payment URL and any other relevant data from ifthenpay.
        :rtype: dict
        """
        self.ensure_one()
        result = self._get_integration_api(self.ifthenpay_api_key)
        if result is None:
            raise UserError(_("Unable to connect to ifthenpay because the provider is disabled."))
        
        api_base_url = self._get_api_url()
        if api_base_url is None:
            raise UserError(_("Unable to connect to ifthenpay because the provider is disabled."))
        api_url = api_base_url + result.get('gatewayKey')

        base_url = self._ifthenpay_get_base_url()

        selected_data_json_string = result.get('paymentData')
        payment_method = None


        if isinstance(selected_data_json_string, str):
            try:
                # Tenta converter a string JSON para um objeto Python
                selected_data_object = json.loads(selected_data_json_string)
                
                # Verifica se é um dicionário e se 'defaultPaymentMethod' existe nele
                if isinstance(selected_data_object, dict) and 'defaultPaymentMethod' in selected_data_object:
                    payment_method = selected_data_object['defaultPaymentMethod']
                else:
                    _logger.warning("ifthenpay: 'paymentData' eh JSON, mas 'defaultPaymentMethod' nao encontrado ou nao eh um dicionario.")
            except json.JSONDecodeError:
                _logger.warning("ifthenpay: 'paymentData' nao eh uma string JSON valida.")
            except Exception as e:
                _logger.error("ifthenpay: Erro inesperado ao processar 'paymentData': %s", e)
        else:
            _logger.warning("ifthenpay: 'paymentData' nao eh uma string.")

        cancel_url = quote(f"{base_url}/payment/ifthenpay/iframe_redirect?reference={transaction.reference}&amount={transaction.amount}&status=cancel")
        error_url = quote(f"{base_url}/payment/ifthenpay/iframe_redirect?reference={transaction.reference}&amount={transaction.amount}&status=error")
        success_url = quote(f"{base_url}/payment/ifthenpay/iframe_redirect?reference={transaction.reference}&amount={transaction.amount}&status=success&txid=[TRANSACTIONID]")

        ifthenpay_payload = {
            'id': transaction.reference,
            'amount': "%.2f" % transaction.amount,
            'description': transaction.id,
            'accounts': result.get('accountKeys'),
            'selected_method': None,
            'success_url': success_url,
            'error_url': error_url,
            'btnCloseUrl': cancel_url,
            'cms': 'ODOO',
            'expiryDays': result.get('expiryDays'),
            "otp": "true",
            # 'lang': request.env.lang.split('_')[0] if requests else 'pt', # Exemplo: idioma
        }

        if payment_method:
            ifthenpay_payload['selected_method'] = payment_method

        try:
            response = requests.post(api_url, json=ifthenpay_payload, timeout=30)
            response.raise_for_status() # Lança um HTTPError para respostas de erro (4xx ou 5xx)
            api_response = response.json()

            if response.status_code == 200 and api_response.get('PinpayUrl'):
                return {'payment_url': api_response['PinpayUrl'], 'raw_response': api_response}
            else:
                error_msg = api_response.get('message', 'Erro desconhecido da API ifthenpay.')
                _logger.error("Erro da API ifthenpay: %s - Resposta completa: %s", error_msg, api_response)
                raise UserError(_("Failed to create ifthenpay payment: %s") % error_msg)

        except requests.exceptions.RequestException as e:
            _logger.error("Erro de comunicacao com a API ifthenpay: %s", e)
            raise UserError(_("Unable to connect to ifthenpay. Please try again later."))
        except json.JSONDecodeError as e:
            _logger.error("Falha ao decodificar a resposta da API ifthenpay: %s", e)
            raise UserError(_("Invalid response from ifthenpay. Please contact support."))
    
    def _get_integration_api(self, token):
        self.ensure_one()
        try:
            if self.state not in const.ACTIVE_STATES:
                _logger.error("Erro por nao habilitar provider")
                return None

            url = f'https://api.ifthenpay.com/v2/cmsintegration/get/{token}/odoo'

            response = requests.post(url, timeout=60)
            response.raise_for_status()
            api_response = response.json()

            if response.status_code == 200:
                return api_response
            else:
                error_msg = api_response.get('message', 'Erro desconhecido da API ifthenpay.')
                _logger.error("Erro da API ifthenpay: %s - Resposta completa: %s", error_msg, api_response)
                raise UserError(_("Failed to create ifthenpay payment: %s") % error_msg)

        except requests.exceptions.RequestException as e:
            _logger.error("Erro de comunicação com a API ifthenpay: %s", e)
            raise UserError(_("Unable to connect to ifthenpay."))
        except json.JSONDecodeError as e:
            _logger.error("Falha ao decodificar a resposta da API ifthenpay: %s", e)
            raise UserError(_("Invalid response from ifthenpay. Please contact support."))
    
    @api.onchange('ifthenpay_api_key')
    def _onchange_ifthenpay_api_token(self):
        if not self.ifthenpay_api_key:
            self.ifthenpay_store_name = ''
            self.ifthenpay_email_account = ''
            self.ifthenpay_gateway_key = ''
            self.ifthenpay_expiry_days = ''
            self.ifthenpay_accounts_info = ''
            self.url_base = ''
            return
        self._ifthenpay_sync_from_token()

    @api.onchange('state')
    def _onchange_ifthenpay_state(self):
        """ Refresh the APIToken data when the provider goes from disabled to enabled or test mode.

        The stored data (gateway key, accounts, callback) may be outdated, or the APIToken may no
        longer exist, after the provider was disabled. A failure only warns: the state change is kept.
        """
        if (
            self.code != 'ifthenpay'
            or not self.ifthenpay_api_key
            or self._origin.state != 'disabled'
            or self.state not in const.ACTIVE_STATES
        ):
            return
        try:
            self._ifthenpay_sync_from_token()
        except UserError as e:
            return {
                'warning': {
                    'title': "ifthenpay",
                    'message': _(
                        "Unable to update the APIToken data: %s\n"
                        "Please check the APIToken in the ifthenpay backoffice.",
                        e.args[0] if e.args else e,
                    ),
                },
            }

    def _ifthenpay_sync_from_token(self):
        """ Fetch the store data of the APIToken from ifthenpay and (re)activate the callback. """
        self.ensure_one()
        try:
            result = self._get_integration_api(self.ifthenpay_api_key)
            if result is None:
                raise UserError(_("Unable to connect to ifthenpay because the provider is disabled."))
            
            accounts = result.get('accountKeys')

            cleaned_lines = []
            for part in accounts.split(";"):
                cleaned_lines.append(part.strip()) 

            self.ifthenpay_accounts_info = "\n".join(cleaned_lines)

            self.ifthenpay_store_name = result.get('storeName')
            self.ifthenpay_email_account = result.get('email')
            self.ifthenpay_gateway_key = result.get('gatewayKey')
            self.ifthenpay_expiry_days = result.get('expiryDays')
            # Store URL of the ifthenpay backoffice: fallback when the Odoo URL is not public.
            self.url_base = result.get('storeUrl')

            # The callback must reach this Odoo: use its own URL (the store URL only as fallback).
            callback = '/payment/ifthenpay/s2s_callback?amount=[AMOUNT]&reference=[ORDER_ID]&apk=[ANTI_PHISHING_KEY]'
            payload = {
                'apKey': result.get('tokenApi'),
                'chave': result.get('gatewayKey'),
                'urlCb': self._ifthenpay_get_base_url() + callback
            }
            response = requests.post('https://api.ifthenpay.com/endpoint/callback/activation/?cms=odoo', json=payload, timeout=30)
            response.raise_for_status()
            api_response = response.json()
            _logger.info("ifthenpay: active callback %s", api_response)

        except Exception as e:
            _logger.error("Erro ao buscar resposta da API ifthenpay: %s", e)
            raise UserError(_("Error retrieving response from ifthenpay API: %s") % str(e))