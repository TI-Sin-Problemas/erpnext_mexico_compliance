"""
Copyright (c) 2026, TI Sin Problemas and contributors
For license information, please see license.txt
"""

from decimal import Decimal

import frappe
from erpnext.controllers.taxes_and_totals import process_item_wise_tax_details
from frappe.tests import IntegrationTestCase
from satcfdi.create.cfd import catalogos, cfdi40

COMPANY = "MX Compliance Test"


class TestSalesInvoiceCFDITaxes(IntegrationTestCase):
	"""CFDI taxes are built from the Item Wise Tax Detail rows ERPNext computes."""

	def setUp(self):
		self.company = frappe.get_doc(
			{
				"doctype": "Company",
				"company_name": COMPANY,
				"abbr": "MXT",
				"default_currency": "MXN",
				"country": "Mexico",
			}
		).insert()
		self.iva = self._tax_account("Test IVA", "IVA")
		self.isr = self._tax_account("Test ISR", "ISR")
		self.zero_template = self._tax_template("Test Zero Rate", self.iva, rate=0)
		self.na_template = self._tax_template("Test Not Applicable", self.iva, not_applicable=True)

	def tearDown(self):
		frappe.db.rollback()

	def _tax_account(self, name: str, tax_type: str) -> dict:
		"""Inserts a tax account under the company's Duties and Taxes group."""
		parent = frappe.db.get_value(
			"Account", {"company": self.company.name, "is_group": 1, "account_type": "Tax"}, "name"
		)
		return frappe.get_doc(
			{
				"doctype": "Account",
				"account_name": name,
				"company": self.company.name,
				"account_type": "Tax",
				"tax_type": tax_type,
				"parent_account": parent,
			}
		).insert()

	def _tax_template(self, title: str, account, rate: float = 0, not_applicable: bool = False):
		"""Inserts an Item Tax Template that overrides the tax rate of an account."""
		return frappe.get_doc(
			{
				"doctype": "Item Tax Template",
				"title": title,
				"company": self.company.name,
				"taxes": [
					{
						"tax_type": account.name,
						"tax_rate": rate,
						"not_applicable": 1 if not_applicable else 0,
					}
				],
			}
		).insert()

	def _tax_row(self, account, rate: float) -> dict:
		return {
			"charge_type": "On Net Total",
			"account_head": account.name,
			"rate": rate,
			"description": account.name,
		}

	def _make_invoice(self, items: list, taxes: list, **kwargs) -> object:
		"""Builds an in-memory invoice and computes its item wise tax details."""
		invoice = frappe.new_doc("Sales Invoice")
		invoice.company = self.company.name
		invoice.currency = kwargs.get("currency", "MXN")
		invoice.conversion_rate = kwargs.get("conversion_rate", 1)
		for item in items:
			invoice.append("items", item)
		for tax in taxes:
			invoice.append("taxes", tax)

		for row in [*invoice.items, *invoice.taxes]:
			row.set_new_name()

		invoice.calculate_taxes_and_totals()
		process_item_wise_tax_details(invoice)
		return invoice

	def test_row_rate_builds_transferred_tax(self):
		invoice = self._make_invoice(
			items=[{"item_name": "Item A", "qty": 1, "rate": 100}],
			taxes=[self._tax_row(self.iva, 16)],
		)
		impuestos = invoice.items[0].cfdi_taxes
		traslado = impuestos["Traslados"][0]
		self.assertEqual(traslado["Impuesto"], catalogos.Impuesto.IVA)
		self.assertEqual(traslado["TasaOCuota"], Decimal("0.160000"))
		self.assertEqual(impuestos["Retenciones"] or [], [])

	def test_item_tax_template_zero_rate(self):
		invoice = self._make_invoice(
			items=[
				{
					"item_name": "Item A",
					"qty": 1,
					"rate": 100,
					"item_tax_template": self.zero_template.name,
				}
			],
			taxes=[self._tax_row(self.iva, 16)],
		)
		traslado = invoice.items[0].cfdi_taxes["Traslados"][0]
		self.assertEqual(traslado["Impuesto"], catalogos.Impuesto.IVA)
		self.assertEqual(traslado["TasaOCuota"], Decimal("0.000000"))

	def test_per_item_rates_differ(self):
		invoice = self._make_invoice(
			items=[
				{"item_name": "Zero", "qty": 1, "rate": 100, "item_tax_template": self.zero_template.name},
				{"item_name": "Full", "qty": 1, "rate": 100},
			],
			taxes=[self._tax_row(self.iva, 16)],
		)
		rates = [item.cfdi_taxes["Traslados"][0]["TasaOCuota"] for item in invoice.items]
		self.assertEqual(rates, [Decimal("0.000000"), Decimal("0.160000")])

	def test_not_applicable_item_has_no_taxes(self):
		invoice = self._make_invoice(
			items=[
				{
					"item_name": "Exempt",
					"qty": 1,
					"rate": 100,
					"item_tax_template": self.na_template.name,
				}
			],
			taxes=[self._tax_row(self.iva, 16)],
		)
		impuestos = invoice.items[0].cfdi_taxes
		self.assertEqual(impuestos["Traslados"] or [], [])
		self.assertEqual(impuestos["Retenciones"] or [], [])

	def test_negative_rate_builds_withholding(self):
		invoice = self._make_invoice(
			items=[{"item_name": "Item A", "qty": 1, "rate": 100}],
			taxes=[self._tax_row(self.isr, -10)],
		)
		impuestos = invoice.items[0].cfdi_taxes
		retencion = impuestos["Retenciones"][0]
		self.assertEqual(retencion["Impuesto"], catalogos.Impuesto.ISR)
		self.assertEqual(retencion["TasaOCuota"], Decimal("0.100000"))
		self.assertEqual(impuestos["Traslados"] or [], [])

	def test_foreign_currency_rates_are_unchanged(self):
		invoice = self._make_invoice(
			items=[{"item_name": "Item A", "qty": 1, "rate": 100}],
			taxes=[self._tax_row(self.iva, 16)],
			currency="USD",
			conversion_rate=18,
		)
		traslado = invoice.items[0].cfdi_taxes["Traslados"][0]
		self.assertEqual(traslado["TasaOCuota"], Decimal("0.160000"))
		self.assertIsNone(traslado.get("Base"))
		self.assertIsNone(traslado.get("Importe"))

	def test_validate_taxes_rejects_unsupported_charge_type(self):
		invoice = self._make_invoice(
			items=[{"item_name": "Item A", "qty": 1, "rate": 100}],
			taxes=[
				{
					"charge_type": "Actual",
					"account_head": self.iva.name,
					"rate": 0,
					"tax_amount": 16,
					"description": self.iva.name,
				}
			],
		)
		with self.assertRaises(frappe.ValidationError) as ctx:
			invoice.validate_taxes()
		self.assertIn("Actual", str(ctx.exception))

	def test_validate_taxes_rejects_missing_tax_type(self):
		account = self._tax_account("Test No Type", "IVA")
		account.db_set("tax_type", None)
		invoice = self._make_invoice(
			items=[{"item_name": "Item A", "qty": 1, "rate": 100}],
			taxes=[self._tax_row(account, 16)],
		)
		with self.assertRaises(frappe.ValidationError) as ctx:
			invoice.validate_taxes()
		self.assertIn("does not have a tax type", str(ctx.exception))

	def test_validate_taxes_rejects_repeated_combination(self):
		invoice = self._make_invoice(
			items=[{"item_name": "Item A", "qty": 1, "rate": 100}],
			taxes=[self._tax_row(self.iva, 16), self._tax_row(self.iva, 16)],
		)
		with self.assertRaises(frappe.ValidationError) as ctx:
			invoice.validate_taxes()
		self.assertIn("repeated tax", str(ctx.exception))

	def test_validate_taxes_accepts_distinct_taxes(self):
		invoice = self._make_invoice(
			items=[{"item_name": "Item A", "qty": 1, "rate": 100}],
			taxes=[self._tax_row(self.iva, 16), self._tax_row(self.isr, -10)],
		)
		invoice.validate_taxes()

	def test_validate_taxes_accepts_distinct_rates(self):
		# Same-account rows are rejected: ERPNext resolves both rates from the
		# last row, so distinct rates require distinct accounts.
		reduced = self._tax_account("Test IVA Reduced", "IVA")
		invoice = self._make_invoice(
			items=[{"item_name": "Item A", "qty": 1, "rate": 100}],
			taxes=[self._tax_row(self.iva, 16), self._tax_row(reduced, 8)],
		)
		invoice.validate_taxes()
