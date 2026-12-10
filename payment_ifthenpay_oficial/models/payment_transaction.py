# -*- coding: utf-8 -*-
import requests
import time
import logging
from odoo import api, models

_logger = logging.getLogger(__name__)


class PaymentTransaction(models.Model):
    _inherit = 'payment.transaction'

    @api.model
    def _extract_reference(self, provider_code, payment_data):
        """ Override of `payment` to extract the reference from the ifthenpay payment data.

        :param str provider_code: The code of the provider that handled the transaction.
        :param dict payment_data: The payment data sent by the provider.
        :return: The transaction reference.
        :rtype: str
        """
        if provider_code != 'ifthenpay':
            return super()._extract_reference(provider_code, payment_data)
        return payment_data.get('reference')

    def _extract_amount_data(self, payment_data):
        """ Override of `payment` to extract the amount from the ifthenpay payment data.

        ifthenpay only processes EUR (see `const.SUPPORTED_CURRENCIES`) and doesn't send the
        currency back, so the transaction's currency is used.

        :param dict payment_data: The payment data sent by the provider.
        :return: The amount data, in the {amount: float, currency_code: str} format.
        :rtype: dict
        """
        if self.provider_code != 'ifthenpay':
            return super()._extract_amount_data(payment_data)

        try:
            amount = float(payment_data.get('amount'))
        except (TypeError, ValueError):
            amount = None  # `_validate_amount` sets the transaction in error.
        return {
            'amount': amount,
            'currency_code': self.currency_id.name,
        }

    def _apply_updates(self, payment_data):
        """ Override of `payment` to update the transaction based on the ifthenpay payment data.

        The anti-phishing key of the server-to-server callback is checked by the controller before
        the payment data reaches this method, and the amount by `_validate_amount`.

        Note: `self.ensure_one()` from `_process`

        :param dict payment_data: The payment data sent by the provider.
        :return: None
        """
        if self.provider_code != 'ifthenpay':
            return super()._apply_updates(payment_data)

        # The transaction may already have been confirmed (e.g. iframe callback followed by the
        # s2s callback): don't process it twice, otherwise the invoice payment is created twice.
        if self.state == 'done':
            _logger.info("ifthenpay: Transaction %s already done, notification ignored.", self.reference)
            return

        # Store the ifthenpay TransactionId when known: it prevents the same txid from being
        # reused to confirm another transaction.
        txid = payment_data.get('txid')
        if txid:
            self.provider_reference = txid
        elif not self.provider_reference:
            self.provider_reference = f"ifthenpay_{self.reference}"

        self._set_done()

        # Create the invoice payment right away instead of waiting for the post-processing cron.
        if self.state == 'done' and self.invoice_ids and not self.payment_id:
            _logger.info("ifthenpay: Transaction invoice %s processed", self.reference)
            self._create_payment()

        _logger.info("ifthenpay: Transaction %s processed. New state: %s", self.reference, self.state)

    def _ifthenpay_poll_status(self, tx_id_ifthen, max_attempts=10, wait_seconds=1):
        url = f'https://api.ifthenpay.com/gateway/transaction/status/get?transactionId={tx_id_ifthen}'

        attempts = 0
        while attempts < max_attempts:
            try:
                response = requests.get(url, timeout=30)

                if response.status_code == 404:
                    _logger.info("Tentativa %s/%s: transacao ainda nao encontrada (404).", attempts + 1, max_attempts)
                    attempts += 1
                    time.sleep(wait_seconds)
                    continue

                if response.status_code == 200:
                    return response.json()

                _logger.warning("Resposta inesperada %s para transacao %s", response.status_code, tx_id_ifthen)
                return None

            except requests.exceptions.RequestException as e:
                _logger.error("Erro na requisicao ao ifthenpay: %s", e)
                return None

        return None
