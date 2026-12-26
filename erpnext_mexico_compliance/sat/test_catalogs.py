"""
Copyright (c) 2026, TI Sin Problemas and contributors
For license information, please see license.txt
"""

import bz2
import os
import shutil
import tempfile
import time
from unittest.mock import patch

from frappe.tests import IntegrationTestCase

from erpnext_mexico_compliance import hooks, sat
from erpnext_mexico_compliance.sat.catalogs import DOWNLOAD_PREFIX, STALE_DOWNLOAD_AGE, CatalogManager

UPDATE_FUNCTIONS = (
	sat.update_tax_regimes,
	sat.update_cfdi_uses,
	sat.update_payment_options,
	sat.update_payment_methods,
	sat.update_product_or_service_keys,
	sat.update_relationship_types,
	sat.update_units_of_measure,
)


class CatalogDownloadTestCase(IntegrationTestCase):
	"""Runs each test in its own temp dir, with a fake catalog download."""

	def setUp(self):
		self.tmp_dir = tempfile.mkdtemp()
		self.addCleanup(shutil.rmtree, self.tmp_dir, ignore_errors=True)

		tempdir_patch = patch.object(tempfile, "tempdir", self.tmp_dir)
		requests_patch = patch("erpnext_mexico_compliance.sat.catalogs.requests")
		tempdir_patch.start()
		self.requests = requests_patch.start()
		self.addCleanup(tempdir_patch.stop)
		self.addCleanup(requests_patch.stop)
		self.requests.get.return_value.content = bz2.compress(b"")

	def leftover_files(self) -> list[str]:
		return os.listdir(self.tmp_dir)


class TestCatalogUpdateCleanup(CatalogDownloadTestCase):
	def test_update_removes_download(self):
		for update in UPDATE_FUNCTIONS:
			with self.subTest(update.__name__), patch.object(CatalogManager, "update_doctype"):
				update()
				self.assertEqual(self.leftover_files(), [])

	def test_update_removes_download_on_error(self):
		for update in UPDATE_FUNCTIONS:
			with (
				self.subTest(update.__name__),
				patch.object(CatalogManager, "update_doctype") as update_doctype,
			):
				update_doctype.side_effect = RuntimeError
				with self.assertRaises(RuntimeError):
					update()
				self.assertEqual(self.leftover_files(), [])


class TestStaleDownloadCleanup(CatalogDownloadTestCase):
	def make_file(self, name: str, age: int) -> str:
		path = os.path.join(self.tmp_dir, name)
		with open(path, "wb"):
			pass
		mtime = time.time() - age
		os.utime(path, (mtime, mtime))
		return path

	def test_download_uses_prefix(self):
		with CatalogManager() as manager:
			self.assertTrue(os.path.basename(manager.db_path).startswith(DOWNLOAD_PREFIX))

	def test_download_removes_stale_downloads_only(self):
		stale = self.make_file(f"{DOWNLOAD_PREFIX}stale.db", STALE_DOWNLOAD_AGE + 60)
		recent = self.make_file(f"{DOWNLOAD_PREFIX}recent.db", 60)
		unrelated = self.make_file("unrelated.db", STALE_DOWNLOAD_AGE + 60)

		with CatalogManager():
			pass

		self.assertFalse(os.path.exists(stale))
		self.assertTrue(os.path.exists(recent))
		self.assertTrue(os.path.exists(unrelated))


class TestUpdateAllCatalogs(CatalogDownloadTestCase):
	def test_downloads_once_for_all_catalogs(self):
		with patch.object(CatalogManager, "update_doctype") as update_doctype:
			sat.update_all_catalogs()

		self.requests.get.assert_called_once()
		updated = [c.args[0] for c in update_doctype.call_args_list]
		self.assertEqual(updated, list(sat.CATALOG_DOCTYPES))
		self.assertEqual(self.leftover_files(), [])

	def test_removes_download_on_error(self):
		with patch.object(CatalogManager, "update_doctype", side_effect=[None, RuntimeError]):
			with self.assertRaises(RuntimeError):
				sat.update_all_catalogs()

		self.assertEqual(self.leftover_files(), [])

	def test_runs_weekly(self):
		weekly_long = hooks.scheduler_events["weekly_long"]
		self.assertIn("erpnext_mexico_compliance.sat.update_all_catalogs", weekly_long)
