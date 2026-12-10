# Part of Odoo. See LICENSE file for full copyright and licensing details.

SUPPORTED_CURRENCIES = (
    'EUR',
)

# Provider states in which the ifthenpay API is used. ifthenpay has no sandbox: in test mode the
# real API is used (real payments), while Odoo shows the unpublished provider to internal users only.
ACTIVE_STATES = ('enabled', 'test')

DEFAULT_PAYMENT_METHOD_CODES = {
    # Primary payment methods.
    'ifthenpay',
}

PAYMENT_STATUS_MAPPING = {
    'pending': (
        'PENDING',
        'CREATED',
        'APPROVED',  # The buyer approved a checkout order.
    ),
    'done': (
        'COMPLETED',
        'CAPTURED',
    ),
    'cancel': (
        'DECLINED',
        'DENIED',
        'VOIDED',
    ),
    'error': ('FAILED',),
}

# Events which are handled by the webhook.
HANDLED_WEBHOOK_EVENTS = [
    'CHECKOUT.ORDER.COMPLETED',
    'CHECKOUT.ORDER.APPROVED',
    'CHECKOUT.PAYMENT-APPROVAL.REVERSED',
]
