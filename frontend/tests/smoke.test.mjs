import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { mkdir, mkdtemp, rm } from "node:fs/promises";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { chromium } from "playwright-core";
import { preview } from "vite";

const sessionCookieName = "barberopt_session";
const sessionCookiePath = "/api/v1";

const titles = {
  owner: "кабинет владельца",
  admin: "кабинет администратора",
  master: "кабинет мастера",
};

function accountsForSmoke() {
  const organizationId = randomUUID();
  return Object.keys(titles).map((role) => ({
    id: randomUUID(),
    email: `${role}@barberopt.test`,
    role,
    employee_id: role === "master" ? randomUUID() : null,
    organization_id: organizationId,
  }));
}

function reply(response, status, json) {
  response.writeHead(status, {
    "Content-Type": "application/json",
    "Cache-Control": "no-store",
  });
  response.end(json === undefined ? undefined : JSON.stringify(json));
}

function syntheticBackend(accounts, password) {
  const sessions = new Map();

  return createServer(async (request, response) => {
    try {
      const sessionEntry = request.headers.cookie
        ?.split(/;\s*/)
        .find((cookie) => cookie.startsWith(`${sessionCookieName}=`));
      const sessionId = sessionEntry?.slice(sessionCookieName.length + 1);
      if (request.method === "GET" && request.url === "/api/v1/auth/me") {
        const account = sessions.get(sessionId);
        return account ? reply(response, 200, account) : reply(response, 401);
      }

      if (request.method === "POST" && request.headers["x-barberopt-request"] !== "1") {
        return reply(response, 403);
      }

      if (request.method === "POST" && request.url === "/api/v1/auth/login") {
        const chunks = [];
        for await (const chunk of request) chunks.push(chunk);
        const credentials = JSON.parse(Buffer.concat(chunks).toString("utf8"));
        const account = accounts.find(({ email }) => email === credentials.email);
        if (!account || password !== credentials.password) return reply(response, 401);

        const newSession = randomUUID();
        sessions.set(newSession, account);
        response.setHeader("Set-Cookie", `${sessionCookieName}=${newSession}; Path=${sessionCookiePath}; HttpOnly; SameSite=Strict`);
        return reply(response, 200, account);
      }

      if (request.method === "POST" && request.url === "/api/v1/auth/logout") {
        sessions.delete(sessionId);
        response.setHeader("Set-Cookie", `${sessionCookieName}=; Path=${sessionCookiePath}; Max-Age=0; HttpOnly; SameSite=Strict`);
        return reply(response, 204);
      }

      reply(response, 404);
    } catch {
      reply(response, 500);
    }
  });
}

function start(server) {
  return new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => {
      server.removeListener("error", reject);
      resolve(`http://127.0.0.1:${server.address().port}`);
    });
  });
}

async function expectHeading(page, name) {
  await page.getByRole("heading", { name, exact: true }).waitFor();
}

async function screenshot(page, directory, name) {
  if (!directory) return;
  await mkdir(directory, { recursive: true });
  await page.screenshot({ path: join(directory, name + ".png"), fullPage: true });
}

test("технический frontend и PWA в Chrome", { timeout: 90_000 }, async (t) => {
  const liveUrl = process.env.BARBEROPT_SMOKE_URL;
  const accounts = accountsForSmoke();
  const evidence = process.env.BARBEROPT_SMOKE_ARTIFACTS;
  const password = liveUrl ? process.env.BARBEROPT_SMOKE_PASSWORD : randomUUID();
  assert.ok(password, "для smoke с backend задайте пароль синтетических аккаунтов");

  let origin;
  if (liveUrl) {
    const url = new URL(liveUrl);
    assert.ok(
      ["http:", "https:"].includes(url.protocol) &&
      ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname) &&
      url.pathname === "/" && !url.search && !url.hash && !url.username && !url.password,
      "BARBEROPT_SMOKE_URL должен указывать на локальный Vite preview",
    );
    origin = url.origin;
  } else {
    const backend = syntheticBackend(accounts, password);
    process.env.BARBEROPT_BACKEND_URL = await start(backend);
    t.after(() => {
      backend.closeAllConnections();
      return new Promise((resolve) => backend.close(resolve));
    });
    const web = await preview({ preview: { host: "127.0.0.1", port: 0 } });
    t.after(() => web.close());
    origin = `http://127.0.0.1:${web.httpServer.address().port}`;
  }

  const browserOptions = {
    channel: process.env.BARBEROPT_CHROME_PATH ? undefined : "chrome",
    executablePath: process.env.BARBEROPT_CHROME_PATH,
  };
  const browser = await chromium.launch(browserOptions);
  t.after(() => browser.close());
  t.diagnostic(`Chrome ${browser.version()}, ${liveUrl ? "рабочий локальный backend" : "синтетический HTTP backend"}`);

  for (const { role, email } of accounts) {
    await t.test(`вход, права маршрута, обновление и выход (${role})`, async (roleTest) => {
      const mobile = role === "master";
      const viewport = mobile ? { width: 390, height: 844 } : { width: 1440, height: 900 };
      const context = await browser.newContext({ viewport, isMobile: mobile, hasTouch: mobile });
      roleTest.after(() => context.close());
      const page = await context.newPage();

      await page.goto(`${origin}/${role}`);
      await expectHeading(page, "вход");
      assert.equal(new URL(page.url()).pathname, "/login");
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));

      if (role === "owner") await screenshot(page, evidence, "login-desktop");
      if (mobile) await screenshot(page, evidence, "login-mobile");
      await page.getByLabel("электронная почта").fill(email);
      const passwordInput = page.getByLabel("пароль", { exact: true });
      const loginButton = page.getByRole("button", { name: "войти", exact: true });

      if (!liveUrl && role === "owner") {
        await passwordInput.fill(randomUUID());
        await loginButton.click();
        await page.getByRole("alert").getByText("проверьте электронную почту и пароль").waitFor();
      }

      await passwordInput.fill(password);
      const loggedIn = page.waitForResponse((response) =>
        response.url() === `${origin}/api/v1/auth/login` && response.request().method() === "POST");
      await loginButton.click();
      assert.equal((await loggedIn).status(), 200);
      await expectHeading(page, titles[role]);
      assert.equal(new URL(page.url()).pathname, `/${role}`);
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
      const cookies = await context.cookies(`${origin}/api/v1/auth/me`);
      const session = cookies.find(({ name }) => name === sessionCookieName);
      assert.ok(session, "ожидается сессионная cookie на пути API");
      assert.equal(session.path, sessionCookiePath);
      assert.equal(session.httpOnly, true);
      assert.ok(!(await context.cookies(origin)).some(({ name }) => name === sessionCookieName));
      assert.equal(await page.evaluate(() => document.cookie), "");

      await page.reload();
      await expectHeading(page, titles[role]);
      const otherRole = Object.keys(titles).find((candidate) => candidate !== role);
      await page.goto(`${origin}/${otherRole}`);
      await expectHeading(page, "нет доступа");
      await page.getByRole("link", { name: "открыть свой кабинет" }).click();
      await expectHeading(page, titles[role]);
      if (mobile) {
        await screenshot(page, evidence, "master-mobile");
        assert.equal(await page.getByRole("link", { name: "интеграция DIKIDI" }).count(), 0);
        await page.goto(`${origin}/master/dikidi`);
        await expectHeading(page, "нет доступа");
        await page.getByRole("link", { name: "открыть свой кабинет" }).click();
        await expectHeading(page, titles.master);
      }

      await page.getByRole("button", { name: "выйти", exact: true }).click();
      await expectHeading(page, "вход");
      await page.goto(`${origin}/${role}`);
      await expectHeading(page, "вход");
    });
  }

  if (!liveUrl) {
    await t.test("ошибка проверки сессии и повтор", async (retryTest) => {
      const context = await browser.newContext();
      retryTest.after(() => context.close());
      const page = await context.newPage();
      await page.route("**/api/v1/auth/me", (route) => route.fulfill({ status: 503 }), { times: 1 });
      await page.goto(origin);
      await expectHeading(page, "не удалось проверить сессию");
      await page.getByRole("button", { name: "повторить" }).click();
      await expectHeading(page, "вход");
    });
  }

  if (!liveUrl) {
    await t.test("контроль DIKIDI по дате, запрос задачи и проверка выгрузки", async (controlTest) => {
      const context = await browser.newContext({
        viewport: { width: 390, height: 844 },
        isMobile: true,
        hasTouch: true,
      });
      controlTest.after(() => context.close());
      const page = await context.newPage();
      const id = randomUUID();
      const day = "2030-01-15";
      const pilotDay = "2030-01-14";
      const otherDay = "2030-01-13";
      const at = "2030-01-15T12:15:00Z";
      const sampleFile = Buffer.from("synthetic smoke input");
      const complete = {
        state: "complete", observed_at: at, last_complete_at: at,
        requested_days: 1, covered_days: 1, fresh: true, availability: "fresh",
      };
      const unavailable = {
        ...complete, state: "absent", observed_at: null, last_complete_at: null,
        covered_days: 0, fresh: false, availability: "unavailable",
      };
      const partial = { ...unavailable, state: "partial", observed_at: at, availability: "partial" };
      const schedule = { ...complete, fields: {} };
      const sample = {
        period: { start_date: day, end_date: day },
        connections: [{
          id, branch_id: randomUUID(), branch_name: "учебный филиал", enabled: true,
          authorization_required: true, authorization_issue: "auth_required",
          morning_time: "08:00", evening_time: "21:30",
          last_attempted_at: at, last_completed_at: at, last_authorized_at: null, last_success_at: null,
          employees: { ...complete, fresh: false, availability: "stale", fields: {} },
          schedule, services: { ...partial, fields: {} },
          visits: { ...partial, fields: { statuses: partial } },
          review_count: 2, excel_recommended: true, jobs: [{
            id: randomUUID(), mode: "evening", status: "auth_required",
            attempts: 1, error_code: "auth_required", created_at: at, finished_at: at,
            start_date: day, end_date: day,
            events: [{ at, attempt: 1, status: "auth_required", error_code: "auth_required" }],
          }],
        }],
      };
      const statusQueries = [];
      let requests = 0;
      let previews = 0;
      let applied = 0;
      await page.route("**/api/v1/integrations/dikidi/connections**", async (route) => {
        const request = route.request();
        const url = new URL(request.url());
        if (request.method() === "GET") {
          statusQueries.push(Object.fromEntries(url.searchParams));
          const requestedDay = url.searchParams.get("start_date");
          if (!requestedDay) return route.fulfill({ json: sample });
          const connection = sample.connections[0];
          const visits = requestedDay === pilotDay
            ? { ...schedule, state: "empty" }
            : { ...unavailable, fields: {} };
          return route.fulfill({
            json: {
              period: { start_date: requestedDay, end_date: requestedDay },
              connections: [{ ...connection, visits }],
            },
          });
        }
        assert.equal(request.headers()["x-barberopt-request"], "1");
        requests += 1;
        if (url.pathname.endsWith(`/${id}/sync`)) {
          assert.deepEqual(request.postDataJSON(), { mode: "evening" });
          return route.fulfill({ json: { state: "queued", job: null } });
        }
        assert.deepEqual(Object.fromEntries(url.searchParams), {
          format: "xlsx", start_date: day, end_date: day,
        });
        assert.deepEqual(request.postDataBuffer(), sampleFile);
        if (url.pathname.endsWith(`/${id}/excel/preview`)) {
          previews += 1;
          return route.fulfill({
            json: { candidates: 2, matched: 0, held: 2, conflicts: 1, would_create: 0,
              would_update: 0, reasons: { employee_mapping_required: 1, visit_channel_conflict: 1 }, covered_days: 1, missing_days: 0,
              items: [{ row: "1:r2-c2", decision: "held", reason: "employee_mapping_required" }],
            },
          });
        }
        assert.ok(url.pathname.endsWith(`/${id}/excel`));
        applied += 1;
        return route.fulfill({
          json: { status: "partial", error_code: null, counts: { held: 2 },
            section_quality: { visits: "partial" } },
        });
      });

      await page.goto(`${origin}/owner/dikidi`);
      await expectHeading(page, "вход");
      await page.getByLabel("электронная почта").fill("owner@barberopt.test");
      await page.getByLabel("пароль", { exact: true }).fill(password);
      await page.getByRole("button", { name: "войти", exact: true }).click();
      await page.getByRole("link", { name: "интеграция DIKIDI" }).click();
      await expectHeading(page, "интеграция DIKIDI");
      await expectHeading(page, "учебный филиал");
      await page.getByText("полный снимок, актуален", { exact: false }).waitFor();
      await page.getByText("полный снимок, устарел", { exact: false }).waitFor();
      await page.getByText("статусы визитов · неполные данные", { exact: false }).waitFor();
      await page.getByText("каталог услуг", { exact: true }).waitFor();
      await page.getByText("расхождения на сверку за выбранную дату", { exact: true }).waitFor();
      await page.getByText("нужен повторный вход в DIKIDI. войдите", { exact: false }).waitFor();
      await page.getByText("история синхронизаций").click();
      await page.getByText(/ошибка|нужен повторный вход в DIKIDI/).last().waitFor();
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));

      const statusDay = page.getByLabel("дата состояния");
      const showStatus = page.getByRole("button", { name: "показать", exact: true });
      await page.getByText("состояние на 15.01.2030, МСК", { exact: true }).waitFor();
      assert.equal(await statusDay.inputValue(), day);

      await statusDay.fill(pilotDay);
      await showStatus.click();
      await page.getByText("состояние на 14.01.2030, МСК", { exact: true }).waitFor();
      await page.getByText("пустой снимок, актуален", { exact: false }).waitFor();

      await statusDay.fill(otherDay);
      await showStatus.click();
      await page.getByText("состояние на 13.01.2030, МСК", { exact: true }).waitFor();
      await page.getByText("пока нет данных", { exact: true }).waitFor();

      assert.deepEqual(statusQueries, [
        {},
        { start_date: pilotDay, end_date: pilotDay },
        { start_date: otherDay, end_date: otherDay },
      ]);
      assert.equal(await page.getByLabel("начало периода").inputValue(), day);
      assert.equal(await page.getByLabel("конец периода").inputValue(), day);

      await page.getByLabel("режим обновления").selectOption("evening");
      await page.getByRole("button", { name: "запросить обновление" }).click();
      await page.getByText("задача поставлена в очередь", { exact: true }).waitFor();

      await page.getByLabel("выгрузка XLS или XLSX").setInputFiles({
        name: "synthetic.xlsx",
        mimeType: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        buffer: sampleFile,
      });
      const previewFile = page.getByRole("button", { name: "проверить файл" });
      const confirmFile = page.getByRole("button", { name: "подтвердить импорт" });
      await previewFile.click();
      await page.getByText("проверка файла завершена. строк проверено: 2").waitFor();
      assert.equal(previews, 1);
      assert.equal(applied, 0);
      await page.getByText("дней в файле 1, пропущено в выбранном периоде 0").waitFor();
      await page.getByText("строки проверки", { exact: true }).click();
      await page.getByText("нужно сопоставить заголовок с мастером", { exact: true }).waitFor();
      await screenshot(page, evidence, "dikidi-excel-preview-mobile");
      await page.getByLabel("конец периода").fill(pilotDay);
      assert.equal(await confirmFile.count(), 0);
      await page.getByLabel("конец периода").fill(day);
      await previewFile.click();
      await confirmFile.click();
      await page.getByText("файл обработан частично. строк на сверку: 2").waitFor();
      assert.equal(previews, 2);
      assert.equal(applied, 1);
      assert.equal(requests, 4);
      await screenshot(page, evidence, "dikidi-control-mobile");
    });
  }

  await t.test("установка, manifest и безопасная offline-страница", async (pwaTest) => {
    const profile = await mkdtemp(join(tmpdir(), "barberopt-pwa-"));
    let context;
    pwaTest.after(async () => {
      await context?.close();
      await rm(profile, { recursive: true, force: true });
    });
    context = await chromium.launchPersistentContext(profile, browserOptions);
    const page = context.pages()[0] ?? await context.newPage();

    await page.goto(origin);
    await expectHeading(page, "вход");
    await page.waitForFunction(() => window.isSecureContext && Boolean(navigator.serviceWorker.controller));

    const client = await context.newCDPSession(page);
    const { installabilityErrors } = await client.send("Page.getInstallabilityErrors");
    assert.deepEqual(installabilityErrors, []);
    const manifest = await (await page.request.get(`${origin}/manifest.webmanifest`)).json();
    assert.equal(manifest.display, "standalone");
    assert.equal(manifest.start_url, "/");
    assert.deepEqual(manifest.icons.map(({ sizes }) => sizes), ["192x192", "512x512"]);

    const master = accounts.find(({ role }) => role === "master");
    await page.getByLabel("электронная почта").fill(master.email);
    await page.getByLabel("пароль", { exact: true }).fill(password);
    await page.getByRole("button", { name: "войти", exact: true }).click();
    await expectHeading(page, titles.master);

    const cachedPaths = await page.evaluate(async () => {
      const keys = await caches.keys();
      const names = keys.filter((name) => name.startsWith("barberopt-offline-"));
      const entries = await Promise.all(names.map(async (name) => (await caches.open(name)).keys()));
      return entries.flat().map((entry) => new URL(entry.url).pathname);
    });
    assert.deepEqual(cachedPaths, ["/offline.html"]);

    await context.setOffline(true);
    await page.goto(`${origin}/master`);
    await expectHeading(page, "нет подключения");
    assert.equal(await page.getByText(master.email, { exact: true }).count(), 0);

    await context.setOffline(false);
    await page.reload();
    await expectHeading(page, titles.master);
    await page.getByRole("button", { name: "выйти", exact: true }).click();
    await expectHeading(page, "вход");
  });
});
