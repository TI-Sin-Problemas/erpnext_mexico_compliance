import gc
import typing as t

import click
import frappe
from frappe.utils import update_progress_bar
from rq.timeouts import JobTimeoutException

from erpnext_mexico_compliance import sat
from erpnext_mexico_compliance.controllers.common import CFDIStatus
from erpnext_mexico_compliance.utils.cfdi import get_uuid_from_xml
from erpnext_mexico_compliance.utils.decorators import activate_auto_commit
from erpnext_mexico_compliance.ws_client import get_ws_client, models


@activate_auto_commit
def set_missing_uuids(doctype: t.Literal["Sales Invoice", "Payment Entry"]):
	"""Sets the 'mx_uuid' field of all Sales Invoices or Payment Entries with the UUID extracted from their
	'mx_stamped_xml' field.

	Args:
		doctype (t.Literal["Sales Invoice", "Payment Entry"]): The doctype of the documents.
	"""
	FILTERS = {"mx_stamped_xml": ["is", "set"], "mx_uuid": ["is", "not set"]}

	query = frappe.qb.get_query(doctype, fields=["name", "mx_stamped_xml"], filters=FILTERS)
	docs = query.run()
	for idx, doc in enumerate(docs):
		name, xml = doc
		frappe.db.set_value(doctype, name, "mx_uuid", get_uuid_from_xml(xml))
		update_progress_bar(f"Setting missing UUIDs for {doctype}", idx, len(docs))


def enqueue_sat_catalogs_update():
	"""Queues the SAT Catalogs load for the current site if any catalog is empty.

	Existing catalogs are refreshed by the weekly scheduler event, not on every migrate.
	"""
	if all(frappe.db.count(doctype) for doctype in sat.CATALOG_DOCTYPES):
		return

	frappe.enqueue(
		sat.update_all_catalogs,
		queue="long",
		timeout=3600,
		job_id="sat_catalogs_update",
		deduplicate=True,
	)
	click.echo(f"Queued update of SAT Catalogs for {frappe.local.site}")


def set_cfdi_settings():
	"""Sets the CFDI Stamping Settings to the current site configuration."""
	settings = frappe.get_single("CFDI Stamping Settings")
	settings.save(ignore_version=True)


CHUNK_SIZE = 500


@activate_auto_commit
def _set_missing_cfdi_status(doctype: t.Literal["Sales Invoice", "Payment Entry"]):
	"""Sets the CFDI status of sales invoices and payment entries.

	Args:
		doctype (t.Literal["Sales Invoice", "Payment Entry"]): The doctype of the documents.
	"""
	test_mode = frappe.get_value("CFDI Stamping Settings", None, "test_mode")
	api = get_ws_client()

	try:
		while True:
			docs = frappe.get_all(
				doctype,
				filters={"mx_cfdi_status": ["is", "not set"], "mx_stamped_xml": ["is", "set"]},
				pluck="name",
				order_by="name",
				limit=CHUNK_SIZE,
			)

			if not docs:
				break

			for idx, name in enumerate(docs):
				mx_stamped_xml, ack = frappe.get_value(
					doctype, name, ["mx_stamped_xml", "cancellation_acknowledgement"]
				)

				if not mx_stamped_xml:
					continue

				if test_mode:
					status = models.CfdiStatus.DocumentStatus.ACTIVE
				else:
					try:
						status = api.get_status(mx_stamped_xml).status
					except Exception:
						status = models.CfdiStatus.DocumentStatus.ACTIVE

				if status == models.CfdiStatus.DocumentStatus.CANCELLED:
					value = CFDIStatus.CANCELLED.value

				elif status == models.CfdiStatus.DocumentStatus.ACTIVE and ack:
					value = CFDIStatus.PENDING_CANCELLATION.value

				elif status == models.CfdiStatus.DocumentStatus.ACTIVE and not ack:
					value = CFDIStatus.VALID.value

				else:
					frappe.log_error(f"Failed to set CFDI status for {doctype} {name}")
					continue

				frappe.db.set_value(doctype, name, "mx_cfdi_status", value)

				update_progress_bar(f"Setting {doctype} missing CFDI Status", idx, len(docs))

			frappe.db.commit()
			gc.collect()

	except JobTimeoutException as e:
		frappe.log_error(
			title=f"JobTimeoutException in _set_missing_cfdi_status for {doctype}", message=str(e)
		)
		frappe.enqueue(
			"erpnext_mexico_compliance.migrate.after_migrate._set_missing_cfdi_status",
			queue="long",
			doctype=doctype,
		)
		raise e


def set_missing_cfdi_status(doctype: t.Literal["Sales Invoice", "Payment Entry"]):
	"""Sets the CFDI status of sales invoices and payment entries.

	Args:
		doctype (t.Literal["Sales Invoice", "Payment Entry"]): The doctype of the documents.
	"""
	doc_qty = frappe.db.count(
		doctype, filters={"mx_cfdi_status": ["is", "not set"], "mx_stamped_xml": ["is", "set"]}
	)
	if doc_qty > CHUNK_SIZE:
		q = frappe.enqueue(
			"erpnext_mexico_compliance.migrate.after_migrate._set_missing_cfdi_status",
			queue="long",
			doctype=doctype,
		)
		click.echo(
			f"{doc_qty} {doctype} documents with missing CFDI status have been found, queue {q.func_name} has been created."
		)

	elif doc_qty > 0:
		_set_missing_cfdi_status(doctype)
	else:
		return
