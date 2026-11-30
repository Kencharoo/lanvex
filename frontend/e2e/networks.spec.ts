import { expect, test, type Page } from "@playwright/test";

const NETBOX = "http://127.0.0.1:18001";

async function signIn(page: Page) {
  await page.goto("/networks");
  await page.getByLabel("Username").fill("e2e-admin");
  await page.getByLabel("Password").fill("e2e-admin-password");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("heading", { name: "Networks" })).toBeVisible();
}

test.beforeEach(async ({ request }) => {
  await request.post(`${NETBOX}/__reset__`);
});

test("rejects a wrong password without revealing which part was wrong", async ({ page }) => {
  await page.goto("/");
  await page.getByLabel("Username").fill("e2e-admin");
  await page.getByLabel("Password").fill("not-the-password");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByText("Incorrect username or password.")).toBeVisible();
});

test("lists prefixes from NetBox with hierarchy and utilization", async ({ page }) => {
  await signIn(page);
  const row = page.getByRole("row", { name: /10\.10\.10\.0\/24/ });
  await expect(row).toContainText("Staff LAN");
  await expect(row).toContainText("52%");
});

test("creates a prefix through the wizard and persists it in NetBox", async ({ page, request }) => {
  await signIn(page);
  await page.getByRole("button", { name: "New network" }).first().click();
  await page.getByLabel("Name", { exact: true }).fill("E2E lab");
  await page.getByLabel("Prefix", { exact: true }).fill("10.10.40.9/24");
  await expect(page.getByText(/Host bits are set/)).toBeVisible();
  await page.getByRole("button", { name: "Use 10.10.40.0/24" }).click();
  await expect(page.getByText("Will be nested under 10.10.0.0/16 (Koblenz campus).")).toBeVisible();
  await page.getByRole("button", { name: "Continue" }).click();
  await page.getByRole("button", { name: "Continue" }).click();

  await expect(page.getByLabel("Gateway", { exact: true })).toHaveValue("10.10.40.1/24");
  await page.getByLabel("Gateway", { exact: true }).fill("10.10.40.255/24");
  await expect(page.getByText(/broadcast address/)).toBeVisible();
  await expect(page.getByRole("button", { name: "Continue" })).toBeDisabled();
  await page.getByLabel("Gateway", { exact: true }).fill("10.10.40.1/24");
  await page.getByRole("button", { name: "Continue" }).click();

  await page.getByRole("button", { name: "Create network" }).click();
  await expect(page.getByText("Created 10.10.40.0/24")).toBeVisible();
  await expect(page.getByText("Recorded in NetBox. No device configuration was changed.")).toBeVisible();

  // Verify on the NetBox side, not through Lanvex.
  const headers = { Authorization: "Token e2e" };
  const prefixes = await (await request.get(`${NETBOX}/api/ipam/prefixes/?prefix=10.10.40.0/24`, { headers })).json();
  expect(prefixes.count).toBe(1);
  expect(prefixes.results[0].description).toBe("E2E lab");
  const gw = await (await request.get(`${NETBOX}/api/ipam/ip-addresses/?address=10.10.40.1/24`, { headers })).json();
  expect(gw.results[0].tags.map((t: { slug: string }) => t.slug)).toContain("lanvex-gateway");

  // The new prefix opens in the detail panel; Escape closes it.
  await expect(page.getByRole("dialog", { name: "10.10.40.0/24" })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog")).toHaveCount(0);

  // The action is in the audit log.
  await page.getByRole("link", { name: "Activity & Audit Logs" }).click();
  await expect(page.getByRole("row", { name: /Created prefix.*10\.10\.40\.0\/24/ }).first()).toBeVisible();
});

test("blocks a duplicate prefix before anything is written", async ({ page }) => {
  await signIn(page);
  await page.getByRole("button", { name: "New network" }).first().click();
  await page.getByLabel("Prefix", { exact: true }).fill("10.10.10.0/24");
  await expect(page.getByText("10.10.10.0/24 already exists in the global table.")).toBeVisible();
  await expect(page.getByRole("button", { name: "Continue" })).toBeDisabled();
});

test("delete requires typing the prefix", async ({ page }) => {
  await signIn(page);
  await page.getByRole("row", { name: /10\.10\.128\.0\/20/ }).click();
  await page.getByRole("button", { name: "Prefix actions" }).click();
  await page.getByRole("menuitem", { name: "Delete prefix" }).click();
  const confirm = page.getByRole("button", { name: "Delete prefix" });
  await expect(confirm).toBeDisabled();
  await page.getByLabel("Type 10.10.128.0/20 to confirm").fill("10.10.128.0/20");
  await confirm.click();
  await expect(page.getByText("Deleted 10.10.128.0/20")).toBeVisible();
  await expect(page.getByRole("row", { name: /10\.10\.128\.0\/20/ })).toHaveCount(0);
});

test("a prefix's scope and tenant, and an address's tenant and NAT", async ({ page, request }) => {
  const headers = { Authorization: "Token e2e" };
  await signIn(page);
  await page.getByRole("row", { name: /10\.10\.20\.0\/24/ }).click();
  await page.getByRole("button", { name: "Prefix actions" }).click();
  await page.getByRole("menuitem", { name: "Edit details" }).click();
  const edit = page.getByRole("dialog", { name: "Edit 10.10.20.0/24" });
  await edit.getByLabel("Used at").selectOption("dcim.location");
  await edit.getByLabel("Location").selectOption({ label: "Building A (Koblenz HQ)" });
  await edit.getByLabel("Tenant").selectOption({ label: "School" });
  await edit.getByRole("button", { name: "Save changes" }).click();
  await expect(page.getByText("Saved 10.10.20.0/24")).toBeVisible();
  const prefix = (await (await request.get(`${NETBOX}/api/ipam/prefixes/?prefix=10.10.20.0/24`, { headers })).json()).results[0];
  expect([prefix.scope_type, prefix.scope.name, prefix.tenant.name]).toEqual(["dcim.location", "Building A", "School"]);

  // The PBX gets a public address translated to it.
  await request.post(`${NETBOX}/api/ipam/ip-addresses/`, { headers, data: { address: "198.51.100.20/32", status: "active", tags: [] } });
  await page.goto("/ip-addresses?q=198.51.100.20");
  await page.getByRole("button", { name: "Actions for 198.51.100.20/32" }).click();
  await page.getByRole("menuitem", { name: "Edit…" }).click();
  const ip = page.getByRole("dialog", { name: "Edit 198.51.100.20/32" });
  await ip.getByLabel("NAT inside").fill("10.10.20.9");
  await ip.getByRole("button", { name: "Save changes" }).click();
  await expect(ip.getByText("10.10.20.9 is not documented. Add it first.")).toBeVisible();
  await ip.getByLabel("NAT inside").fill("10.10.20.5");
  await ip.getByLabel("Tenant").selectOption({ label: "School" });
  await ip.getByRole("button", { name: "Save changes" }).click();
  await expect(page.getByRole("row", { name: /198\.51\.100\.20/ })).toContainText("NAT 10.10.20.5/24");
  const nat = (await (await request.get(`${NETBOX}/api/ipam/ip-addresses/?address=198.51.100.20`, { headers })).json()).results[0];
  expect([nat.nat_inside.address, nat.tenant.name]).toEqual(["10.10.20.5/24", "School"]);
});

test("adds a device", async ({ page, request }) => {
  const headers = { Authorization: "Token e2e" };
  await signIn(page);
  await page.goto("/devices");
  await page.getByRole("button", { name: "Add device" }).click();
  const add = page.getByRole("dialog", { name: "Add device" });
  await add.getByLabel("Name", { exact: true }).fill("kob-srv-02");
  await add.getByLabel("Role", { exact: true }).selectOption({ label: "Server" });
  await add.getByLabel("Device type", { exact: true }).selectOption({ label: "Server (Cisco)" });
  await add.getByLabel("Site", { exact: true }).selectOption({ label: "Koblenz HQ" });
  await add.getByLabel("Location", { exact: true }).selectOption({ label: "Building A" });
  await add.getByRole("button", { name: "Add device" }).click();
  await expect(page.getByRole("heading", { name: "kob-srv-02" })).toBeVisible();
  const found = await (await request.get(`${NETBOX}/api/dcim/devices/?name=kob-srv-02`, { headers })).json();
  expect([found.count, found.results[0].location.name, found.results[0].role.name]).toEqual([1, "Building A", "Server"]);

  // The same name at the same site is refused before anything is written.
  await page.goto("/devices");
  await page.getByRole("button", { name: "Add device" }).click();
  const again = page.getByRole("dialog", { name: "Add device" });
  await again.getByLabel("Name", { exact: true }).fill("kob-srv-02");
  await again.getByLabel("Role", { exact: true }).selectOption({ label: "Server" });
  await again.getByLabel("Device type", { exact: true }).selectOption({ label: "Server (Cisco)" });
  await again.getByLabel("Site", { exact: true }).selectOption({ label: "Koblenz HQ" });
  await again.getByRole("button", { name: "Add device" }).click();
  await expect(again.getByText("This site already has a device named kob-srv-02.")).toBeVisible();
});
