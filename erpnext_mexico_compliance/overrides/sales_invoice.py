"""
Copyright (c) 2022, TI Sin Problemas and contributors
For license information, please see license.txt
"""

import sys
from datetime import datetime
from decimal import Decimal
from functools import cached_property

import frappe
from erpnext.accounts.doctype.sales_invoice import sales_invoice
from erpnext.setup.doctype.company.company import Company
from frappe import _
from frappe.contacts.doctype.address.address import Address
from frappe.utils import get_datetime
from lxml import etree
from satcfdi.create.cfd import catalogos, cfdi40
from satcfdi.exceptions import SchemaValidationError

from erpnext_mexico_compliance.controllers.common import CFDIStatus, CommonController
from erpnext_mexico_compliance.erpnext_mexico_compliance.doctype.cfdi_stamping_settings.cfdi_stamping_settings import (
	CFDIStampingSettings,
)
from erpnext_mexico_compliance.erpnext_mexico_compliance.doctype.related_sales_invoice.related_sales_invoice import (
	RelatedSalesInvoice,
)
from erpnext_mexico_compliance.utils import money_in_words
from erpnext_mexico_compliance.utils.cfdi import get_uuid_from_xml
from erpnext_mexico_compliance.utils.contacts import get_all_billing_contacts_emails
from erpnext_mexico_compliance.ws_client import get_ws_client

from .customer import Customer

# temporary hack until https://github.com/frappe/frappe/issues/27373 is fixed
if sys.path[0].rsplit("/", maxsplit=1)[-1] == "utils":
	sys.path[0] = sys.path[0].replace("apps/frappe/frappe/utils", "sites")


class SalesInvoice(CommonController, sales_invoice.SalesInvoice):
	"""ERPNext Sales Invoice override"""

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		mx_payment_option: DF.Link
		mode_of_payment: DF.Link
		mx_cfdi_use: DF.Link
		mx_payment_mode: DF.Data
		mx_stamped_xml: DF.HTMLEditor
		cancellation_reason: DF.Link
		substitute_invoice: DF.Link
		cancellation_acknowledgement: DF.HTMLEditor
		mx_addenda: DF.HTMLEditor
		mx_related_sales_invoices: DF.Table[RelatedSalesInvoice]
		mx_uuid: DF.Data

	def on_submit(self):
		"""
		Stamps the sales invoice atomatically if the
		CFDI Stamping Settings are configured to do so.

		If the CFDI Stamping Settings are configured to stamp the sales invoice
		automatically, this method will stamp the sales invoice with the first
		digital signing certificate that matches the company of the sales
		invoice. If no matching certificate is found, the sales invoice will not
		be stamped.
		"""
		super().on_submit()
		settings: CFDIStampingSettings = frappe.get_single("CFDI Stamping Settings")
		if settings.stamp_on_submit:
			csd = frappe.get_value("Default CSD", {"company": self.company}, "csd")
			# If stamping fails, do not block the submission of the sales invoice
			try:
				self.stamp_cfdi(csd)
			except Exception as e:
				frappe.msgprint(str(e), title=_("CFDI Stamping Error"))

	@property
	def subscription_duration_display(self) -> str:
		"""Returns a string displaying the service duration in a formatted manner.

		The service duration is displayed as a range between the start date and the end date, if
		both are provided. If only one of them is provided, the string will display the start or
		end date accordingly. If neither is provided, an empty string is returned.

		Examples:
		- From `start_date`
		- To `end_date`
		- From `start_date` To `end_date`

		Returns:
			str: The formatted service duration string.
		"""
		start_date = _("From {}").format(self.from_date) if self.from_date else ""
		end_date = _("To {}").format(self.to_date) if self.to_date else ""
		return f"{start_date} {end_date}".strip()

	@property
	def company_doc(self) -> Company:
		"""Company DocType that created the invoice"""
		return frappe.get_doc("Company", self.company)

	@property
	def customer_doc(self) -> Customer:
		"""Customer DocType of the invoice"""
		return frappe.get_doc("Customer", self.customer)

	@property
	def customer_address_doc(self) -> Address:
		"""Address DocType of the customer"""
		return frappe.get_doc("Address", self.customer_address)

	@cached_property
	def tax_accounts(self) -> list[dict]:
		"""Returns a list of dictionaries containing tax account information.

		The list includes the name and tax type of each account.
		The accounts are filtered by the names of the account heads in the invoice's taxes.

		Returns:
			list[dict]: A list of dictionaries containing tax account information.
		"""
		heads = [t.account_head for t in self.taxes]
		return frappe.get_list(
			"Account",
			filters={"name": ["in", heads]},
			fields=["name", "tax_type"],
		)

	def validate_company_address(self):
		"""Validates the company address on the invoice.

		This function checks if the company has an address and if it has a valid zip code.
		If any issues are found, an error message is thrown with the list of issues.

		Raises:
			frappe.ValidationError: If any issues were found.
		"""
		if self.company_address:
			address = frappe.get_doc("Address", self.company_address)
			if not address.pincode:
				link = f'<a href="{address.get_url()}">{address.name}</a>'
				frappe.throw(_("Address {0} has no zip code").format(link))
		else:
			company = self.company_doc
			link = f'<a href="{company.get_url()}">{company.name}</a>'
			frappe.throw(_("Company {0} has no address").format(link))

	def validate_customer(self):
		"""Validates the customer information on the invoice.

		This function checks if the customer has a tax ID, tax regime, and a valid billing address.
		It also checks if the customer's address has a valid zip code.
		If any issues are found, an error message is thrown with the list of issues.

		Raises:
			frappe.ValidationError: If any issues were found.
		"""
		customer_link = f'<a href="{self.customer_doc.get_url()}">{self.customer_doc.name}</a>'
		msgs = []
		if not self.customer_doc.tax_id:
			msgs.append(_("Customer {0} has no tax ID").format(customer_link))

		if not self.customer_doc.mx_tax_regime:
			msgs.append(_("Customer {0} has no tax regime").format(customer_link))

		if self.customer_address:
			address = self.customer_address_doc
			if not address.pincode:
				link = f'<a href="{address.get_url()}">{address.name}</a>'
				msgs.append(_("Customer address {0} has no zip code").format(link))
		else:
			msgs.append(_("Invoice has no billing address"))

		if len(msgs) > 0:
			frappe.throw(msgs, as_list=True)

		self.customer_doc.validate_mexican_tax_id()

	@property
	def cfdi_receiver(self) -> cfdi40.Receptor:
		"""`cfdi40.Receptor` object representing the receiver of the CFDI document for this sales
		invoice."""
		return cfdi40.Receptor(
			rfc=self.customer_doc.tax_id,
			nombre=self.customer_name.upper(),
			domicilio_fiscal_receptor=self.customer_address_doc.pincode,
			regimen_fiscal_receptor=self.customer_doc.mx_tax_regime,
			uso_cfdi=self.mx_cfdi_use,
		)

	def validate_items(self):
		for i in self.items:
			i.validate()

	@property
	def cfdi_items(self) -> list[cfdi40.Concepto]:
		"""Returns a list of `cfdi40.Concepto` objects representing the items of the CFDI document
		for this sales invoice."""
		cfdi_items = []
		for item in self.items:
			if item.amount == 0:
				continue
			discount = Decimal(str(item.discount_amount)) if item.discount_amount else None
			cfdi_items.append(
				cfdi40.Concepto(
					clave_prod_serv=item.mx_product_service_key,
					cantidad=Decimal(item.qty),
					clave_unidad=item.uom_doc.mx_uom_key,
					descripcion=item.cfdi_description,
					valor_unitario=Decimal(str(item.rate + item.discount_amount)),
					no_identificacion=item.item_code,
					descuento=discount,
					impuestos=item.cfdi_taxes,
				)
			)
		return cfdi_items

	@property
	def posting_datetime(self) -> datetime:
		"""`datetime` object representing the posting date and time of the sales invoice."""
		return get_datetime(f"{self.posting_date}T{self.posting_time}")

	def get_cfdi_voucher(self, csd) -> cfdi40.Comprobante:
		address = frappe.get_doc("Address", self.company_address)

		related_documents = {}
		for rsi in self.mx_related_sales_invoices:
			related_documents.setdefault(rsi.sat_relationship_type, []).append(rsi.uuid)

		conversion_rate = Decimal(str(self.conversion_rate)) if self.currency != "MXN" else None

		return cfdi40.Comprobante(
			emisor=csd.get_issuer(),
			lugar_expedicion=address.pincode,
			receptor=self.cfdi_receiver,
			conceptos=self.cfdi_items,
			moneda=self.currency,
			tipo_de_comprobante=catalogos.TipoDeComprobante.INGRESO,
			serie=self.cfdi_series,
			folio=self.cfdi_folio,
			forma_pago=self.mx_payment_mode,
			tipo_cambio=conversion_rate,
			metodo_pago=self.mx_payment_option,
			fecha=self.posting_datetime,
			cfdi_relacionados=[cfdi40.CfdiRelacionados(k, v) for k, v in related_documents.items()],
		)

	def send_stamp_request(self, certificate: str):
		"""Stamps a CFDI document for the current sales invoice.

		Args:
			certificate (str): The name of the Digital Signing Certificate to use for signing.
		"""
		self.validate_company_address()
		self.validate_customer()
		self.validate_items()

		try:
			cfdi = self.sign_cfdi(certificate)
		except SchemaValidationError as e:
			frappe.throw(str(e), title=_("Invalid CFDI"))

		ws = get_ws_client()
		response = ws.stamp(cfdi)
		xml = response["xml"]

		if self.mx_addenda:
			parser = etree.XMLParser(remove_blank_text=True)
			xml_element = etree.fromstring(xml.encode("utf-8"), parser=parser)
			xml_element.append(self.build_addenda())
			xml = etree.tostring(xml_element, xml_declaration=True, encoding="utf-8").decode()

		self.db_set("mx_stamped_xml", xml)
		self.db_set("mx_uuid", get_uuid_from_xml(xml))
		self.db_set("mx_cfdi_status", CFDIStatus.VALID.value)

	@property
	def requires_relationship(self) -> int:
		"""This property determines whether a relationship with another sales invoice is required
		for the current sales invoice.

		It checks if a cancellation reason is set, and if so, retrieves the corresponding
		Cancellation Reason document.

		The function returns an integer indicating whether a relationship is required, based on the
		requires_relationship field of the Cancellation Reason document.

		Returns:
			int: 1 if a relationship is required, 0 otherwise.
		"""
		if not self.cancellation_reason:
			return 0
		reason = frappe.get_doc("Cancellation Reason", self.cancellation_reason)
		return reason.requires_relationship

	@frappe.whitelist()
	def cancel(self, certificate: str = ""):
		"""Cancels the CFDI document of this sales invoice.

		Args:
			certificate (str): The name of the Digital Signing Certificate to use for cancellation.

		Returns:
			Document: The result of the cancellation operation.
		"""
		if self.is_stamped:
			return self.cancel_cfdi(certificate, "substitute_invoice")
		return super().cancel()

	@property
	def payment_entries(self) -> list[frappe._dict]:
		"""List of Payment Entries associated with the current Sales Invoice."""
		references = frappe.get_all(
			"Payment Entry Reference",
			filters={
				"reference_doctype": self.doctype,
				"reference_name": self.name,
			},
			fields=["parent"],
		)
		return frappe.get_all(
			"Payment Entry",
			filters={"name": ["in", [r.parent for r in references]]},
			fields=["name", "posting_date"],
			order_by="posting_date asc",
		)

	def set_total_in_words(self):
		if self.meta.get_field("base_in_words"):
			base_amount = abs(
				self.base_grand_total if self.is_rounded_total_disabled() else self.base_rounded_total
			)
			self.base_in_words = money_in_words(base_amount, self.company_currency)

		if self.meta.get_field("in_words"):
			amount = abs(self.grand_total if self.is_rounded_total_disabled() else self.rounded_total)
			self.in_words = money_in_words(amount, self.currency)

	def validate_taxes(self):
		"""Validates the tax rows and tax accounts on the invoice.

		Only the "On Net Total" charge type is supported for CFDI stamping,
		every tax account must have a tax type (IVA, ISR or IEPS), and no item
		may have a repeated tax combination.

		Raises:
			frappe.ValidationError: If any issues were found.
		"""
		msgs = []
		for tax in self.taxes:
			if tax.charge_type != "On Net Total":
				msgs.append(
					_(
						"Tax row {0} ({1}) uses charge type {2}. "
						'Only "On Net Total" is supported for CFDI stamping.'
					).format(tax.idx, tax.account_head, tax.charge_type)
				)

		for account in self.tax_accounts:
			if not account.get("tax_type"):
				account_name = account.get("name")
				anchor = f'<a href="/app/account/{account_name}">{account_name}</a>'
				msgs.append(_("Account {} does not have a tax type.").format(anchor))

		msgs.extend(self._get_repeated_tax_messages())

		if msgs:
			frappe.throw(msgs, as_list=True)

	def _get_repeated_tax_messages(self) -> list[str]:
		"""Builds an error message for every repeated tax combination on the items.

		SAT rejects a Concepto with a repeated Impuesto, TipoFactor and
		TasaOCuota combination in the same Impuestos node. Repeated combinations
		cannot be merged into a single node because the combined rate is not a
		valid SAT tax rate, so the invoice must be corrected while it is still
		a draft: tax rows are read-only after submit.

		Returns:
			list[str]: One message per repeated combination.
		"""
		accounts = {account["name"]: account for account in self.tax_accounts}
		seen = {}
		reported = set()
		msgs = []
		for detail in getattr(self, "_item_wise_tax_details", None) or []:
			tax = detail.tax
			if tax.charge_type != "On Net Total":
				continue
			account = accounts.get(tax.account_head)
			if not account:
				continue
			# Withholdings (negative rate) and transferred taxes are separate
			# nodes, so the kind is part of the combination.
			kind = "Retencion" if detail.rate < 0 else "Traslado"
			rate = abs(detail.rate)
			combination = (detail.item.name, kind, account["tax_type"], rate)
			if combination in seen and combination not in reported:
				msgs.append(
					_(
						"Item {0} at row {1} has a repeated tax: {2} at {3:g}%. "
						"Combine the tax rows with the same account and rate into a single row."
					).format(detail.item.item_code, detail.item.idx, account["tax_type"], rate)
				)
				reported.add(combination)
			seen[combination] = detail

		return msgs

	def validate(self):
		super().validate()
		self.validate_company_address()
		self.validate_taxes()

		# Check if all related sales invoices have been stamped
		msgs = []
		for r in self.mx_related_sales_invoices:
			if not r.uuid:
				msg = _("Related Sales Invoice {0} has not been stamped")
				msgs.append(msg.format(r.sales_invoice))

		if len(msgs) > 0:
			frappe.throw(msgs, as_list=True)  # type: ignore

	def get_billing_emails(self):
		return get_all_billing_contacts_emails(self.customer)
