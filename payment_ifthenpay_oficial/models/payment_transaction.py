# -*- coding: utf-8 -*-
import requests
import time
import logging
from odoo import models, _
from odoo.exceptions import ValidationError

_logger = logging.getLogger(__name__)

class PaymentTransaction(models.Model):
    _inherit = 'payment.transaction'

    def _get_tx_from_notification_data(self, provider_code, notification_data):
        """ Override of `payment` to find the transaction based on ifthenpay notification data.

        The amount is not part of the search: it is checked by `_process_notification_data`.

        :param str provider_code: The code of the provider that handled the transaction.
        :param dict notification_data: The notification data sent by the provider.
        :return: The transaction found.
        :rtype: recordset of `payment.transaction`
        :raise: ValidationError if the data match no transaction.
        """
        tx = super()._get_tx_from_notification_data(provider_code, notification_data)
        if provider_code != 'ifthenpay':
            return tx

        reference = notification_data.get('reference')
        if not reference:
            _logger.error("ifthenpay: Missing reference in notification data.")
            raise ValidationError(_("Missing reference in payment notification data."))

        tx = self.sudo().search([
            ('reference', '=', reference),
            ('provider_code', '=', 'ifthenpay'),
        ], limit=1)

        if not tx:
            _logger.error("ifthenpay: Transaction not found for reference %s.", reference)
            raise ValidationError(_("Payment transaction not found or invalid."))

        return tx

    def _process_notification_data(self, notification_data):
        """ Override of `payment` to process the transaction based on ifthenpay notification data.

        The origin of the data is checked by the controllers before they reach this method: the
        anti-phishing key for the server-to-server callback, the ifthenpay status API for the
        iframe callback.

        :param dict notification_data: The notification data sent by the provider.
        :return: None
        """
        super()._process_notification_data(notification_data)
        if self.provider_code != 'ifthenpay':
            return

        # The transaction may already have been confirmed (e.g. iframe callback followed by the
        # s2s callback): don't process it twice, otherwise the invoice payment is created twice.
        if self.state == 'done':
            _logger.info("ifthenpay: Transaction %s already done, notification ignored.", self.reference)
            return

        try:
            ifthenpay_payment_amount = float(notification_data.get('amount'))
        except (TypeError, ValueError):
            ifthenpay_payment_amount = None
        if ifthenpay_payment_amount is None or abs(ifthenpay_payment_amount - self.amount) > 0.001:
            _logger.warning("ifthenpay: Amount mismatch for transaction %s.", self.reference)
            self._set_error(_("Amount mismatch from ifthenpay notification."))
            return

        # Store the ifthenpay TransactionId when known: it prevents the same txid from being
        # reused to confirm another transaction.
        txid = notification_data.get('txid')
        if txid:
            self.provider_reference = txid
        elif not self.provider_reference:
            self.provider_reference = f"ifthenpay_{self.reference}"

        self._set_done()

        # Create the invoice payment right away instead of waiting for the post-processing
        # (whatever the invoice prefix: INV, FT, ...).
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
