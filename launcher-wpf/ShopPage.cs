// Shop page and the shop card on the home page. The catalog and the bot link are in Shop.cs.
using System;
using System.Collections.Generic;
using System.Linq;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using Wpf.Ui.Controls;
using Button = System.Windows.Controls.Button;
using TextBlock = System.Windows.Controls.TextBlock;

namespace WindowsClaude.Launcher
{
    public partial class MainWindow
    {
        List<ShopItem> shopItems;
        string shopSource = Shop.FromHome;
        DateTime shopFetched = DateTime.MinValue;
        bool shopFetching;

        static string Signature(List<ShopItem> items)
        {
            return items == null ? "" : String.Join("|", items.Select(item => String.Join(":", item.Id, item.Title, item.Price, item.Description, item.Term, item.Icon, item.Color)));
        }

        // One catalog feeds the home card, the Proxy row on the connections page and the shop page itself.
        void ApplyCatalog()
        {
            if (shopItems == null || shopItems.Count == 0) return;
            decimal cheapest =shopItems.Min(item => item.Price);
            ShopFrom.Text = (shopItems.Count > 1 ? "от " : "") + Shop.Money(cheapest);
            var proxy = FindOffer("proxy");
            if (proxy != null) BuyPriceText.Text = proxy.PriceText;
            RenderShop();
        }

        ShopItem FindOffer(string id) { return shopItems == null ? null : shopItems.FirstOrDefault(item => item.Id == id); }

        // The bot is not live yet and the catalog address may answer nothing: whatever is shown stays, and a failed try repeats in 5 minutes.
        async Task RefreshShopAsync()
        {
            if (shopFetching || closing || DateTime.UtcNow - shopFetched < TimeSpan.FromMinutes(10)) return;
            shopFetching = true;
            try
            {
                var items = await Shop.FetchAsync(Bridge.Root);
                shopFetched = DateTime.UtcNow;
                if (!closing && Signature(items) != Signature(shopItems)) { shopItems = items; ApplyCatalog(); }
            }
            catch (Exception) { shopFetched = DateTime.UtcNow - TimeSpan.FromMinutes(5); }
            finally { shopFetching = false; }
        }

        void OpenShop(string source)
        {
            shopSource = source;
            RenderShop();  // fresh rows fade in one after another each time the page opens
            Navigate(AppPage.Shop);
            var refresh = RefreshShopAsync();
        }

        void OnShopCard(object sender, RoutedEventArgs e) { OpenShop(Shop.FromHome); }
        void OnChecksShop(object sender, RoutedEventArgs e) { OpenShop(Shop.FromCheck); }

        // "Тех. поддержка": the shop bot opens a ticket at once and the user only writes what happened.
        void OnSupportRow(object sender, RoutedEventArgs e)
        {
            Bridge.Event("support_open", Shop.FromHome);
            string url = Shop.SupportUrl();
            try { System.Diagnostics.Process.Start(new System.Diagnostics.ProcessStartInfo(url) { UseShellExecute = true }); }
            catch (Exception) { System.Windows.MessageBox.Show("Не удалось открыть Telegram. Ссылка на поддержку: " + url, "Pocket Windows"); }
        }

        // "Купить Proxy" on the connections page: straight to the Proxy offer, or to the shop when the catalog has no such entry.
        void OnBuyProxy(object sender, RoutedEventArgs e)
        {
            var proxy = FindOffer("proxy");
            if (proxy != null) OpenOffer(proxy, Shop.FromNoConnection); else OpenShop(Shop.FromNoConnection);
        }

        void OpenOffer(ShopItem item, string source)
        {
            Bridge.Event("shop_open", item.Id + " " + source);
            string url = Shop.BotUrl(item.Id, source);
            if (url == null) { OpenContact("Хочу купить " + item.Title + " за " + item.PriceText.Replace(' ', ' ')); return; }
            try { System.Diagnostics.Process.Start(new System.Diagnostics.ProcessStartInfo(url) { UseShellExecute = true }); }
            catch (Exception) { System.Windows.MessageBox.Show("Не удалось открыть Telegram. Ссылка на бота: " + url, "Pocket Windows"); }
        }

        void RenderShop()
        {
            ShopList.Children.Clear();
            for (int index = 0; index < shopItems.Count; index++)
            {
                if (index > 0) ShopList.Children.Add(new Border { Style = (Style)FindResource("Separator") });
                var row = ShopRow(shopItems[index]);
                ShopList.Children.Add(row);
                Rise(row, 40 * index);
            }
        }

        UIElement ShopRow(ShopItem item)
        {
            var price = new Border { CornerRadius = new CornerRadius(12), Padding = new Thickness(11, 4, 11, 4), Background = BlueSoft, VerticalAlignment = VerticalAlignment.Center,
                Child = new TextBlock { Text = item.PriceText, FontSize = 12.5, FontWeight = FontWeights.SemiBold, Foreground = BlueInk } };
            DockPanel.SetDock(price, Dock.Right);
            var icon = new Border { Width = 30, Height = 30, CornerRadius = new CornerRadius(9), Background = Hex(item.Color), Margin = new Thickness(0, 0, 14, 0), Child = ShopGlyph(item) };
            var text = new StackPanel { VerticalAlignment = VerticalAlignment.Center, Children = {
                new TextBlock { Text = item.Title, Style = (Style)FindResource("RowText") },
                new TextBlock { Text = item.Line, Style = (Style)FindResource("Caption"), TextTrimming = TextTrimming.CharacterEllipsis, TextWrapping = TextWrapping.NoWrap, ToolTip = item.Line } } };
            var row = new Button { Style = (Style)FindResource("Row"), Padding = new Thickness(16, 8, 16, 8), Content = new DockPanel { Children = { price, icon, text } } };
            System.Windows.Automation.AutomationProperties.SetName(row, item.Title + ", " + item.PriceText);
            row.Click += delegate { OpenOffer(item, shopSource); };
            return row;
        }

        UIElement ShopGlyph(ShopItem item)
        {
            if (item.Icon == "claude") return new ContentControl { Template = (ControlTemplate)FindResource("ClaudeMark"), Width = 27, Height = 27 };
            SymbolRegular symbol;
            if (!Enum.TryParse(item.Icon, out symbol) || !Enum.IsDefined(typeof(SymbolRegular), symbol)) symbol = SymbolRegular.ShoppingBag24;
            return new SymbolIcon { Symbol = symbol, FontSize = 17, Foreground = Brushes.White };
        }
    }
}
