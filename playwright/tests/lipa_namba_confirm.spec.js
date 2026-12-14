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
		await dialog.locator('input[data-fieldname="amount_received"]').fill("120,000");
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
	await dialog.locator('input[data-fieldname="amount_received"]').fill("120000");
	await dialog.locator('input[data-fieldname="paid_on"]').fill(data.typed.replace(" ", "T"));
	await dialog.getByRole("button", { name: "Confirm", exact: true }).click();
	await expect(page.getByText("Write the time as YYYY-MM-DD HH:mm, as on the M-Pesa statement.")).toBeVisible();
});
