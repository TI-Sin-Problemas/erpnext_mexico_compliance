"""
Copyright (c) 2026, TI Sin Problemas and contributors
For license information, please see license.txt
"""

import base64
import unittest
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from lxml import etree
from satcfdi.cfdi import CFDI

CFDI_NS = "http://www.sat.gob.mx/cfd/4"
TFD_NS = "http://www.sat.gob.mx/TimbreFiscalDigital"

# Mexico keeps a single UTC-6 offset since it dropped DST in 2022.
MEXICO_UTC_OFFSET = timedelta(hours=-6)


def _code(value) -> str:
	"""Returns the SAT catalog code of an impuesto, whatever its runtime type."""
	return str(getattr(value, "code", value))


def _mexico_now() -> datetime:
	"""Returns the current time in Mexico City as a naive datetime.

	The CFDI Fecha is built from the posting date and time without a timezone
	offset, and the web service allows only a small window around its own
	clock (SAT 72-hour rule). On servers outside Mexico the posting must
	therefore be set from Mexico City's time.
	"""
	return datetime.now(UTC).replace(tzinfo=None) + MEXICO_UTC_OFFSET


def _add_timbre_fiscal(xml: str) -> str:
	"""Appends a TimbreFiscalDigital to a signed CFDI XML.

	The web service returns the signed XML plus the tax stamp; the mock
	service reproduces the same shape so the app processes it identically.
	"""
	root = etree.fromstring(xml.encode("utf-8"))
	complemento = root.find(f"{{{CFDI_NS}}}Complemento")
	if complemento is None:
		complemento = etree.SubElement(root, f"{{{CFDI_NS}}}Complemento")

	timbre = etree.SubElement(complemento, f"{{{TFD_NS}}}TimbreFiscalDigital")
	timbre.set("Version", "1.1")
	timbre.set("UUID", str(uuid.uuid4()).upper())
	timbre.set("FechaTimbrado", _mexico_now().strftime("%Y-%m-%dT%H:%M:%S"))
	# satcfdi's TFD parser expects this attribute name, which the web service
	# emits truncated instead of SAT's official "RfcProvCertificado".
	timbre.set("RfcProvCertif", "SAT970701NN3")
	timbre.set("SelloCFD", root.get("Sello"))
	timbre.set("NoCertificadoSAT", "00001000000518075181")
	timbre.set("SelloSAT", base64.b64encode(uuid.uuid4().bytes * 16).decode())

	return etree.tostring(root, xml_declaration=True, encoding="utf-8").decode()


# Tax regimes grouped by the type of taxpayer they apply to (SAT rule CFDI40141).
LEGAL_ENTITY_REGIMES = frozenset({"601", "603", "620"})
PHYSICAL_PERSON_REGIMES = frozenset(
	{"605", "606", "607", "608", "610", "611", "614", "615", "616", "621", "622", "623", "624", "625", "626"}
)


class MockStampingService:
	"""Answers the CFDI web service client locally, without network requests.

	Implements the methods the app calls on the client during the stamping
	flow: the stamp response carries the signed XML plus a TimbreFiscalDigital.
	"""

	def __init__(self):
		self.stamped: list[str] = []

	def stamp(self, cfdi) -> dict:
		"""Stamps the CFDI and records the response XML."""
		stamped = _add_timbre_fiscal(cfdi.xml_bytes().decode("utf-8"))
		self.stamped.append(stamped)
		return {"xml": stamped}

	def get_subscription(self) -> dict:
		return {"available_credits": 100}


class _SalesInvoiceStampFixture:
	"""Shared fixtures and assertions for the stamping tests."""

	@classmethod
	def _get_csd(cls) -> object:
		csds = frappe.get_all(
			"Digital Signing Certificate", fields=["name", "company"], order_by="name asc", limit=1
		)
		if not csds:
			raise unittest.SkipTest("No Digital Signing Certificate on this site")
		return csds[0]

	def setUp(self):
		self.company = self.csd.company
		self.issuer_rfc = frappe.get_doc("Digital Signing Certificate", self.csd.name).rfc
		self.customer, self.customer_address = self._get_customer()
		self.company_address = self._make_company_address()
		self.item, self.uom = self._get_item()
		self.iva = self._get_tax_account("IVA")
		self.isr = self._make_tax_account("ISR")
		self.zero_template = self._make_zero_rate_template()

	def tearDown(self):
		frappe.db.rollback()

	def _is_valid_receptor(self, customer) -> bool:
		"""Checks the RFC/regime pairing the way the web service does.

		Generic RFCs (public/foreign) and a mismatched taxpayer type are
		rejected by the web service (CFDI40141, CFDI40158), as is the issuer's
		own RFC. Legal entity RFCs have 12 characters; physical persons 13.
		"""
		rfc, regime = customer.tax_id, customer.mx_tax_regime
		if rfc == self.issuer_rfc or rfc.startswith(("XAXX", "XEXX")):
			return False
		regimes = LEGAL_ENTITY_REGIMES if len(rfc) == 12 else PHYSICAL_PERSON_REGIMES
		return regime in regimes

	def _get_customer(self) -> tuple:
		"""Finds a registered customer with its real billing address.

		The web service validates the receptor RFC against SAT's registered
		list (CFDI40143), checks the RFC/regime taxpayer pairing
		(CFDI40141/40158) and requires the receptor zip code to be the RFC's
		registered one (CFDI40147). The site's customer addresses carry those
		registered zip codes, so an existing billing address is used.
		"""
		candidates = frappe.get_all(
			"Customer",
			filters={"tax_id": ["is", "set"], "mx_tax_regime": ["is", "set"]},
			pluck="name",
			limit=50,
		)
		for name in candidates:
			candidate = frappe.get_doc("Customer", name)
			if not self._is_valid_receptor(candidate):
				continue
			links = frappe.get_all(
				"Dynamic Link",
				filters={"link_doctype": "Customer", "link_name": name, "parenttype": "Address"},
				pluck="parent",
			)
			for address in links:
				if frappe.db.get_value("Address", address, "pincode"):
					return candidate, address
		raise unittest.SkipTest("No registered customer with a billing address on this site")

	def _make_company_address(self) -> str:
		"""Creates a company address with the receptor's zip code.

		The web service requires DomicilioFiscalReceptor to equal
		LugarExpedicion (CFDI40149), so the invoice is issued from the
		receptor's zip code.
		"""
		customer_zip = frappe.db.get_value("Address", self.customer_address, "pincode")
		address = frappe.get_doc(
			{
				"doctype": "Address",
				"address_title": f"{self.company} CFDI Test",
				"address_type": "Billing",
				"address_line1": "Av. Juarez 1",
				"city": "Ciudad de Mexico",
				"pincode": customer_zip,
				"country": "Mexico",
				"links": [{"link_doctype": "Company", "link_name": self.company}],
			}
		).insert()
		return address.name

	def _get_item(self) -> tuple:
		items = frappe.get_all(
			"Item", filters={"mx_product_service_key": ["is", "set"]}, pluck="name", limit=50
		)
		for name in items:
			uom = frappe.db.get_value("Item", name, "stock_uom")
			if frappe.db.get_value("UOM", uom, "mx_uom_key"):
				return name, uom
		raise unittest.SkipTest("No item with SAT keys and a SAT UOM on this site")

	def _get_tax_account(self, tax_type: str) -> str:
		accounts = frappe.get_all(
			"Account",
			filters={"tax_type": tax_type, "company": self.company, "is_group": 0},
			pluck="name",
			limit=1,
		)
		if not accounts:
			raise unittest.SkipTest(f"No {tax_type} tax account on company {self.company}")
		return accounts[0]

	def _make_tax_account(self, tax_type: str) -> str:
		"""Creates a tax account next to the existing IVA account."""
		parent = frappe.db.get_value("Account", self.iva, "parent_account")
		return (
			frappe.get_doc(
				{
					"doctype": "Account",
					"account_name": f"Test {tax_type}",
					"company": self.company,
					"account_type": "Tax",
					"tax_type": tax_type,
					"parent_account": parent,
				}
			)
			.insert()
			.name
		)

	def _make_zero_rate_template(self) -> str:
		return (
			frappe.get_doc(
				{
					"doctype": "Item Tax Template",
					"title": "Test Zero Rate",
					"company": self.company,
					"taxes": [{"tax_type": self.iva, "tax_rate": 0}],
				}
			)
			.insert()
			.name
		)

	def _make_invoice(self, items: list, taxes: list) -> object:
		invoice = frappe.new_doc("Sales Invoice")
		invoice.company = self.company
		invoice.customer = self.customer.name
		invoice.customer_address = self.customer_address
		invoice.company_address = self.company_address
		mexico_now = _mexico_now()
		# set_posting_time keeps ERPNext from overwriting the posting with the
		# server's local clock (transaction_base.validate_posting_time).
		invoice.set_posting_time = 1
		invoice.posting_date = mexico_now.date()
		invoice.posting_time = mexico_now.strftime("%H:%M:%S")
		invoice.mx_cfdi_use = frappe.get_all("SAT CFDI Use", pluck="name", limit=1)[0]
		# A PPD payment method requires FormaPago 99, so PUE is preferred.
		options = frappe.get_all("SAT Payment Option", pluck="name")
		invoice.mx_payment_option = "PUE" if "PUE" in options else options[0]
		mode_of_payment = next(
			(
				m.name
				for m in frappe.get_all("Mode of Payment", fields=["name", "sat_payment_method"])
				if m.sat_payment_method
			),
			None,
		)
		if mode_of_payment:
			# mx_payment_mode fetches from the Mode of Payment on the UI only,
			# so it is set explicitly here.
			invoice.mode_of_payment = mode_of_payment
			invoice.mx_payment_mode = frappe.db.get_value(
				"Mode of Payment", mode_of_payment, "sat_payment_method"
			)

		for item in items:
			row = {"item_code": self.item, "uom": self.uom, **item}
			invoice.append("items", row)
		for tax in taxes:
			invoice.append("taxes", {"charge_type": "On Net Total", **tax})

		invoice.insert()
		invoice.submit()
		invoice.stamp_cfdi(self.csd.name)
		return invoice

	@staticmethod
	def _traslados(concepto) -> list:
		"""The concept's transferred taxes; parsed CFDIs key them by tax combination."""
		return list(concepto["Impuestos"]["Traslados"].values())

	@staticmethod
	def _retenciones(concepto) -> list:
		"""The concept's withheld taxes; parsed CFDIs key them by tax combination."""
		return list(concepto["Impuestos"]["Retenciones"].values())

	def test_stamp_invoice_with_transferred_and_withheld_taxes(self):
		invoice = self._make_invoice(
			items=[{"qty": 1, "rate": 100}],
			taxes=[
				{"account_head": self.iva, "rate": 16, "description": "IVA"},
				{"account_head": self.isr, "rate": -10, "description": "ISR"},
			],
		)

		self.assertTrue(invoice.mx_uuid)
		cfdi = CFDI.from_string(invoice.mx_stamped_xml.encode())
		self.assertEqual(cfdi["Total"], Decimal("106.00"))

		concepto = cfdi["Conceptos"][0]
		traslado = self._traslados(concepto)[0]
		self.assertEqual(_code(traslado["Impuesto"]), "002")
		self.assertEqual(traslado["TasaOCuota"], Decimal("0.160000"))
		self.assertEqual(traslado["Importe"], Decimal("16.00"))

		retencion = self._retenciones(concepto)[0]
		self.assertEqual(_code(retencion["Impuesto"]), "001")
		self.assertEqual(retencion["TasaOCuota"], Decimal("0.100000"))
		self.assertEqual(retencion["Importe"], Decimal("10.00"))

		impuestos = cfdi["Impuestos"]
		self.assertEqual(impuestos["TotalImpuestosTrasladados"], Decimal("16.00"))
		self.assertEqual(impuestos["TotalImpuestosRetenidos"], Decimal("10.00"))

	def test_stamp_invoice_with_per_item_rates(self):
		invoice = self._make_invoice(
			items=[
				{"qty": 1, "rate": 100, "item_tax_template": self.zero_template},
				{"qty": 1, "rate": 100},
			],
			taxes=[{"account_head": self.iva, "rate": 16, "description": "IVA"}],
		)

		self.assertTrue(invoice.mx_uuid)
		cfdi = CFDI.from_string(invoice.mx_stamped_xml.encode())
		self.assertEqual(cfdi["Total"], Decimal("216.00"))

		zero, full = cfdi["Conceptos"]
		self.assertEqual(self._traslados(zero)[0]["TasaOCuota"], Decimal("0.000000"))
		self.assertEqual(self._traslados(full)[0]["TasaOCuota"], Decimal("0.160000"))

		impuestos = cfdi["Impuestos"]
		self.assertEqual(impuestos["TotalImpuestosTrasladados"], Decimal("16.00"))
		self.assertEqual(len(impuestos["Traslados"]), 2)
		tasas = sorted(t["TasaOCuota"] for t in impuestos["Traslados"].values())
		self.assertEqual(tasas, [Decimal("0.000000"), Decimal("0.160000")])


class TestStampSalesInvoice(_SalesInvoiceStampFixture, IntegrationTestCase):
	"""Functional test of the CFDI stamping flow against the staging web service.

	Runs only on sites with the web service configured through the
	``cfdi_api_key``, ``cfdi_api_secret`` and ``cfdi_test_mode`` site config
	keys; other sites skip the class and run the mocked variant instead.
	"""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.settings = frappe.get_single("CFDI Stamping Settings")
		if not (cls.settings.api_key and cls.settings.get_secret()):
			raise unittest.SkipTest("CFDI stamping web service is not configured")
		cls.csd = cls._get_csd()


class TestStampSalesInvoiceMocked(_SalesInvoiceStampFixture, IntegrationTestCase):
	"""Stamps CFDIs against a local mock of the web service.

	Covers the same flow as the staging class, but the responses come from
	``MockStampingService``: no network requests, no credits spent. Requires
	the site fixtures the flow reads (CSD, SAT catalogs, item keys).
	"""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.csd = cls._get_csd()

	def setUp(self):
		super().setUp()
		self.service = MockStampingService()
		for target in (
			"erpnext_mexico_compliance.ws_client.get_ws_client",
			"erpnext_mexico_compliance.overrides.sales_invoice.get_ws_client",
			"erpnext_mexico_compliance.controllers.common.get_ws_client",
		):
			self.enterContext(patch(target, return_value=self.service))

	def test_stamp_response_uuid_matches_the_tax_stamp(self):
		invoice = self._make_invoice(
			items=[{"qty": 1, "rate": 100}],
			taxes=[{"account_head": self.iva, "rate": 16, "description": "IVA"}],
		)

		self.assertEqual(len(self.service.stamped), 1)
		cfdi = CFDI.from_string(invoice.mx_stamped_xml.encode())
		timbre = cfdi["Complemento"]["TimbreFiscalDigital"]
		self.assertEqual(invoice.mx_uuid, timbre["UUID"])
