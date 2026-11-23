"""Exercise the owner navigation against an in-memory API and a local production build."""
import asyncio
import base64
import json
import tempfile
from pathlib import Path

from aiohttp import web
from playwright.async_api import async_playwright, expect

DIST = Path(__file__).resolve().parents[1] / "dist"


def graph(channel):
    return {
        "nodes": [
            {"id": channel + "-entry", "type": "entry", "data": {"title": "Вход"}, "position": {"x": 0, "y": 0}},
            {"id": channel + "-home", "type": "screen", "data": {
                "title": "Главная", "native": "home", "managed": True, "text": "Привет!",
                "buttons": [{"id": "catalog", "label": "Каталог", "icon": "🛍", "row": 0}],
            }, "position": {"x": 0, "y": 0}},
            {"id": channel + "-catalog", "type": "screen", "data": {
                "title": "Каталог", "native": "catalog", "managed": True,
                "buttons": [{"id": "item", "label": "Почта", "icon": "📦", "row": 0}],
            }, "position": {"x": 0, "y": 0}},
            {"id": channel + "-product", "type": "screen", "data": {
                "title": "Почта", "native": "product", "sku": "mail", "buttons": [],
                "controls": [{"id": "buy", "label": "Купить за {price}", "icon": "📦"}],
            }, "position": {"x": 0, "y": 0}},
        ],
        "edges": [
            {"id": channel + "-a", "source": channel + "-entry", "target": channel + "-home"},
            {"id": channel + "-b", "source": channel + "-home", "sourceHandle": "catalog", "target": channel + "-catalog"},
            {"id": channel + "-c", "source": channel + "-catalog", "sourceHandle": "item", "target": channel + "-product"},
        ],
    }


async def main():
    data = {"revision": 0, "graph": {"telegram": graph("telegram"), "web": graph("web"), "templates": {}},
            "published": None, "versions": []}
    item = {"id": "mail", "sku": "mail", "title": "Почта", "price_kop": 9900, "emoji": "📦",
            "active": 1, "section": "mail", "mode": "tracked", "quantity": 3, "available": 2,
            "reserved": 1, "low_threshold": 1, "bulk_prices": "", "revision": "abc"}
    orders = [{"id": "1234", "sku": "mail", "title": "Почта", "qty": 1, "status": "paid",
               "buyer": {"id": 7, "label": "Покупатель"}, "work_bucket": "issue",
               "payment_state_label": "Оплачен", "delivery_state_label": "Ожидает выдачи",
               "refund_state_label": "Нет возврата"}]
    mutations = []
    data["graph"]["web"]["nodes"].append({"id": "web-telegram", "type": "action",
                                          "data": {"title": "Открыть Telegram", "action": "telegram"},
                                          "position": {"x": 0, "y": 0}})

    async def api(request):
        path = request.match_info["path"]
        if request.method != "GET":
            value = await request.json()
            mutations.append((path, value))
            if path == "flows":
                data.update(revision=data["revision"] + 1, graph=value["graph"])
                return web.json_response(data)
            if path == "flows/publish":
                data["published"] = 1
                data["versions"] = [{"id": 1}]
                return web.json_response(data)
            if path == "products/mail":
                item.update(value)
                return web.json_response({**item, "announcement": {"id": "news1", "text": "Товар", "recipients": 1}})
            return web.json_response({"ok": True})
        if path == "session":
            return web.json_response({"owner": 1, "csrf": "demo"})
        if path == "flows":
            return web.json_response(data)
        if path == "media":
            return web.json_response({"icons": [{"id": "1", "emoji": "📦", "label": "Коробка",
                                                "url": "/pocket-shop/v1/emoji/1.png"}], "uploads": [], "banners": []})
        if path == "products":
            return web.json_response([item])
        if path == "sections":
            return web.json_response([{"id": "mail", "key": "mail", "title": "Почта", "active": 1}])
        if path == "stock/mail":
            return web.json_response({"item": item, "movements": [{"id": 1, "delta": 3, "reason": "Пополнение", "ts": 1800000000}]})
        if path == "orders":
            return web.json_response(orders)
        if path == "orders/1234":
            return web.json_response({"order": orders[0], "buyer": {"id": 7, "label": "Покупатель"},
                                      "payments": [{"pid": "p1", "label": "Оплата", "status_label": "Успешно",
                                                    "paid_kop": 9900, "refundable_kop": 9900, "refunded_kop": 0}],
                                      "issuance": {"mode_label": "Ручная выдача"}, "refunds": [], "history": [], "costs": {}})
        if path == "news":
            return web.json_response([{"id": "isp1", "kind": "isp", "title": "Резидентские прокси стали доступнее",
                                       "status_label": "Отправлено"}])
        if path.startswith("metrics"):
            return web.json_response({"totals": {}, "steps": [], "products": [], "sources": [], "nodes": []})
        return web.json_response({"error": path}, status=404)

    async def index(_):
        return web.FileResponse(DIST / "index.html")

    async def icon(_):
        png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aBd8AAAAASUVORK5CYII="
        return web.Response(body=base64.b64decode(png), content_type="image/png")

    app = web.Application()
    app.router.add_route("*", "/pocket-shop/v1/admin/{path:.*}", api)
    app.router.add_get("/pocket-shop/v1/emoji/1.png", icon)
    app.router.add_get("/admin/", index)
    app.router.add_static("/admin/assets", DIST / "assets")
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    errors = []
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="msedge", headless=True)
            page = await browser.new_page(viewport={"width": 1440, "height": 900})
            page.set_default_timeout(6000)
            page.on("pageerror", lambda error: errors.append(str(error)))
            await page.goto("http://127.0.0.1:%d/admin/" % port)
            await expect(page.get_by_role("heading", name="Главная", exact=True)).to_be_visible()
            home = page.locator('.react-flow__node[data-id="telegram:telegram-home"]')
            catalog = page.locator('.react-flow__node[data-id="telegram:telegram-catalog"]')
            await expect(page.locator('.react-flow__node[data-id="web:web-home"]')).to_have_count(1)
            await expect(page.locator('.react-flow__edge[data-id="open-telegram:web-telegram"]')).to_have_count(1)
            await expect(catalog).to_have_count(1)
            title = await home.locator(".board-node-title").bounding_box()
            await page.mouse.move(title["x"] + 60, title["y"] + 24)
            await page.mouse.down()
            await page.mouse.move(title["x"] + 88, title["y"] + 69, steps=12)
            await page.mouse.up()
            async with page.expect_response(lambda response: response.url.endswith("/flows") and response.request.method == "PUT"):
                await page.get_by_role("button", name="Сохранить черновик").click()
            saved_home = data["graph"]["telegram"]["nodes"][1]
            assert saved_home["boardPosition"]["x"] > 365

            out = await home.locator('[data-handleid="+"]').bounding_box()
            pane = await page.locator(".store-map").bounding_box()
            await page.mouse.move(out["x"] + out["width"] / 2, out["y"] + out["height"] / 2)
            await page.mouse.down()
            await page.mouse.move(pane["x"] + pane["width"] - 220, pane["y"] + pane["height"] - 180, steps=18)
            await page.mouse.up()
            await expect(page.get_by_role("heading", name="Новая вкладка")).to_be_visible()
            await page.get_by_label("Название экрана").fill("Витрина недели")
            await page.get_by_label("Текст экрана").fill("Особый раздел")
            await page.get_by_role("button", name="Назад к экрану").click()
            card = page.locator(".store-button-card").last
            await card.get_by_label("Название кнопки").fill("Спецпредложения")
            await card.locator(".icon-picker summary").click()
            await card.get_by_role("button", name="Коробка").click()
            await expect(home.get_by_role("button", name="Спецпредложения")).to_be_visible()
            await expect(home.get_by_role("button", name="Спецпредложения").locator("img")).to_have_js_property("naturalWidth", 1)
            await page.get_by_role("button", name="На весь экран").click()
            await expect(page.locator(".editor-workbench.is-expanded")).to_be_visible()
            await page.keyboard.press("Escape")
            await expect(page.locator(".editor-workbench.is-expanded")).to_have_count(0)
            async with page.expect_response(lambda response: response.url.endswith("/flows/publish")):
                await page.get_by_role("button", name="Опубликовать", exact=True).click()
            assert any(path == "flows/publish" for path, _ in mutations)
            branch = data["graph"]["telegram"]
            parent = next(node for node in branch["nodes"] if node["id"] == "telegram-home")
            button = next(button for button in parent["data"]["buttons"] if button["label"] == "Спецпредложения")
            assert button["icon"] == "1"
            edge = next(edge for edge in branch["edges"] if edge.get("sourceHandle") == button["id"])
            assert next(node for node in branch["nodes"] if node["id"] == edge["target"])["data"]["title"] == "Витрина недели"
            await page.reload()
            await expect(home.get_by_role("button", name="Спецпредложения")).to_be_visible()
            await page.screenshot(path=str(Path(tempfile.gettempdir()) / "factchain-board-desktop.png"))
            wire = page.locator('.react-flow__edge[data-id="telegram:%s"]' % edge["id"])
            point = await wire.locator(".react-flow__edge-path").evaluate("""path => {
                const p = path.getPointAtLength(path.getTotalLength() / 2);
                const position = p.matrixTransform(path.getScreenCTM());
                return { x: position.x, y: position.y };
            }""")
            await page.mouse.click(point["x"], point["y"])
            await page.get_by_role("button", name="Удалить связь", exact=True).click()
            await expect(wire).to_have_count(0)
            await expect(home.get_by_text("Без связи", exact=True)).to_be_visible()
            await expect(page.get_by_role("button", name="Опубликовать", exact=True)).to_be_disabled()
            await page.keyboard.press("Control+z")
            await expect(wire).to_have_count(1)
            await expect(page.get_by_role("button", name="Опубликовать", exact=True)).to_be_enabled()

            await page.get_by_role("button", name="Показать всё").click()
            child = page.locator('.react-flow__node[data-id="telegram:%s"]' % edge["target"])
            await child.locator(".board-node-title").click()
            await page.keyboard.press("Delete")
            await expect(child).to_have_count(0)
            await expect(wire).to_have_count(0)
            await page.get_by_role("button", name="Отменить", exact=True).click()
            await expect(child).to_have_count(1)
            await expect(wire).to_have_count(1)
            await page.get_by_role("button", name="К началу Telegram").click()
            await page.wait_for_timeout(280)
            port = await home.locator('.react-flow__handle[data-handleid="%s"]' % button["id"]).bounding_box()
            inlet = await catalog.locator(".react-flow__handle-left").bounding_box()
            await page.mouse.move(port["x"] + port["width"] / 2, port["y"] + port["height"] / 2)
            await page.mouse.down()
            await page.mouse.move(inlet["x"] + inlet["width"] / 2, inlet["y"] + inlet["height"] / 2, steps=14)
            await page.mouse.up()
            await expect(card.get_by_label("Открывает")).to_have_value("telegram-catalog")
            async with page.expect_response(lambda response: response.url.endswith("/flows") and response.request.method == "PUT"):
                await page.get_by_role("button", name="Сохранить черновик").click()
            assert next(link for link in data["graph"]["telegram"]["edges"] if link["id"] == edge["id"])["target"] == "telegram-catalog"
            await page.locator(".store-screen .preview-button").filter(has_text="Каталог").click()
            await page.locator(".store-screen .preview-button").filter(has_text="Почта").click()
            await page.get_by_label("Название кнопки").fill("Оплатить {price}")
            await page.get_by_role("button", name="Сохранить черновик").click()
            assert data["graph"]["telegram"]["nodes"][3]["data"]["controls"][0]["label"] == "Оплатить {price}"
            await page.get_by_role("button", name="Изменить товар и остаток").click()
            dialog = page.get_by_role("dialog", name="Почта")
            await expect(dialog.get_by_text("Доступно 2 шт.", exact=False)).to_be_visible()
            await dialog.get_by_text("История остатков").click()
            await expect(dialog.get_by_text("Пополнение", exact=False)).to_be_visible()
            await dialog.get_by_label("Количество на складе").fill("5")
            await dialog.get_by_role("button", name="Сохранить", exact=True).click()
            await expect(page.get_by_role("dialog", name="Объявление")).to_be_visible()
            await page.get_by_role("button", name="Оставить черновик").click()
            await page.get_by_role("button", name="Что происходит", exact=True).click()
            await page.get_by_role("button", name="Открыть", exact=True).click()
            await expect(page.get_by_text("Покупатель", exact=True).last).to_be_visible()
            await page.get_by_role("button", name="Записать возврат").click()
            assert await page.get_by_label("Сумма возврата, ₽").get_attribute("max") == "99"
            await page.get_by_label("Сумма возврата, ₽").fill("30")
            await page.get_by_label("Номер операции").fill("return1")
            await page.get_by_label("Причина").fill("Частичный возврат")
            await page.get_by_role("button", name="Сохранить", exact=True).click()
            assert any(path == "orders/1234" and value.get("payment_id") == "p1"
                       and value.get("amount_kop") == 3000 and isinstance(value.get("occurred_at"), int)
                       for path, value in mutations)
            await page.get_by_role("button", name="Закрыть", exact=True).click()
            await page.get_by_role("button", name="Товары", exact=True).click()
            await page.set_viewport_size({"width": 390, "height": 844})
            assert await page.evaluate("document.documentElement.scrollWidth") == 390
            await expect(page.locator(".store-map")).to_be_visible()
            await page.screenshot(path=str(Path(tempfile.gettempdir()) / "factchain-board-mobile.png"))
            assert not errors, errors
            await browser.close()
            print("Вход, ноды, товар, остаток, объявление и возврат по платежу проверены в браузере.")
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
