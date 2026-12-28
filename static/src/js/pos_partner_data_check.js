/** @odoo-module */

// Do not charge an invoiced order whose customer cannot receive an electronic invoice (#2358).
// The rule lives on the server (res.partner.hka_pos_missing_data) so a contact fixed in the
// back office is seen at once. Checked twice: on «Pago», before any card is charged, and on
// «Validar», because customer and invoice toggle can still change on the payment screen.

import { patch } from "@web/core/utils/patch";
import { ConnectionLostError } from "@web/core/network/rpc_service";
import { Order } from "@point_of_sale/app/store/models";
import { PaymentScreen } from "@point_of_sale/app/screens/payment_screen/payment_screen";
import { ConfirmPopup } from "@point_of_sale/app/utils/confirm_popup/confirm_popup";

async function partnerDataAllowsCharge(order) {
    const { config, orm, popup } = {
        config: order.pos.config,
        orm: order.pos.orm,
        popup: order.pos.env.services.popup,
    };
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
    const { confirmed } = await popup.add(ConfirmPopup, {
        title: "Faltan datos para la factura",
        body:
            `Cliente: ${partner.name}\n\nFalta o hay que corregir:\n` +
            missing.map((item) => `• ${item}`).join("\n") +
            "\n\nComplete los datos, o cambie el cliente a CONSUMIDOR FINAL.",
        confirmText: "Editar cliente",
        cancelText: "Volver",
    });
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
