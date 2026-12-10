import { _t } from '@web/core/l10n/translation';
import { rpc } from '@web/core/network/rpc';
import { patch } from '@web/core/utils/patch';

import { PaymentForm } from '@payment/interactions/payment_form';

/**
 * ifthenpay payment flow:
 * 1. The customer submits the payment form; Odoo creates the transaction ('redirect' flow).
 * 2. Instead of redirecting, the ifthenpay gateway (pinpay) is opened in an iframe inside a modal.
 * 3. The gateway success/error/cancel URLs land on `/payment/ifthenpay/iframe_redirect`, which posts
 *    the URL params to this page; this page calls `/payment/ifthenpay/iframe_callback`, which posts
 *    the final status back.
 * 4. On success/pending, the customer is sent to the generic payment status page.
 */
patch(PaymentForm.prototype, {

    // #=== INTERACTION LIFECYCLE ===#

    setup() {
        super.setup(...arguments);
        this.ifthenpayTxReference = null;

        // The modal is rendered once in the website layout (see payment_form_templates.xml).
        this.ifthenpayModalEl = document.querySelector('#ifthenpay_modal');
        this.ifthenpayIframe = document.querySelector('#ifthenpay_iframe');
        this.ifthenpayLoading = document.querySelector('#ifthenpay_loading_modal');
        if (!this.ifthenpayModalEl || !this.ifthenpayIframe || !this.ifthenpayLoading) {
            return; // ifthenpay is not available on this page.
        }

        this.ifthenpayModal = window.Modal.getOrCreateInstance(this.ifthenpayModalEl, {
            backdrop: 'static',
            keyboard: false,
        });
        this.registerCleanup(() => this.ifthenpayModal.dispose());

        this.ifthenpayIframe.style.display = 'none';
        this.ifthenpayLoading.classList.add('d-none');
    },

    start() {
        super.start(...arguments);
        // Listeners can only be added once the interaction is started.
        if (this.ifthenpayModal) {
            this.addListener(this.ifthenpayModalEl, 'hidden.bs.modal', this._ifthenpayOnModalHidden.bind(this));
            this.addListener(this.ifthenpayIframe, 'load', this._ifthenpayOnIframeLoad.bind(this));
            this.addListener(window, 'message', this._ifthenpayOnIframeMessage.bind(this));
        }
        // Not awaited: the icons must not delay the payment form.
        this._ifthenpayLoadPaymentMethodIcons();
    },

    // #=== PAYMENT FLOW ===#

    /**
     * Open the ifthenpay gateway in the modal instead of redirecting the customer.
     *
     * @override method from @payment/interactions/payment_form
     */
    async _processRedirectFlow(providerCode, paymentOptionId, paymentMethodCode, processingValues) {
        if (providerCode !== 'ifthenpay') {
            return super._processRedirectFlow(...arguments);
        }

        if (!this.ifthenpayModal) {
            this._displayErrorDialog(
                _t("Configuration Error"),
                _t("An internal error has occurred: the ifthenpay payment modal has not loaded correctly on the page."),
            );
            this._enableButton(true);
            return;
        }

        this.ifthenpayLoading.classList.remove('d-none');
        this.ifthenpayIframe.style.display = 'none';
        this.ifthenpayModal.show();

        try {
            this.ifthenpayTxReference = processingValues.reference;
            const response = await this.waitFor(rpc('/payment/ifthenpay/submit_payment', {
                provider_id: this.paymentContext.providerId,
                tx_reference: this.ifthenpayTxReference,
                method_code: paymentMethodCode,
            }));

            if (response.error) {
                throw new Error(response.error);
            }
            if (!response.redirect_url) {
                throw new Error(_t("Unexpected response from the ifthenpay server."));
            }
            this.ifthenpayIframe.src = response.redirect_url;
        } catch (error) {
            console.error("ifthenpay: error while processing the payment:", error);
            this.ifthenpayTxReference = null;
            this._ifthenpayHideModal();
            this._displayErrorDialog(
                _t("Payment Failed"),
                error?.data?.message || error.message
                    || _t("An error occurred while processing the payment with ifthenpay."),
            );
            this._enableButton(true);
        }
    },

    // #=== IFTHENPAY HANDLERS ===#

    _ifthenpayOnIframeLoad() {
        this.ifthenpayLoading.classList.add('d-none');
        this.ifthenpayIframe.style.display = 'block';
        this._enableButton(true);
    },

    /**
     * When the modal is closed (by the customer or after a final status), check the transaction
     * status to decide where to go.
     */
    async _ifthenpayOnModalHidden() {
        this.ifthenpayIframe.src = '';
        this.ifthenpayLoading.classList.add('d-none');
        this.ifthenpayIframe.style.display = 'none';
        this._enableButton(true);

        const reference = this.ifthenpayTxReference;
        if (!reference) {
            return;
        }
        this.ifthenpayTxReference = null;
        try {
            const result = await this.waitFor(rpc('/payment/ifthenpay/check_transaction_status', {
                tx_reference: reference,
            }));
            if (result?.status === 'success' || result?.status === 'pending') {
                this._ifthenpayGoToStatusPage();
            } else if (result?.status === 'error') {
                this._displayErrorDialog(
                    _t("Payment Failed"), _t("The payment was not completed successfully.")
                );
            }
        } catch (error) {
            console.error("ifthenpay: error while checking the transaction status:", error);
        }
    },

    async _ifthenpayOnIframeMessage(event) {
        const data = event.data;
        if (!data || typeof data !== 'object') {
            return;
        }

        if (data.type === 'ifthenpay_loading_ready') {
            // Forward the gateway return params to the server, which processes the transaction.
            const queryString = new URLSearchParams(data.params || {}).toString();
            try {
                await this.waitFor(fetch(`/payment/ifthenpay/iframe_callback?${queryString}`));
            } catch {
                this._displayErrorDialog(
                    _t("Payment Failed"), _t("The payment with ifthenpay failed. Please try again.")
                );
            }
            this._ifthenpayHideModal(); // The status is checked when the modal is hidden.
        } else if (data.type === 'ifthenpay_payment_status') {
            const reference = this.ifthenpayTxReference;
            this.ifthenpayTxReference = null; // Avoid a second check when the modal is hidden.
            this._ifthenpayHideModal();
            if (!reference) {
                return;
            }
            if (data.status === 'success' || data.status === 'pending') {
                this._ifthenpayGoToStatusPage();
            } else if (data.status === 'failed') {
                this._displayErrorDialog(
                    _t("Payment Failed"),
                    data.message || _t("The payment with ifthenpay failed. Please try again."),
                );
            } else if (data.status === 'closed') {
                this._displayErrorDialog(
                    _t("Payment Cancelled"),
                    data.message || _t("The payment has been canceled. Please try again."),
                );
            }
        }
    },

    /**
     * Hide the modal, also when it is still opening: Bootstrap ignores `hide()` during the opening
     * transition (e.g. when the gateway URL request fails immediately).
     */
    _ifthenpayHideModal() {
        if (!this.ifthenpayModal) {
            return;
        }
        if (this.ifthenpayModal._isTransitioning) {
            this.ifthenpayModalEl.addEventListener(
                'shown.bs.modal', () => this.ifthenpayModal.hide(), { once: true }
            );
        } else {
            this.ifthenpayModal.hide();
        }
    },

    _ifthenpayGoToStatusPage() {
        // The status page monitors the transaction and redirects to the landing route of the flow
        // (shop order confirmation, invoice portal, ...).
        window.location = '/payment/status';
    },

    /**
     * Replace the default ifthenpay logo with the icons of the payment methods enabled on the
     * ifthenpay account.
     */
    async _ifthenpayLoadPaymentMethodIcons() {
        const radio = this.el.querySelector(
            'input[name="o_payment_radio"][data-provider-code="ifthenpay"]'
        );
        const option = radio?.closest('[name="o_payment_option"]');
        const iconsContainer = option?.querySelector('.ifthenpay-dynamic-icons');
        if (!iconsContainer) {
            return;
        }

        let result;
        try {
            result = await this.waitFor(rpc('/payment/ifthenpay/get_payment_methods_icons', {}));
        } catch (error) {
            console.error("ifthenpay: failed to load the payment method icons", error);
            return; // Keep the default ifthenpay logo.
        }
        if (result.error || !Array.isArray(result.data) || !result.data.length) {
            if (result.error) {
                console.error("ifthenpay API error from backend:", result.error);
            }
            return; // Keep the default ifthenpay logo.
        }

        const images = result.data.map(method => {
            const img = document.createElement('img');
            img.src = method.SmallImageUrl;
            img.alt = method.Method;
            img.style.height = '30px';
            img.style.marginRight = '6px';
            return img;
        });
        iconsContainer.replaceChildren(...images);
        iconsContainer.classList.remove('d-none');
        iconsContainer.classList.add('d-inline-flex');

        const defaultLogo = option.querySelector('span.shadow-sm');
        if (defaultLogo) {
            defaultLogo.replaceChildren(iconsContainer);
        } else {
            option.append(iconsContainer);
        }
    },
});
