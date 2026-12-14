"""Swahili for every user facing string spec 0035 added or changed on the control site (AC-14)."""

import ast
import csv
import os
import re

import frappe
from frappe.tests import IntegrationTestCase
from frappe.translate import get_all_translations

import rarebooks_control
from rarebooks_control.rarebooks_control.doctype.books_lipa_namba_settings import (
	books_lipa_namba_settings,
)

PLACEHOLDER = re.compile(r"\{\d+\}")
# The billing messages spec 0035 changed: the statement time (AC-13) and the rejection email line (AC-12).
BILLING_STRINGS = (
	"Write the time as YYYY-MM-DD HH:mm, as on the M-Pesa statement.",
	"Send us your M-Pesa message again on WhatsApp or in the support chat.",
)


def translated_literals(path: str) -> list[str]:
	"""Every string literal passed first to `_()` in a Python file, read from its syntax tree."""
	with open(path, encoding="utf-8") as file:
		tree = ast.parse(file.read())
	return [
		node.args[0].value
		for node in ast.walk(tree)
		if isinstance(node, ast.Call)
		and isinstance(node.func, ast.Name)
		and node.func.id == "_"
		and node.args
		and isinstance(node.args[0], ast.Constant)
		and isinstance(node.args[0].value, str)
	]


def app_rows() -> dict[str, str]:
	path = os.path.join(os.path.dirname(rarebooks_control.__file__), "translations", "sw.csv")
	with open(path, encoding="utf-8", newline="") as file:
		return {row[0]: row[1] for row in csv.reader(file) if len(row) >= 2}


class IntegrationTestLipaNambaSwahili(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.clear_cache()
		cls.swahili = get_all_translations("sw")
		cls.strings = translated_literals(books_lipa_namba_settings.__file__) + list(BILLING_STRINGS)

	def test_the_settings_and_changed_billing_strings_have_swahili(self):
		# covers: AC-14 (every new or changed control string is translated)
		self.assertGreater(len(self.strings), 10, "the settings controller's messages were found")
		missing = [text for text in self.strings if not (self.swahili.get(text) or "").strip()]
		self.assertEqual(missing, [])

	def test_the_translations_keep_their_placeholders(self):
		# covers: AC-14 (a `{0}` lost in Swahili would drop the plan amount from the refusal)
		for text in self.strings:
			with self.subTest(text=text):
				self.assertEqual(
					sorted(PLACEHOLDER.findall(self.swahili.get(text, ""))), sorted(PLACEHOLDER.findall(text))
				)

	def test_the_retired_rejection_line_is_gone_from_the_app_file(self):
		# covers: AC-12, AC-14 (the old "send it again from the Subscription page" text is no longer shipped)
		rows = app_rows()
		self.assertFalse([source for source in rows if "from the Subscription page" in source])
		self.assertIn(BILLING_STRINGS[1], rows)
