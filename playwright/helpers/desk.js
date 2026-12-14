// Shared desk test helpers: run a `ui_setup` function through `bench execute`, and log in through two factor
// auth (the control app turns it on for every role). Same steps as the bulk import spec's own copies.
const { execFileSync } = require("node:child_process");
const crypto = require("node:crypto");
const path = require("node:path");
const { expect } = require("@playwright/test");

function prepare(site, method, kwargs) {
	// Frappe passes NODE_PATH as <bench>/apps/frappe/node_modules; BENCH_PATH overrides it.
	const bench = process.env.BENCH_PATH || path.resolve(process.env.NODE_PATH || "", "../../..");
	const args = ["-m", "frappe.utils.bench_helper", "frappe", "--site", site, "execute", method];
	if (kwargs) {
		args.push("--kwargs", JSON.stringify(kwargs));
	}
	const output = execFileSync(path.join(bench, "env", "bin", "python"), args, {
		cwd: path.join(bench, "sites"),
		encoding: "utf8",
	});
	return JSON.parse(output.trim().split("\n").pop());
}

async function login(page, data) {
	// The calls go from the page, since Node's resolver doesn't know `*.localhost` the way Chromium does.
	await page.goto("/login");
	for (let attempt = 0; attempt < 2; attempt++) {
		const first = await post(page, { usr: data.user, pwd: data.password });
		expect(first.status, JSON.stringify(first.body)).toBe(200);
		const second = await post(page, { otp: totp(data.otp_secret), tmp_id: first.body.tmp_id });
		if (second.status === 200) {
			return;
		}
		// A code made at the end of its 30 second step can be stale on arrival; the next one is fresh.
		await page.waitForTimeout(2000);
	}
	throw new Error("login with the TOTP code failed twice");
}

function post(page, body) {
	return page.evaluate(async (data) => {
		const response = await fetch("/api/method/login", {
			method: "POST",
			headers: { "Content-Type": "application/json", Accept: "application/json" },
			body: JSON.stringify(data),
		});
		return { status: response.status, body: await response.json().catch(() => null) };
	}, body);
}

function totp(secret) {
	// RFC 6238 with SHA-1, 6 digits and 30 second steps, as pyotp's TOTP checks it.
	const alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567";
	const bits = [...secret.replace(/=+$/, "").toUpperCase()]
		.map((char) => alphabet.indexOf(char).toString(2).padStart(5, "0"))
		.join("");
	const key = Buffer.from(bits.match(/.{8}/g).map((byte) => parseInt(byte, 2)));
	const counter = Buffer.alloc(8);
	counter.writeBigUInt64BE(BigInt(Math.floor(Date.now() / 30000)));
	const hash = crypto.createHmac("sha1", key).update(counter).digest();
	const offset = hash[hash.length - 1] & 15;
	return String((hash.readUInt32BE(offset) & 0x7fffffff) % 1000000).padStart(6, "0");
}

module.exports = { login, prepare };
