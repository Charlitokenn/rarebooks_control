# Copyright (c) 2026, RareBooks and contributors
# For license information, please see license.txt

import base64
import hashlib
import io
import re

import frappe
from frappe import _
from frappe.model.document import Document
from PIL import Image, UnidentifiedImageError

# Spec 0035 AC-7: the image a customer site caches and shows. Checked by its content, never its file name.
IMAGE_FORMATS = ("JPEG", "PNG", "WEBP")
MAX_IMAGE_BYTES = 2 * 1024 * 1024
MAX_IMAGE_SIDE = 4000
NUMBER = re.compile(r"^[0-9]{5,12}$")
WHATSAPP = re.compile(r"^[1-9][0-9]{7,14}$")
DOCTYPE = "Books Lipa Namba Settings"


class BooksLipaNambaSettings(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		account_name: DF.Data | None
		enabled: DF.Check
		image: DF.AttachImage | None
		image_amount: DF.Int
		image_hash: DF.Data | None
		number: DF.Data | None
		whatsapp_number: DF.Data | None
	# end: auto-generated types

	def validate(self):
		self.number = _digits(self.number)
		self.whatsapp_number = _digits(self.whatsapp_number)
		self.account_name = (self.account_name or "").strip() or None
		if self.enabled:
			self.check_required()
		self.check_numbers()
		self.image_hash = hashlib.sha256(self.check_image()).hexdigest() if self.image else None
		if self.enabled and self.image_amount:
			self.check_image_amount()

	def check_required(self):
		labels = {
			"image": _("Image"),
			"number": _("Number"),
			"account_name": _("Account Name"),
			"whatsapp_number": _("WhatsApp Number"),
		}
		missing = [label for field, label in labels.items() if not self.get(field)]
		if missing:
			frappe.throw(_("Fill in {0} before turning Lipa Namba on.").format(", ".join(missing)))

	def check_numbers(self):
		if self.number and not NUMBER.match(self.number):
			frappe.throw(_("The Lipa Namba must be 5 to 12 digits."))
		if not self.whatsapp_number:
			return
		if self.whatsapp_number.startswith("0"):
			frappe.throw(_("Write the number in international form, for example 255632668049."))
		if not WHATSAPP.match(self.whatsapp_number):
			frappe.throw(_("The WhatsApp number must be 8 to 15 digits in international form."))

	def check_image(self) -> bytes:
		"""The image bytes, read through the File document, once they pass the AC-7 content checks."""
		content = image_content(self.image)
		if content is None:
			frappe.throw(_("The image file could not be read. Upload it again."))
		if len(content) > MAX_IMAGE_BYTES:
			frappe.throw(_("The image must be 2 MB or smaller."))
		try:
			with Image.open(io.BytesIO(content)) as image:
				image_format, size = image.format, image.size
				image.verify()
		except (UnidentifiedImageError, OSError, SyntaxError, ValueError, Image.DecompressionBombError):
			image_format, size = None, (0, 0)
		if image_format not in IMAGE_FORMATS:
			frappe.throw(_("The image must be a JPEG, PNG or WebP picture."))
		if max(size) > MAX_IMAGE_SIDE:
			frappe.throw(_("The image must be 4000 pixels per side or smaller."))
		return content

	def check_image_amount(self):
		"""The amount printed on the image matches the plan, so the page and the image never disagree (AC-7)."""
		plan_amount = clickpesa_yearly_amount()
		if plan_amount is None:
			frappe.throw(_("There is no enabled ClickPesa Yearly plan to compare the image amount with."))
		if int(self.image_amount) != plan_amount:
			frappe.throw(
				_(
					"The image shows {0} but the ClickPesa Yearly plan is {1}. Upload a matching image or change the plan."
				).format(f"{int(self.image_amount):,}", f"{plan_amount:,}")
			)


def image_content(file_url: str | None) -> bytes | None:
	"""The bytes of the settings image through its File document's `get_content()` (AC-7, AC-8).

	Several File documents can share one URL, so the one attached to these settings comes first.
	"""
	if not file_url:
		return None
	name = frappe.db.get_value(
		"File", {"file_url": file_url, "attached_to_doctype": DOCTYPE}, "name"
	) or frappe.db.get_value("File", {"file_url": file_url}, "name")
	if not name:
		return None
	try:
		content = frappe.get_doc("File", name).get_content()
	except (OSError, frappe.DoesNotExistError):
		return None
	return content.encode() if isinstance(content, str) else content


def clickpesa_yearly_amount() -> int | None:
	"""The enabled ClickPesa Yearly plan's amount in whole TZS, never a test plan."""
	amount = frappe.db.get_value(
		"Books Plan",
		{"provider": "ClickPesa", "billing_period": "Yearly", "enabled": 1, "test_only": 0},
		"amount",
		order_by="name asc",
	)
	return int(amount) if amount is not None else None


def _digits(value) -> str | None:
	"""Trims spaces and a leading `+`; the checks then refuse anything that isn't digits (AC-7)."""
	text = re.sub(r"\s+", "", value or "")
	return text.removeprefix("+") or None


def state_block(sent_hash) -> dict:
	"""The `lipa_namba` block of a `get_state` answer to a site that sent `lipa_namba_hash` (spec 0035 AC-8).

	The image travels, base64 encoded, only when the settings are on and the site's hash differs. Its bytes are
	hashed again first, so they never travel under a hash that doesn't match them.
	"""
	settings = frappe.get_single(DOCTYPE)
	if not settings.enabled:
		return {"enabled": False, "hash": None, "number": None, "account_name": None, "whatsapp_number": None}
	block = {
		"enabled": True,
		"hash": settings.image_hash,
		"number": settings.number,
		"account_name": settings.account_name,
		"whatsapp_number": settings.whatsapp_number,
	}
	if not settings.image_hash or sent_hash == settings.image_hash:
		return block
	content = image_content(settings.image)
	if content is None or hashlib.sha256(content).hexdigest() != settings.image_hash:
		frappe.log_error("Lipa Namba image changed outside the settings", settings.image)
		return block
	return {**block, "image": base64.b64encode(content).decode()}
