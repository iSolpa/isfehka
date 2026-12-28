/** @odoo-module */

// Do not charge an invoiced order whose customer cannot receive an electronic invoice (#2358).
// The rule lives on the server (res.partner.hka_pos_missing_data) so a contact fixed in the
// back office is seen at once. Checked twice: on «Pago», before any card is charged, and on
// «Validar», because customer and invoice toggle can still change on the payment screen.

import { xml } from "@odoo/owl";
import { patch } from "@web/core/utils/patch";
import { ConnectionLostError } from "@web/core/network/rpc_service";
import { Order } from "@point_of_sale/app/store/models";
import { PaymentScreen } from "@point_of_sale/app/screens/payment_screen/payment_screen";
import { ConfirmPopup } from "@point_of_sale/app/utils/confirm_popup/confirm_popup";

export class PartnerDataPopup extends ConfirmPopup {
    static template = xml`
        <div class="popup popup-confirm isfehka-partner-data">
            <div class="modal-header"><h4 class="modal-title title drag-handle">Faltan datos para la factura</h4></div>
            <main class="modal-body text-start">
                <p>Cliente: <b t-esc="props.partnerName"/></p>
                <p t-foreach="props.missing" t-as="item" t-key="item" class="mb-1">• <t t-esc="item"/></p>
                <p class="mt-3 mb-0">Complete los datos, o cambie el cliente a CONSUMIDOR FINAL.</p>
            </main>
            <footer class="footer modal-footer">
                <div class="button confirm btn btn-lg btn-primary" t-on-click="confirm">Editar cliente</div>
                <div class="button cancel btn btn-lg btn-secondary" t-on-click="cancel">Volver</div>
            </footer>
        </div>`;
}

async function partnerDataAllowsCharge(order) {
    const { config, orm } = order.pos;
    const popup = order.pos.env.services.popup;
    const partner = order.get_partner();
    // Refunds are never blocked: the POS does not let the cashier change their customer.
    if (
        !config.hka_check_partner_data ||
        !order.is_to_invoice() ||
        !partner ||
        order.getHasRefundLines()
    ) {
        return true;
    }
    let missing;
    try {
        missing = await orm.silent.call("res.partner", "hka_pos_missing_data", [[partner.id]]);
    } catch (error) {
        if (error instanceof ConnectionLostError) {
            return true; // keep selling offline
        }
        // A fault in this check must not stop the store; the daily report still catches the sale.
        console.error("[ISFEHKA] Partner data check failed", error);
        return true;
    }
    if (!missing.length) {
        return true;
    }
    const { confirmed } = await popup.add(PartnerDataPopup, { partnerName: partner.name, missing });
    if (confirmed) {
        const { confirmed: saved, payload } = await order.pos.showTempScreen("PartnerListScreen", {
            partner,
            editModeProps: true,
        });
        if (saved) {
            order.set_partner(payload);
        }
    }
    return false;
}

patch(Order.prototype, {
    async pay() {
        if (this.canPay() && !(await partnerDataAllowsCharge(this))) {
            return;
        }
        return super.pay(...arguments);
    },
});

patch(PaymentScreen.prototype, {
    async _isOrderValid() {
        if (!(await super._isOrderValid(...arguments))) {
            return false;
        }
        return partnerDataAllowsCharge(this.currentOrder);
    },
});
