// The Lipa Namba Confirm dialog (spec 0035 AC-13), in a real browser as a Billing Manager. The payment time is
// a plain text field read in the shop's zone, so the Billing Manager's own User time zone never shifts it.
const { test, expect } = require("@playwright/test");
const { login, prepare } = require("../helpers/desk");

test.describe.configure({ mode: "serial" });

for (const zone of ["Asia/Tokyo", ""]) {
	test(`13:00 typed for a Nairobi shop is 10:00 UTC for a Billing Manager on ${zone || "no time zone"} (AC-13)`, async ({
		page,
		baseURL,
	}) => {
		// covers: AC-13
		const data = prepare(new URL(baseURL).hostname, "rarebooks_control.tests.ui_setup.prepare_lipa_namba", {
			time_zone: zone,
		});
		await login(page, data);
		await page.goto(`/app/books-lipa-namba-payment/${data.record}`);
		await page.getByRole("button", { name: "Confirm", exact: true }).click();

		const dialog = page.locator(".modal.show");
		const paidOn = dialog.locator('input[data-fieldname="paid_on"]');
		await expect(paidOn).toHaveAttribute("placeholder", "YYYY-MM-DD HH:mm");
		await dialog.locator('input[data-fieldname="amount_received"]').fill("35,000");
		await paidOn.fill(data.typed);
		await paidOn.blur();
		await expect(dialog).toContainText("Confirming sets paid until to");
		await dialog.getByRole("button", { name: "Confirm", exact: true }).click();
		await expect(dialog).toBeHidden();

		const stored = await page.evaluate(
			(name) =>
				frappe.db.get_value("Books Lipa Namba Payment", name, ["status", "paid_on"]).then((r) => r.message),
			data.record
		);
		expect(stored).toEqual({ status: "Confirmed", paid_on: data.expected_utc });
	});
}

test("a time not written YYYY-MM-DD HH:mm is refused with the message (AC-13)", async ({ page, baseURL }) => {
	// covers: AC-13
	const data = prepare(new URL(baseURL).hostname, "rarebooks_control.tests.ui_setup.prepare_lipa_namba", {
		time_zone: "Asia/Tokyo",
	});
	await login(page, data);
	await page.goto(`/app/books-lipa-namba-payment/${data.record}`);
	await page.getByRole("button", { name: "Confirm", exact: true }).click();
	const dialog = page.locator(".modal.show").first();
	await dialog.locator('input[data-fieldname="amount_received"]').fill("35000");
	await dialog.locator('input[data-fieldname="paid_on"]').fill(data.typed.replace(" ", "T"));
	await dialog.getByRole("button", { name: "Confirm", exact: true }).click();
	await expect(page.getByText("Write the time as YYYY-MM-DD HH:mm, as on the M-Pesa statement.")).toBeVisible();
});

test("the period prices the record again, and a different amount asks for a reason (spec 0053 AC-8, AC-9)", async ({
	page,
	baseURL,
}) => {
	// covers: spec 0053 AC-8, AC-9
	const data = prepare(new URL(baseURL).hostname, "rarebooks_control.tests.ui_setup.prepare_lipa_namba");
	await login(page, data);
	await page.goto(`/app/books-lipa-namba-payment/${data.record}`);
	const value = (field) => page.evaluate((name) => cur_frm.doc[name], field);
	await expect(page.locator('[data-fieldname="months"] input')).toHaveValue("1");

	// Yearly sets 12 months, going back sets 1, and the server prices the record on save.
	const period = page.locator('select[data-fieldname="billing_period"]');
	await period.selectOption("Yearly");
	await expect.poll(() => value("months")).toBe(12);
	await period.selectOption("Monthly");
	await expect.poll(() => value("months")).toBe(1);
	await page.locator('input[data-fieldname="months"]').fill("3");
	await page.locator('input[data-fieldname="months"]').blur();

	// Unsaved changes are never confirmed at the old price.
	await page.getByRole("button", { name: "Confirm", exact: true }).click();
	await expect(page.getByText("Save your changes first, then confirm.")).toBeVisible();
	// Bootstrap ignores a close while the message is still opening.
	await expect(async () => {
		await page.evaluate(() => frappe.hide_msgprint(true));
		await expect(page.locator(".modal.show")).toHaveCount(0, { timeout: 500 });
	}).toPass();
	await page.getByRole("button", { name: "Save", exact: true }).click();
	await expect.poll(() => value("amount_expected")).toBe(105000);

	// Another tab makes it 2 months: the dialog reads the record again when it opens.
	await page.evaluate(async (name) => {
		const doc = await frappe.db.get_doc("Books Lipa Namba Payment", name);
		await frappe.xcall("frappe.client.save", { doc: { ...doc, months: 2 } });
	}, data.record);
	await page.getByRole("button", { name: "Confirm", exact: true }).click();
	const dialog = page.locator(".modal.show").first();
	await expect(dialog).toContainText(/Expected.*70,000/);

	const reason = dialog.locator('textarea[data-fieldname="difference_reason"]');
	const amount = dialog.locator('input[data-fieldname="amount_received"]');
	await amount.fill("70,000");
	await amount.blur();
	await expect(reason).toBeHidden();
	await amount.fill("60 000");
	await amount.blur();
	await expect(dialog).toContainText(/Received.*60,000.*70,000 is expected/);
	await expect(reason).toBeVisible();
	await dialog.locator('input[data-fieldname="paid_on"]').fill(data.typed);
	await reason.fill("Paid the old price");
	await dialog.getByRole("button", { name: "Confirm", exact: true }).click();
	await expect(dialog).toBeHidden();
	await expect.poll(() => value("status")).toBe("Confirmed");
	expect(await value("difference_reason")).toBe("Paid the old price");
	await expect(page.locator('select[data-fieldname="billing_period"]')).toBeHidden();
});
