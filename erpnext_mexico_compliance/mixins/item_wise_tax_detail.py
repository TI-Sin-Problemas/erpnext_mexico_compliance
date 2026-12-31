"""
Copyright (c) 2026, TI Sin Problemas and contributors
For license information, please see license.txt
"""

from decimal import Decimal

import frappe
from erpnext.accounts.doctype.item_wise_tax_detail.item_wise_tax_detail import (
	ItemWiseTaxDetail as BaseItemWiseTaxDetail,
)
from frappe import _
from satcfdi.create.cfd import catalogos, cfdi40


class ItemWiseTaxDetail(BaseItemWiseTaxDetail):
	"""ERPNext Item Wise Tax Detail extension"""

	def as_cfdi(self) -> cfdi40.Retencion | cfdi40.Traslado:
		"""Builds the CFDI tax node for this tax detail row.

		The rate is converted from a percentage to a six-decimal fraction.
		Negative rates are treated as withholdings (`Retencion`) and
		non-negative rates as transferred taxes (`Traslado`).

		Returns:
			cfdi40.Retencion | cfdi40.Traslado: The CFDI tax node for this detail row.

		Raises:
			frappe.ValidationError: If the tax row or the tax account
				is not found on the parent invoice.
		"""
		tax = next((t for t in self.parent_doc.taxes if t.name == self.tax_row), None)
		if not tax:
			frappe.throw(_("Tax row {} not found in invoice taxes").format(self.tax_row))

		tax_type = next((a for a in self.parent_doc.tax_accounts if a["name"] == tax.account_head), None)
		if not tax_type:
			frappe.throw(_("No tax account {} found").format(tax.account_head))

		tax_rate = Decimal(str(self.rate)) / 100
		tax_rate = tax_rate.quantize(Decimal("1.000000"))

		if self.rate < 0:
			return cfdi40.Retencion(
				impuesto=tax_type["tax_type"],
				tipo_factor=catalogos.TipoFactor.TASA,
				tasa_o_cuota=tax_rate * -1,
			)

		return cfdi40.Traslado(
			impuesto=tax_type["tax_type"],
			tipo_factor=catalogos.TipoFactor.TASA,
			tasa_o_cuota=tax_rate,
		)
