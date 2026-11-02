using System;
using System.IO;
using System.Linq;

// The shop catalog that Launcher shows: built-in copy, cache in state\, the checks applied to anything that comes from the network, the bot link.
internal static class ShopCatalogRegression
{
    static int checks;
    static void Assert(bool value, string message) { if (!value) throw new Exception(message); checks++; }

    static int Main(string[] args)
    {
        var builtIn = Shop.BuiltIn();
        Assert(builtIn != null && builtIn.Count == 5, "the built-in copy has the five offers of the shop");
        Assert(builtIn[0].Id == "chatgpt-plus" && builtIn[0].Price == 2000 && builtIn[0].PriceText == "2\u00a0000\u00a0₽", "ChatGPT Plus 2 000 with non-breaking spaces");
        Assert(builtIn[1].Id == "chatgpt-go" && builtIn[1].Price == 550 && builtIn[1].PriceText == "550\u00a0₽", "ChatGPT Go 550");
        Assert(builtIn[2].Id == "claude-pro" && builtIn[2].Price == 2000 && builtIn[2].Icon == "claude", "Claude Pro 2 000 with its own mark");
        Assert(builtIn[3].Id == "proxy" && builtIn[3].Price == 900 && builtIn[3].PriceText == "900\u00a0₽" && builtIn[3].Description == "Личный, настроен, с поддержкой", "Proxy 900");
        Assert(builtIn[4].Id == "windows-11-pro" && builtIn[4].Price == 150 && builtIn[4].PriceText == "150 ₽", "Windows 11 Pro key 150");

        // One bad entry is skipped, the rest stays; nothing usable means no catalog at all.
        string mixed = "{\"products\":[{\"id\":\"ok\",\"title\":\"Товар\",\"price_rub\":500,\"delivery\":\"1 месяц\",\"color\":\"#112233\",\"description\":\"Описание\"},"
            + "{\"id\":\"Bad_Id\",\"title\":\"x\",\"price_rub\":1},{\"id\":\"zero\",\"title\":\"x\",\"price_rub\":0},{\"id\":\"text\",\"title\":\"x\",\"price_rub\":\"abc\"},"
            + "{\"id\":\"ok\",\"title\":\"duplicate\",\"price_rub\":5},{\"id\":\"notitle\",\"title\":\"\",\"price_rub\":5},{\"id\":\"a\",\"title\":\"Цвет\",\"price_rub\":7,\"color\":\"red\"}, 5]}";
        var parsed = Shop.Parse(mixed);
        Assert(parsed != null && parsed.Count == 2 && parsed[0].Id == "ok" && parsed[1].Id == "a", "invalid entries are skipped");
        Assert(parsed[0].Line == "Описание, 1 месяц" && parsed[0].Color == "#112233", "the term follows the description");
        Assert(parsed[1].Color == "#3390EC", "a colour that is not #RRGGBB falls back to the accent");
        var kopecks = Shop.Parse("{\"products\":[{\"id\":\"k\",\"title\":\"K\",\"price_rub\":99.5,\"icon\":\"claude\"},{\"id\":\"s\",\"title\":\"S\",\"price_rub\":\"500\"},{\"id\":\"big\",\"title\":\"B\",\"price_rub\":1000000}]}");
        Assert(kopecks != null && kopecks.Count == 1 && kopecks[0].PriceText == "99,50 ₽", "price_rub with kopecks; a string or a huge price is skipped");
        Assert(kopecks[0].Color == "#D97757", "the Claude icon gets its colour when the catalog gives none");
        Assert(Shop.Money(12345.5m) == "12 345,50 ₽", "thousands and kopecks");
        Assert(Shop.Parse("{\"products\":[]}") == null && Shop.Parse("[]") == null && Shop.Parse("not json") == null && Shop.Parse(null) == null, "no entries or not a catalog: rejected");
        Assert(Shop.Parse(new string(' ', 70000)) == null, "an oversized document is rejected");
        var controls = Shop.Parse("{\"products\":[{\"id\":\"c\",\"title\":\"A\\u0007B\\u202EC\",\"price_rub\":9}]}");
        Assert(controls != null && controls[0].Title == "ABC", "control and bidi characters are removed from text");

        // The bot link carries only the validated id and a fixed source.
        Assert(Shop.BotUrl("proxy", Shop.FromHome) == "https://t.me/FactChainStore_bot?start=buy_proxy__home", "the shop bot is built in");
        Assert(Shop.SupportUrl() == "https://t.me/FactChainStore_bot?start=support" && Shop.SupportUrl("pocket_bot") == "https://t.me/pocket_bot?start=support", "support link opens a ticket in the bot");
        Assert(Shop.BotUrl("proxy", Shop.FromHome, "") == null, "an empty bot name gives no link");
        Assert(Shop.BotUrl("claude-pro", Shop.FromNoConnection, "pocket_bot") == "https://t.me/pocket_bot?start=buy_claude-pro__noconn", "start payload buy_<id>__<source>");
        Assert(Shop.BotUrl("a b", Shop.FromCheck, "pocket_bot") == null && Shop.BotUrl("x&y=1", Shop.FromCheck, "pocket_bot") == null, "an id outside [a-z0-9-] gives no link");
        Assert(Shop.FromHome == "home" && Shop.FromCheck == "check" && Shop.FromNoConnection == "noconn", "sources");

        // Cache: absent or broken falls back to the built-in copy; a good one wins.
        string root = args[0];
        Assert(Shop.Load(root).Count == 5, "no cache: built-in");
        Directory.CreateDirectory(Path.Combine(root, "state"));
        File.WriteAllText(Shop.CachePath(root), "{broken");
        Assert(Shop.Load(root).Count == 5 && Shop.Load(root)[0].Id == "chatgpt-plus", "broken cache: built-in");
        File.WriteAllText(Shop.CachePath(root), mixed);
        Assert(Shop.Load(root).Count == 2 && Shop.Load(root)[0].Id == "ok", "good cache is used");
        File.WriteAllBytes(Shop.CachePath(root), new byte[70000]);
        Assert(Shop.Load(root)[0].Id == "chatgpt-plus", "oversized cache: built-in");

        Console.WriteLine("ShopCatalogRegression ok: " + checks + " checks");
        return 0;
    }
}
