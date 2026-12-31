"""Copyright (c) 2025, TI Sin Problemas and contributors
For license information, please see license.txt
"""

from .catalogs import CatalogManager

# SAT CFDI Use links to SAT Tax Regime, so tax regimes go first.
CATALOG_DOCTYPES = (
	"SAT Tax Regime",
	"SAT CFDI Use",
	"SAT Payment Option",
	"SAT Payment Method",
	"SAT Product or Service Key",
	"SAT Relationship Type",
	"SAT UOM Key",
)


def update_all_catalogs():
	"""Updates every SAT catalog from a single download."""
	with CatalogManager() as manager:
		for doctype in CATALOG_DOCTYPES:
			manager.update_doctype(doctype)


def update_tax_regimes():
	with CatalogManager() as manager:
		manager.update_doctype("SAT Tax Regime")


def update_cfdi_uses():
	with CatalogManager() as manager:
		manager.update_doctype("SAT CFDI Use")


def update_payment_options():
	with CatalogManager() as manager:
		manager.update_doctype("SAT Payment Option")


def update_payment_methods():
	with CatalogManager() as manager:
		manager.update_doctype("SAT Payment Method")


def update_product_or_service_keys():
	with CatalogManager() as manager:
		manager.update_doctype("SAT Product or Service Key")


def update_relationship_types():
	with CatalogManager() as manager:
		manager.update_doctype("SAT Relationship Type")


def update_units_of_measure():
	with CatalogManager() as manager:
		manager.update_doctype("SAT UOM Key")
