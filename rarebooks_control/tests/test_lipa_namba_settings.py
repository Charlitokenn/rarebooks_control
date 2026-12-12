"""Spec 0035: Books Lipa Namba Settings (AC-7) and the `lipa_namba` block of a signed `get_state` answer (AC-8).

Every number here is made up: the real Lipa Namba lives only in the settings on the live control site (AC-5).
"""

import base64
import hashlib
import io
import os
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from PIL import Image

from rarebooks_control import api
from rarebooks_control.tests.control import answer, call, issued, make_plan, reset_billing
from rarebooks_control.tests.data_model import (
	BILLING_MANAGER,
	REMOVAL_MANAGER,
	SYSTEM_MANAGER,
	make_role_users,
	make_site,
)

SETTINGS = "Books Lipa Namba Settings"
NUMBER = "12345678"
WHATSAPP = "255700000001"


def picture(image_format="PNG", size=(40, 30)) -> bytes:
	buffer = io.BytesIO()
	Image.new("RGB", size, (200, 30, 30)).save(buffer, format=image_format)
	return buffer.getvalue()


class SettingsTestCase(IntegrationTestCase):
	def setUp(self):
		reset_billing()
		frappe.db.delete("Books Plan")
		self.plan = make_plan(amount=120000)
		self.paths = []
		self.addCleanup(self.remove_files)

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		frappe.clear_document_cache(SETTINGS, SETTINGS)
		super().tearDown()

	def remove_files(self):
		for path in self.paths:
			if os.path.exists(path):
				os.remove(path)

	def attach(self, content: bytes, name="lipa.png") -> str:
		file = frappe.get_doc(
			{
				"doctype": "File",
				"file_name": f"{frappe.generate_hash(length=8)}-{name}",
				"content": content,
				"is_private": 0,
				"attached_to_doctype": SETTINGS,
				"attached_to_name": SETTINGS,
			}
		).insert(ignore_permissions=True)
		self.paths.append(file.get_full_path())
		return file.file_url

	def save(self, **values):
		settings = frappe.get_single(SETTINGS)
		settings.update(
			{
				"enabled": 1,
				"number": NUMBER,
				"account_name": "LIPA DUKA LA MFANO",
				"whatsapp_number": WHATSAPP,
				"image_amount": None,
				**values,
			}
		)
		if "image" not in values:
			settings.image = self.attach(picture())
		settings.save()
		return settings


class IntegrationTestSettings(SettingsTestCase):
	def test_a_save_hashes_the_image_bytes(self):
		# covers: AC-7 (image_hash is the SHA256 of the bytes, through get_content)
		content = picture("JPEG")
		settings = self.save(image=self.attach(content, "lipa.jpg"))
		self.assertEqual(settings.image_hash, hashlib.sha256(content).hexdigest())
		self.assertRegex(settings.image_hash, r"^[0-9a-f]{64}$")

	def test_enabled_needs_every_field(self):
		# covers: AC-7 (required when enabled)
		for field in ("number", "account_name", "whatsapp_number"):
			with self.subTest(field=field):
				self.assertRaises(frappe.ValidationError, self.save, **{field: None})
		self.assertRaises(frappe.ValidationError, self.save, image=None)

	def test_disabled_settings_save_empty(self):
		settings = self.save(enabled=0, image=None, number=None, account_name=None, whatsapp_number=None)
		self.assertFalse(settings.image_hash)

	def test_numbers_are_trimmed_and_checked(self):
		# covers: AC-7 (spaces and a leading + go; a leading 0 and bad lengths are refused)
		settings = self.save(number=" 1234 5678 ", whatsapp_number="+255 700 000 001")
		self.assertEqual((settings.number, settings.whatsapp_number), (NUMBER, WHATSAPP))
		self.assertRaisesRegex(
			frappe.ValidationError, "international form, for example", self.save, whatsapp_number="0700000001"
		)
		for value in ("2557", "1234567890123456", "25570000000a"):
			with self.subTest(whatsapp=value):
				self.assertRaises(frappe.ValidationError, self.save, whatsapp_number=value)
		for value in ("1234", "1234567890123", "12a45678"):
			with self.subTest(number=value):
				self.assertRaises(frappe.ValidationError, self.save, number=value)

	def test_the_image_is_checked_by_its_content(self):
		# covers: AC-7 (JPEG, PNG or WebP by content, not by the file name)
		self.assertEqual(len(self.save(image=self.attach(picture("WEBP"), "lipa.webp")).image_hash), 64)
		for content in (b"%PDF-1.4 not a picture", picture("GIF"), picture("PNG")[:40]):
			with self.subTest(content=content[:8]):
				self.assertRaisesRegex(
					frappe.ValidationError,
					"JPEG, PNG or WebP",
					self.save,
					image=self.attach(content, "x.png"),
				)

	def test_the_image_size_limits(self):
		# covers: AC-7 (2 MB at most, 4000 pixels per side at most)
		self.assertRaisesRegex(
			frappe.ValidationError, "4000 pixels", self.save, image=self.attach(picture(size=(4001, 10)))
		)
		with patch(
			"rarebooks_control.rarebooks_control.doctype.books_lipa_namba_settings.books_lipa_namba_settings.MAX_IMAGE_BYTES",
			100,
		):
			self.assertRaisesRegex(frappe.ValidationError, "2 MB", self.save)

	def test_the_image_amount_must_match_the_yearly_plan(self):
		# covers: AC-7 (300,000 on the image while the plan is 120,000 is refused; a test plan doesn't count)
		make_plan(amount=1000, test_only=1)
		with self.assertRaises(frappe.ValidationError) as refused:
			self.save(image_amount=300000)
		self.assertIn(
			"The image shows 300,000 but the ClickPesa Yearly plan is 120,000", str(refused.exception)
		)
		self.assertEqual(self.save(image_amount=120000).image_amount, 120000)
		self.assertFalse(self.save(enabled=0, image_amount=300000).enabled)


class IntegrationTestSettingsPermissions(SettingsTestCase):
	def test_billing_manager_writes_others_only_read(self):
		# covers: AC-7 (Billing Manager writes; System Manager and Removal Manager read; nobody deletes)
		make_role_users()
		frappe.set_user(BILLING_MANAGER)
		self.assertTrue(frappe.has_permission(SETTINGS, "write"))
		self.assertFalse(frappe.has_permission(SETTINGS, "delete"))
		for user in (SYSTEM_MANAGER, REMOVAL_MANAGER):
			with self.subTest(user=user):
				frappe.set_user(user)
				self.assertTrue(frappe.has_permission(SETTINGS, "read"))
				self.assertFalse(frappe.has_permission(SETTINGS, "write"))
				self.assertFalse(frappe.has_permission(SETTINGS, "delete"))

	def test_a_user_with_no_billing_role_reads_nothing(self):
		user = "no-billing-role@example.com"
		if not frappe.db.exists("User", user):
			frappe.get_doc(
				{"doctype": "User", "email": user, "first_name": "Clerk", "send_welcome_email": 0}
			).insert(ignore_permissions=True)
		frappe.set_user(user)
		self.assertFalse(frappe.has_permission(SETTINGS, "read"))


def state_body(site, **values):
	return {
		"site": site,
		"issued_at": issued(),
		"trial_ends_on": "2026-12-08",
		"time_zone": "Africa/Dar_es_Salaam",
		"language": "sw",
		"company_name": "Duka la Mama",
		**values,
	}


class IntegrationTestStateBlock(SettingsTestCase):
	def setUp(self):
		super().setUp()
		self.row = make_site("duka.rarebooks.app")
		self.secret = self.row.get_password("control_secret")

	def get_state(self, **values) -> dict:
		response = call(api.get_state, state_body(self.row.name, **values), self.secret)
		self.assertEqual(response.status_code, 200)
		return answer(response, self.secret)

	def test_a_new_hash_gets_the_image_bytes(self):
		# covers: AC-8 (bytes only when enabled and the hashes differ)
		content = picture()
		settings = self.save(image=self.attach(content))
		block = self.get_state(lipa_namba_hash=None)["lipa_namba"]
		self.assertEqual(
			{key: block[key] for key in ("enabled", "hash", "number", "account_name", "whatsapp_number")},
			{
				"enabled": True,
				"hash": settings.image_hash,
				"number": NUMBER,
				"account_name": "LIPA DUKA LA MFANO",
				"whatsapp_number": WHATSAPP,
			},
		)
		self.assertEqual(base64.b64decode(block["image"]), content)
		self.assertIn("image", self.get_state(lipa_namba_hash="0" * 64)["lipa_namba"])

	def test_the_same_hash_gets_no_bytes(self):
		# covers: AC-8 (a normal pull stays small)
		settings = self.save()
		block = self.get_state(lipa_namba_hash=settings.image_hash)["lipa_namba"]
		self.assertNotIn("image", block)
		self.assertEqual(block["hash"], settings.image_hash)

	def test_disabled_settings_send_enabled_false_and_no_bytes(self):
		# covers: AC-8
		self.save(enabled=0)
		block = self.get_state(lipa_namba_hash=None)["lipa_namba"]
		self.assertEqual(block["enabled"], False)
		self.assertNotIn("image", block)
		self.assertIsNone(block["number"])

	def test_no_key_gets_no_block(self):
		# covers: AC-8 (a PayPal site or an older release)
		self.save()
		self.assertNotIn("lipa_namba", self.get_state())

	def test_bytes_changed_outside_the_settings_never_travel(self):
		# covers: AC-8 (hashed again before sending; a mismatch is logged and sent without bytes)
		settings = self.save()
		with open(self.paths[-1], "wb") as changed:
			changed.write(picture(size=(5, 5)))
		with patch(
			"rarebooks_control.rarebooks_control.doctype.books_lipa_namba_settings.books_lipa_namba_settings.frappe.log_error"
		) as log_error:
			block = self.get_state(lipa_namba_hash=None)["lipa_namba"]
		self.assertNotIn("image", block)
		self.assertEqual(block["hash"], settings.image_hash)
		self.assertEqual(log_error.call_args.args[0], "Lipa Namba image changed outside the settings")
