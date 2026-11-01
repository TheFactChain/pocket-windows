// Shop catalog: the copy built into Launcher.exe, the cache in state\, the catalog served by the shop bot, and the bot link.
// Every step has a fallback: fetch fails -> cache -> built-in copy; the bot link needs the bot name, without it the seller's chat is used.
using System;
using System.Collections;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Net;
using System.Reflection;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading.Tasks;
using System.Web.Script.Serialization;

internal sealed class ShopItem
{
    internal string Id, Title, Description, Term, Icon, Color;
    internal decimal Price;
    internal string PriceText { get { return Shop.Money(Price); } }
    // Description line of a row: the delivery time ("delivery" in the catalog, Term here) goes after the text when there is one.
    internal string Line { get { return Term.Length > 0 ? Description + ", " + Term : Description; } }
}

internal static class Shop
{
    // Telegram username of the shop bot without "@"; if it were empty, purchase links would go through the seller's chat.
    internal const string BotName = "FactChainStore_bot";
    internal const string CatalogUrl = "https://shop.polove.ru/pocket-shop/v1/catalog.json";
    // Where the purchase starts from; the bot counts them.
    internal const string FromHome = "home", FromCheck = "check", FromNoConnection = "noconn";
    const int MaxBytes = 65536, MaxItems = 12;
    static readonly Regex IdPattern = new Regex("^[a-z0-9-]{1,32}$", RegexOptions.Compiled), ColorPattern = new Regex("^#[0-9A-Fa-f]{6}$", RegexOptions.Compiled);

    internal static string CachePath(string root) { return Path.Combine(root, "state", "shop-catalog.json"); }

    // 2100 -> "2 100 ₽", 99.5 -> "99,50 ₽", with non-breaking spaces so a price never wraps.
    internal static string Money(decimal rubles)
    {
        string text = rubles.ToString(rubles == Math.Floor(rubles) ? "#,##0" : "#,##0.00", CultureInfo.InvariantCulture);
        return text.Replace(',', ' ').Replace('.', ',') + " ₽";
    }

    static string Clean(Dictionary<string, object> map, string key, int limit)
    {
        string value = map.ContainsKey(key) && map[key] != null ? Convert.ToString(map[key], CultureInfo.InvariantCulture) : "";
        value = Regex.Replace(value, @"\p{C}", "").Trim();
        return value.Length > limit ? value.Substring(0, limit) : value;
    }

    // The catalog comes from the network, so every field is checked; an entry that fails is skipped, a document without entries is rejected.
    internal static List<ShopItem> Parse(string json)
    {
        try
        {
            if (json == null || json.Length > MaxBytes) return null;
            var root = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(json);
            var list = root != null && root.ContainsKey("products") ? root["products"] as IEnumerable : null;
            if (list == null) return null;
            var result = new List<ShopItem>();
            foreach (object entry in list.Cast<object>().Take(MaxItems))
            {
                var map = entry as Dictionary<string, object>;
                if (map == null) continue;
                string id = Clean(map, "id", 64), title = Clean(map, "title", 40), color = Clean(map, "color", 7), icon = Clean(map, "icon", 24);
                if (!IdPattern.IsMatch(id) || title.Length == 0 || result.Any(item => item.Id == id)) continue;
                // price_rub is a JSON number, whole or with kopecks; a string or a value outside 0..1 000 000 skips the entry.
                object raw = map.ContainsKey("price_rub") ? map["price_rub"] : null;
                if (!(raw is int || raw is long || raw is decimal || raw is double)) continue;
                decimal price = Math.Round(Convert.ToDecimal(raw, CultureInfo.InvariantCulture), 2);
                if (price <= 0 || price >= 1000000) continue;
                result.Add(new ShopItem { Id = id, Title = title, Price = price, Description = Clean(map, "description", 120), Term = Clean(map, "delivery", 40),
                    Icon = icon, Color = ColorPattern.IsMatch(color) ? color : icon == "claude" ? "#D97757" : "#3390EC" });
            }
            return result.Count > 0 ? result : null;
        }
        catch (Exception) { return null; }
    }

    internal static List<ShopItem> BuiltIn()
    {
        using (var stream = Assembly.GetExecutingAssembly().GetManifestResourceStream("shop-catalog.json"))
        using (var reader = new StreamReader(stream, Encoding.UTF8)) return Parse(reader.ReadToEnd());
    }

    // What to show right away: the last good catalog from the bot, otherwise the built-in copy.
    internal static List<ShopItem> Load(string root)
    {
        try
        {
            var file = new FileInfo(CachePath(root));
            if (file.Exists && file.Length <= MaxBytes) { var cached = Parse(File.ReadAllText(file.FullName, Encoding.UTF8)); if (cached != null) return cached; }
        }
        catch (Exception) { }  // an unreadable cache is the same as no cache
        return BuiltIn();
    }

    // Throws when the server is unreachable or answers with something that is not a catalog; the caller keeps what it shows.
    internal static async Task<List<ShopItem>> FetchAsync(string root)
    {
        ServicePointManager.SecurityProtocol |= (SecurityProtocolType)3072;
        var request = (HttpWebRequest)WebRequest.Create(CatalogUrl);
        request.Timeout = 8000; request.ReadWriteTimeout = 8000; request.UserAgent = "PocketWindows-Launcher"; request.AllowAutoRedirect = false;
        var download = Download(request);
        // Timeout covers only synchronous calls; a stalled server must not keep the request alive.
        if (await Task.WhenAny(download, Task.Delay(12000)).ConfigureAwait(false) != download) { request.Abort(); throw new WebException("Каталог не ответил вовремя.", WebExceptionStatus.Timeout); }
        string text = await download.ConfigureAwait(false);
        var items = Parse(text);
        if (items == null) throw new InvalidDataException("Каталог магазина не распознан.");
        try
        {
            string path = CachePath(root), temp = path + ".partial";
            Directory.CreateDirectory(Path.GetDirectoryName(path));
            File.WriteAllText(temp, text, new UTF8Encoding(false));
            if (File.Exists(path)) File.Delete(path);
            File.Move(temp, path);
        }
        catch (Exception) { }  // the cache is a convenience; the catalog itself is already in hand
        return items;
    }

    static async Task<string> Download(HttpWebRequest request)
    {
        using (var response = (HttpWebResponse)await request.GetResponseAsync().ConfigureAwait(false))
        using (var reader = new StreamReader(response.GetResponseStream(), Encoding.UTF8))
        {
            var buffer = new char[MaxBytes + 1];
            int count = await reader.ReadBlockAsync(buffer, 0, buffer.Length).ConfigureAwait(false);
            if (count > MaxBytes) throw new InvalidDataException("Слишком длинный каталог.");
            return new string(buffer, 0, count);
        }
    }

    // The bot opens a support ticket on this link and asks the user to describe the problem.
    internal static string SupportUrl(string bot = BotName)
    {
        return "https://t.me/" + bot + "?start=support";
    }

    // null while there is no bot; the item id was validated by Parse, so the link holds only [a-z0-9-] and a fixed source.
    internal static string BotUrl(string id, string source, string bot = BotName)
    {
        if (String.IsNullOrEmpty(bot) || !IdPattern.IsMatch(id ?? "")) return null;
        return "https://t.me/" + bot + "?start=buy_" + id + "__" + source;
    }
}
