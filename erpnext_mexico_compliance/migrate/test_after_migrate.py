"""
Copyright (c) 2026, TI Sin Problemas and contributors
For license information, please see license.txt
"""

from unittest.mock import patch

from frappe.tests import IntegrationTestCase

from erpnext_mexico_compliance import sat
from erpnext_mexico_compliance.migrate import after_migrate


class TestEnqueueSATCatalogsUpdate(IntegrationTestCase):
	def setUp(self):
		count_patch = patch.object(after_migrate.frappe.db, "count")
		enqueue_patch = patch.object(after_migrate.frappe, "enqueue")
		self.count = count_patch.start()
		self.enqueue = enqueue_patch.start()
		self.addCleanup(count_patch.stop)
		self.addCleanup(enqueue_patch.stop)

	def test_skips_when_all_catalogs_are_loaded(self):
		self.count.return_value = 1

		after_migrate.enqueue_sat_catalogs_update()

		self.enqueue.assert_not_called()

	def test_enqueues_single_deduplicated_job_when_a_catalog_is_empty(self):
		self.count.side_effect = lambda doctype: 0 if doctype == "SAT UOM Key" else 1

		after_migrate.enqueue_sat_catalogs_update()

		self.enqueue.assert_called_once()
		args, kwargs = self.enqueue.call_args
		self.assertEqual(args, (sat.update_all_catalogs,))
		self.assertEqual(kwargs["queue"], "long")
		self.assertTrue(kwargs["deduplicate"])
		self.assertTrue(kwargs["job_id"])
