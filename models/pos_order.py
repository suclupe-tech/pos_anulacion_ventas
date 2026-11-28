from odoo import models, fields
from odoo.exceptions import UserError


class PosOrder(models.Model):
    _inherit = "pos.order"

    venta_anulada = fields.Boolean(
        string="Venta Anulada",
        default=False,
    )

    motivo_anulacion = fields.Text(
        string="Motivo de Anulación",
    )

    usuario_anulacion_id = fields.Many2one(
        "res.users",
        string="Anulado por",
    )

    fecha_anulacion = fields.Datetime(
        string="Fecha de Anulación",
    )

    sunat_excluir_resumen = fields.Boolean(
        string="Excluir de Resumen SUNAT",
        default=False,
    )

    orden_reversa_id = fields.Many2one(
        "pos.order",
        string="Orden Reversa",
        readonly=True,
    )

    orden_original_anulada_id = fields.Many2one(
        "pos.order",
        string="Orden Original Anulada",
        readonly=True,
    )

    es_reversa_anulacion = fields.Boolean(
        string="Es Reversa de Anulación",
        default=False,
    )

    # Estados en los que el comprobante ya salió hacia SUNAT (o ya tiene
    # respuesta). Anular internamente en esos estados deja a Odoo y a SUNAT
    # con información distinta: para SUNAT el comprobante seguiría vigente.
    SUNAT_ESTADOS_ENVIADOS = (
        "aceptado",
        "accepted",
        "rc_enviado",
        "respuesta_sunat",
        "observado",
        "pendiente_verificacion",
        "baja_enviada",
        "baja_aceptada",
    )

    def _check_anulable_sunat(self):
        """Solo permite la anulación interna si el comprobante nunca fue
        informado a SUNAT (ni individualmente ni dentro de un resumen)."""
        self.ensure_one()

        sunat_state = getattr(self, "sunat_state", False) or ""
        en_resumen = bool(getattr(self, "sunat_rc_batch_id", False))
        con_cdr_aceptado = (getattr(self, "sunat_cdr_code", False) or "") == "0"

        if sunat_state in self.SUNAT_ESTADOS_ENVIADOS or en_resumen or con_cdr_aceptado:
            numero = getattr(self, "sunat_document_number", False) or self.name
            raise UserError(
                "No se puede anular internamente %s porque ya fue informado "
                "a SUNAT (estado: %s%s).\n\n"
                "Para anularlo corresponde emitir una Comunicación de Baja "
                "o una Nota de Crédito."
                % (
                    numero,
                    sunat_state or "sin estado",
                    ", incluido en un Resumen Diario" if en_resumen else "",
                )
            )

    def action_anular_venta(self):
        self.ensure_one()

        self._check_anulable_sunat()

        return {
            "type": "ir.actions.act_window",
            "name": "Anular Venta",
            "res_model": "pos.anular.venta.wizard",
            "view_mode": "form",
            "target": "new",
            "context": {
                "default_pos_order_id": self.id,
            },
        }

    def action_confirmar_anulacion(self, motivo):
        self.ensure_one()

        if self.venta_anulada:
            raise UserError("Esta venta ya fue anulada anteriormente.")

        # Se vuelve a validar al confirmar: entre abrir el asistente y
        # confirmar, el resumen diario pudo haber enviado el comprobante.
        self._check_anulable_sunat()

        if not self.payment_ids:
            raise UserError("La venta no tiene pagos registrados para reversar.")

        # =========================================================
        # 1. DEFINIR EN QUÉ SESIÓN POS SE REGISTRARÁ LA ANULACIÓN
        # =========================================================
        session_refund = self.session_id

        if self.session_id.state == "closed":
            session_refund = self.env["pos.session"].search(
                [
                    ("state", "=", "opened"),
                    ("config_id", "=", self.config_id.id),
                ],
                limit=1,
            )

            if not session_refund:
                raise UserError(
                    "No hay una sesión abierta de la misma caja/POS. "
                    "Abra la caja correspondiente para realizar la anulación."
                )

        # =========================================================
        # 2. MARCAR LA VENTA ORIGINAL COMO ANULADA
        # =========================================================
        self.write(
            {
                "venta_anulada": True,
                "motivo_anulacion": motivo,
                "usuario_anulacion_id": self.env.user.id,
                "fecha_anulacion": fields.Datetime.now(),
                "sunat_excluir_resumen": True,
                "sunat_state": "anulado",
                "sunat_message": "Documento anulado antes del envio a SUNAT",
            }
        )

        # =========================================================
        # 3. CREAR ORDEN REVERSA
        # =========================================================
        refund_order = self._refund()

        refund_order.write(
            {
                "session_id": session_refund.id,
                "config_id": session_refund.config_id.id,
                "es_reversa_anulacion": True,
                "orden_original_anulada_id": self.id,
                "sunat_excluir_resumen": True,
                "sunat_document_type": "NV",
                "sunat_document_number": False,
                "sunat_state": "no_aplica",
                "sunat_message": "Reversa interna por anulación de venta",
            }
        )

        # =========================================================
        # 4. CREAR PAGOS NEGATIVOS POR CADA MEDIO DE PAGO ORIGINAL
        # =========================================================
        for original_payment in self.payment_ids:
            if not original_payment.amount:
                continue

            refund_order.add_payment(
                {
                    "name": "Anulación de venta %s - %s"
                    % (self.name, original_payment.payment_method_id.name),
                    "pos_order_id": refund_order.id,
                    # Inverso exacto de cada pago, conservando su signo: con
                    # -abs() un pago negativo (vuelto mal registrado) se volvía
                    # a restar y la reversa no cuadraba con el total.
                    "amount": -original_payment.amount,
                    "payment_date": fields.Datetime.now(),
                    "payment_method_id": original_payment.payment_method_id.id,
                    "session_id": session_refund.id,
                }
            )

        # =========================================================
        # 5. VALIDAR LA ORDEN REVERSA Y DEVOLVER STOCK
        # =========================================================
        refund_order.action_pos_order_paid()
        refund_order._create_order_picking()

        # =========================================================
        # 6. RELACIONAR VENTA ORIGINAL CON SU REVERSA
        # =========================================================
        self.write(
            {
                "orden_reversa_id": refund_order.id,
            }
        )

        self.message_post(
            body="Venta anulada mediante control interno POS con reversa por medios de pago."
        )

        refund_order.message_post(
            body="Reversa interna generada por anulación de la venta %s." % self.name
        )

        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": "Venta anulada",
                "message": "La venta fue anulada correctamente.",
                "type": "success",
                "sticky": False,
            },
        }
