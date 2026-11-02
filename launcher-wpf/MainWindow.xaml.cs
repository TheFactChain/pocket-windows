using System;
using System.Collections;
using System.Collections.Generic;
using System.ComponentModel;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Controls.Primitives;
using System.Windows.Input;
using System.Windows.Media;
using System.Windows.Media.Animation;
using System.Windows.Shapes;
using System.Windows.Threading;
using Wpf.Ui.Controls;
using TextBlock = System.Windows.Controls.TextBlock;
using MessageBoxButton = System.Windows.MessageBoxButton;
using MessageBoxResult = System.Windows.MessageBoxResult;
using Forms = System.Windows.Forms;

namespace WindowsClaude.Launcher
{
    public enum AppPage { Home, Connection, Settings, Diagnostics, Updates, Shop, Help }

    // An unconfirmed operation blocks everything except diagnostics, the panel hides to the tray
    // while Windows runs, status polls every 3 s.
    public partial class MainWindow : FluentWindow
    {
        static readonly Brush Green = Hex("#34C759"), GreenSoft = Hex("#E3F7E8"), GreenInk = Hex("#1E7A36"),
            Blue = Hex("#3390EC"), BlueSoft = Hex("#E9F2FD"), BlueInk = Hex("#1C5A9A"),
            Grey = Hex("#8A8A8E"), GreySoft = Hex("#EDEDF0"), Orange = Hex("#FF9500"), OrangeSoft = Hex("#FFF1DE"), OrangeInk = Hex("#B36200"), Teal = Hex("#30B0C7"), Red = Hex("#E53935"), Ink = Hex("#1C1C1E");
        static readonly int[,] Modes = { { 800, 600 }, { 1024, 768 }, { 1280, 720 }, { 1280, 800 }, { 1366, 768 }, { 1440, 900 },
            { 1600, 900 }, { 1680, 1050 }, { 1920, 1080 }, { 1920, 1200 }, { 2560, 1440 } };
        const int DefaultMode = 8;
        const string FileServerRestart = "Файловый сервер остановился. Проверь последние сохранённые файлы. Сохрани работу в Windows, выключи её в панели и запусти заново.";
        static readonly string[] Protocols = { "hysteria2", "socks5", "http", "https" };

        readonly DispatcherTimer lifecycleTimer = new DispatcherTimer { Interval = TimeSpan.FromSeconds(3) };
        readonly DispatcherTimer saveTimer = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(700) };
        readonly DispatcherTimer toastTimer = new DispatcherTimer { Interval = TimeSpan.FromSeconds(6) };
        Forms.NotifyIcon trayIcon;

        Dictionary<string, object> readinessReport, operationResult, settingsHost, originalSettings, originalWindows, originalViewer, originalFiles;
        Task<Dictionary<string, object>> pendingOutcome;
        Task<bool> settingsSave, stopTask;
        bool settingsDirty, closePending, closeRequested, startPending, startAttempted;
        int settingsRevision;
        string pendingStartReceipt, activeOperationAction, unknownOperationAction, unknownHostOperationId, workState = "unknown", gatewayState = "unknown", suggestedAction = "retry", reportText = "", displayedChecks;
        bool busy, ready, outcomeUnknown, stopAvailable, testAvailable, runtimeActive, runtimePolling, closing,
            panelHiddenForSession, panelDismissedByUser, settingsLoaded, profilesLoaded, applyingSettings, pulsing;
        readonly List<UIElement> checkActions = new List<UIElement>();
        List<Dictionary<string, object>> shownChecks = new List<Dictionary<string, object>>(); string shownMessage = ""; bool showPassed;
        // Problem report: one id per report until it is sent, so a retry never creates a second card.
        string reportId, reportZip, reportStatus = "", legacyReportSteps = ""; readonly List<string> reportImages = new List<string>(); bool loadingDraft, reportBusy, reportSendFailed;
        int operationRevision, attentionPolls; string shownStatus, lastAttention;
        bool trayNoticeShown, displayNoticeShown, attentionNoticeShown, trayPromotionStarted, runtimePollFailed;
        readonly List<string> folders = new List<string>();

        // Connection editor state
        string profileId, loadedProtocol, loadedObfs; bool authPresent;
        List<Dictionary<string, object>> profiles = new List<Dictionary<string, object>>();

        static Brush Hex(string value) { var brush = (Brush)new BrushConverter().ConvertFromString(value); brush.Freeze(); return brush; }
        static bool Flag(Dictionary<string, object> item, string key) { return item != null && item.ContainsKey(key) && item[key] is bool && (bool)item[key]; }
        static string Text(Dictionary<string, object> value, string key, string fallback) { return value != null && value.ContainsKey(key) && value[key] != null ? Convert.ToString(value[key], CultureInfo.InvariantCulture) : fallback; }
        static Dictionary<string, object> Child(Dictionary<string, object> value, string key) { return value != null && value.ContainsKey(key) ? value[key] as Dictionary<string, object> : null; }
        static Task<Dictionary<string, object>> Run(string action, object payload) { return App.UpdateProbePending ? Task.FromResult(Bridge.Failure("Проверяется обновление программы.")) : Bridge.RunAsync(Bridge.Root, action, payload); }
        static void Show(UIElement element, bool visible) { element.Visibility = visible ? Visibility.Visible : Visibility.Collapsed; }
        static readonly IEasingFunction EaseOut = new CubicEase { EasingMode = EasingMode.EaseOut };

        // Fade in while sliding up a little; used for the window parts, list rows and status changes.
        // Never replaces another transform: buttons keep the ScaleTransform their press animation targets.
        static void Rise(UIElement element, double delayMs)
        {
            var begin = TimeSpan.FromMilliseconds(delayMs);
            element.Opacity = 0;
            element.BeginAnimation(OpacityProperty, new DoubleAnimation(0, 1, TimeSpan.FromMilliseconds(320)) { BeginTime = begin, EasingFunction = EaseOut });
            var shift = element.RenderTransform as TranslateTransform;
            if (shift == null && element.RenderTransform != null && element.RenderTransform != Transform.Identity) return;
            if (shift == null || shift.IsFrozen) { shift = new TranslateTransform(); element.RenderTransform = shift; }
            shift.BeginAnimation(TranslateTransform.YProperty, new DoubleAnimation(12, 0, TimeSpan.FromMilliseconds(380)) { BeginTime = begin, EasingFunction = EaseOut });
        }

        public MainWindow()
        {
            InitializeComponent();
            BuildHelp();
            for (int index = 0; index < Modes.GetLength(0); index++) ResolutionBox.Items.Add(Modes[index, 0] + " × " + Modes[index, 1]);
            VersionText.Text = ReleaseInfo.Read(Bridge.Root).DisplayText;
            UpdateCaption.Text = VersionText.Text;
            shopItems = Shop.Load(Bridge.Root); ApplyCatalog();

            InputBindings.Add(new KeyBinding(new Command(() => Navigate(AppPage.Connection)), Key.D2, ModifierKeys.Control));
            InputBindings.Add(new KeyBinding(new Command(() => Navigate(AppPage.Help)), Key.F1, ModifierKeys.None));
            InputBindings.Add(new KeyBinding(new Command(OnEscape), Key.Escape, ModifierKeys.None));
            InputBindings.Add(new KeyBinding(new Command(() => { var task = RunAction("diagnose", true); }), Key.F5, ModifierKeys.None));
            InputBindings.Add(new KeyBinding(new Command(() => {
                if (OpenDesktopButton.IsVisible && OpenDesktopButton.IsEnabled) OnOpenDesktop(null, null);
                else if (StartButton.IsVisible && StartButton.IsEnabled) OnStart(null, null);
            }), Key.Enter, ModifierKeys.Control));

            saveTimer.Tick += async delegate { if (busy) return; saveTimer.Stop(); await SaveSettingsAsync(); };
            toastTimer.Tick += delegate { toastTimer.Stop(); if (!busy) HideToast(); };
            ProtocolBox.SelectedIndex = 0; NewProfile(); Show(FoldersRow, false);
            Busy(false);
            // Fixed window: WPF-UI's chrome still reports resize edges, so turn them into plain client area.
            Loaded += async delegate
            {
                var chrome = System.Windows.Shell.WindowChrome.GetWindowChrome(this);
                if (chrome != null) chrome.ResizeBorderThickness = new Thickness(0);
                RoundWindowCorners();
                Rise(LaunchCard, 0); Rise(HomePage, 90);
                if (App.UpdateProbePending)
                {
                    IsEnabled = false;
                    UpdateStatusTitle.Text = "Проверяем новую версию"; Navigate(AppPage.Updates);
                    try
                    {
                        await AppUpdate.ProbeHealthAsync(Bridge.Root, App.UpdateProbeNonce);
                        AppUpdate.AckProbe(Bridge.Root, App.UpdateProbeNonce);
                        using (var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(120)))
                            await AppUpdate.WaitForProbeCommitAsync(Bridge.Root, App.UpdateProbeNonce, deadline.Token);
                        if (closing) return;
                        App.UpdateProbePending = false; IsEnabled = true;
                    }
                    catch (Exception) { Application.Current.Shutdown(1); return; }
                }
                StartLifecycle(); StartShopNudge(); await RunAction("diagnose", false); StartUpdateCheck();
            };
            Closing += OnClosing;
        }

        sealed class Command : ICommand
        {
            readonly Action action; public Command(Action action) { this.action = action; }
            public event EventHandler CanExecuteChanged { add { } remove { } }
            public bool CanExecute(object parameter) { return true; }
            public void Execute(object parameter) { action(); }
        }

        static Border KeyCap(string text)
        {
            return new Border { Background = GreySoft, CornerRadius = new CornerRadius(7), Padding = new Thickness(8, 3, 8, 3), VerticalAlignment = VerticalAlignment.Center,
                Child = new TextBlock { Text = text, FontSize = 12.5, Foreground = Ink } };
        }

        void BuildHelp()
        {
            var keys = new[] { new[] { "Ctrl+Enter", "Запустить или открыть Windows" }, new[] { "Ctrl+Alt+F", "Полный экран и обратно" },
                new[] { "Ctrl+Alt+G", "Освободить мышь" }, new[] { "Ctrl+2", "Подключение" }, new[] { "F5", "Проверить снова" }, new[] { "Esc", "Закрыть лист" } };
            for (int index = 0; index < keys.Length; index++)
            {
                if (index > 0) HelpRows.Children.Add(new Border { Style = (Style)FindResource("Separator"), Margin = new Thickness(16, 0, 0, 0) });
                var row = new DockPanel { Margin = new Thickness(16, 9, 16, 9) };
                var cap = KeyCap(keys[index][0]); DockPanel.SetDock(cap, Dock.Right); row.Children.Add(cap);
                row.Children.Add(new TextBlock { Text = keys[index][1], Style = (Style)FindResource("RowText") });
                HelpRows.Children.Add(row);
            }
        }

        // ---------- Home list, pages over it, and the modal card ----------
        AppPage currentPage = AppPage.Home;

        void Navigate(AppPage page)
        {
            if (page == AppPage.Help) { OpenSheet("Клавиши", HelpSheet); return; }
            CloseSheet();
            ShowPage(page);
        }

        // Pages slide over the home list like iOS; "Назад" returns.
        void ShowPage(AppPage page)
        {
            if (page == AppPage.Connection && !profilesLoaded && !busy) { var task = LoadProfilesAsync(); }
            if (page == currentPage) return;
            bool forward = currentPage == AppPage.Home;
            currentPage = page;
            if (page != AppPage.Home)
            {
                PageTitle.Text = page == AppPage.Connection ? "Подключения" : page == AppPage.Settings ? "Настройки" : page == AppPage.Updates ? "Обновления" : page == AppPage.Shop ? "Магазин" : "Проверка";
                Show(ConnectionsPane, page == AppPage.Connection); Show(SettingsPane, page == AppPage.Settings); Show(ChecksPanel, page == AppPage.Diagnostics);
                Show(UpdatesPane, page == AppPage.Updates); Show(ShopPane, page == AppPage.Shop);
                Show(RefreshButton, page == AppPage.Diagnostics);
            }
            if (page != AppPage.Home && !forward) return; // page to page: content already swapped
            // iOS push: the outgoing layer drifts a little and fades, the incoming one slides in from its side.
            bool toPage = page != AppPage.Home;
            UIElement incoming = toPage ? (UIElement)PageHost : HomePage, outgoing = toPage ? (UIElement)HomePage : PageHost;
            Slide(outgoing, 0, toPage ? -40 : 90, 1, 0, 200, () => { if ((currentPage != AppPage.Home) == toPage) Show(outgoing, false); });
            Show(incoming, true); incoming.IsHitTestVisible = true; outgoing.IsHitTestVisible = false;
            Slide(incoming, toPage ? 90 : -40, 0, 0, 1, 340, null);
        }

        static void Slide(UIElement element, double fromX, double toX, double fromOpacity, double toOpacity, int ms, Action done)
        {
            var shift = element.RenderTransform as TranslateTransform;
            if (shift == null || shift.IsFrozen) { shift = new TranslateTransform(); element.RenderTransform = shift; }
            var ease = new QuinticEase { EasingMode = EasingMode.EaseOut };
            var move = new DoubleAnimation(fromX, toX, TimeSpan.FromMilliseconds(ms)) { EasingFunction = ease };
            var fade = new DoubleAnimation(fromOpacity, toOpacity, TimeSpan.FromMilliseconds(ms)) { EasingFunction = ease };
            if (done != null) fade.Completed += delegate { done(); };
            shift.BeginAnimation(TranslateTransform.XProperty, move);
            element.BeginAnimation(OpacityProperty, fade);
        }

        void OpenSheet(string title, UIElement content)
        {
            foreach (var part in new UIElement[] { AddSheet, EditorSheet, ExportSheet, FilesSheet, HelpSheet, ReportSheet, NotesSheet }) Show(part, part == content);
            SheetTitle.Text = title;
            if (SheetHost.Visibility == Visibility.Visible) { content.BeginAnimation(OpacityProperty, new DoubleAnimation(0, 1, TimeSpan.FromMilliseconds(200))); return; }
            Show(SheetHost, true);
            SheetDim.BeginAnimation(OpacityProperty, new DoubleAnimation(0, 1, TimeSpan.FromMilliseconds(180)));
            Sheet.BeginAnimation(OpacityProperty, new DoubleAnimation(0, 1, TimeSpan.FromMilliseconds(180)));
            ((TranslateTransform)Sheet.RenderTransform).BeginAnimation(TranslateTransform.YProperty, new DoubleAnimation(24, 0, TimeSpan.FromMilliseconds(240)) { EasingFunction = EaseOut });
        }

        void ShowEditor(string title) { Show(EditorExtras, true); Show(ExportButton, profileId != null); Show(DeleteProfileButton, profileId != null); OpenSheet(title, EditorSheet); }

        void CloseSheet()
        {
            if (SheetHost.Visibility != Visibility.Visible) return;
            var fade = new DoubleAnimation(1, 0, TimeSpan.FromMilliseconds(160));
            fade.Completed += delegate { Show(SheetHost, false); };
            SheetDim.BeginAnimation(OpacityProperty, new DoubleAnimation(1, 0, TimeSpan.FromMilliseconds(160)));
            Sheet.BeginAnimation(OpacityProperty, fade);
        }

        void OnEscape() { if (SheetHost.Visibility == Visibility.Visible) CloseSheet(); else ShowPage(AppPage.Home); }
        void OnCloseSheet(object sender, RoutedEventArgs e) { CloseSheet(); }
        void OnDimClick(object sender, MouseButtonEventArgs e) { CloseSheet(); }
        void OnBack(object sender, RoutedEventArgs e) { ShowPage(AppPage.Home); }
        void OnConnectionRow(object sender, RoutedEventArgs e) { Navigate(AppPage.Connection); }
        void OnSettingsRow(object sender, RoutedEventArgs e) { Navigate(AppPage.Settings); }
        void OnChecksRow(object sender, RoutedEventArgs e) { Navigate(AppPage.Diagnostics); if (readinessReport == null && !busy) { var task = RunAction("diagnose", false); } }
        void OnHelp(object sender, RoutedEventArgs e) { Navigate(AppPage.Help); }
        // The link is pasted once, so it lives in the card, not on the page.
        void OnAddRow(object sender, RoutedEventArgs e) { ProfileErrorText(""); OpenSheet("Новое подключение", AddSheet); LinkInput.Focus(); }

        void UpdateAddRows() { Show(AddSeparator, profiles.Count > 0); }

        void UpdateWindowsSummary()
        {
            WindowsSummary.Text = MemoryInput.Text + " ГБ памяти, " + CpuInput.Text + " ЦП, экран " + (ResolutionBox.SelectedItem ?? "") + (FilesSwitch.IsChecked == true ? ", файлы ПК" : "");
        }
        // ---------- Toast ----------
        void SetOperation(string text)
        {
            OperationText.Text = text ?? "";
            if (String.IsNullOrEmpty(text)) { HideToast(); return; }
            Show(ToastClose, !busy);
            if (OperationBar.Visibility != Visibility.Visible || OperationBar.Opacity < 1)
            {
                Show(OperationBar, true);
                OperationBar.BeginAnimation(OpacityProperty, new DoubleAnimation(0, 1, TimeSpan.FromMilliseconds(180)));
                ((TranslateTransform)OperationBar.RenderTransform).BeginAnimation(TranslateTransform.YProperty, new DoubleAnimation(24, 0, TimeSpan.FromMilliseconds(240)) { EasingFunction = EaseOut });
            }
            toastTimer.Stop(); if (!busy) toastTimer.Start();
        }
        void HideToast()
        {
            if (OperationBar.Visibility != Visibility.Visible) return;
            var fade = new DoubleAnimation(0, TimeSpan.FromMilliseconds(180)); fade.Completed += delegate { if (OperationText.Text.Length == 0 || !busy) Show(OperationBar, false); };
            OperationBar.BeginAnimation(OpacityProperty, fade);
        }
        void OnDismissToast(object sender, RoutedEventArgs e) { toastTimer.Stop(); HideToast(); }

        // ---------- Operations ----------
        bool BeginOperation(string action)
        {
            if (closing || busy || updating) return false;
            if (outcomeUnknown && action != "diagnose" && action != "recover-session" && action != "force-stop")
            {
                SetOperation("Предыдущая операция ещё не подтверждена. Сначала нажми «Проверить снова».");
                return false;
            }
            activeOperationAction = action; operationRevision++;
            if (action == "start") startAttempted = true;
            Busy(true);
            switch (action)
            {
                case "start": SetOperation("Запускаем шлюз и Windows…"); break;
                case "stop": SetOperation("Выключаем Windows и шлюз… Дождись штатного выключения."); break;
                case "force-stop": SetOperation("Принудительно выключаем Windows… Несохранённые данные могут быть потеряны."); break;
                case "repair-gateway": SetOperation("Восстанавливаем шлюз из комплекта…"); break;
                case "recover-session": SetOperation("Восстанавливаем прерванный сеанс… Диск Windows и подключения сохраняются."); break;
                case "prepare-host": SetOperation("Готовим этот ПК… Подтверди запрос UAC."); break;
                case "verify-host": SetOperation("Проверяем аппаратное ускорение QEMU… Windows не запускается."); break;
                case "prepare-components": SetOperation("Восстанавливаем Python и QEMU…"); break;
                case "save-settings": SetOperation("Сохраняем…"); break;
                case "list-profiles": case "get-profile-view": SetOperation("Загружаем подключения…"); break;
                case "save-profile": case "import-profile": SetOperation("Сохраняем подключение…"); break;
                case "select-profile": SetOperation("Выбираем подключение…"); break;
                case "delete-profile": SetOperation("Удаляем подключение…"); break;
                case "test-profile": SetOperation("Проверяем подключение… Это займёт до пары минут."); break;
                case "export-profile": SetOperation("Экспортируем подключение…"); break;
                default: SetOperation("Проверяем готовность…"); break;
            }
            return true;
        }

        void Busy(bool value)
        {
            busy = value; Show(BusyRing, value); BusyRing.IsIndeterminate = value; // a hidden indeterminate ring keeps animating
            Show(ToastClose, !value);
            if (!value && OperationText.Text.Length > 0) { toastTimer.Stop(); toastTimer.Start(); }
            foreach (UIElement button in new UIElement[] { RefreshButton, NextActionButton, AddLinkButton, SaveProfileButton, DeleteProfileButton, ProfileList }.Concat(checkActions))
                button.IsEnabled = !value;
            TestProfileButton.IsEnabled = !value && testAvailable;
            ExportButton.IsEnabled = !value && profiles.Count > 0;
            SettingsBody.IsEnabled = settingsLoaded && !value && !runtimeActive && !outcomeUnknown && !updating;
            ConnectionsPane.IsEnabled = !updating; EditorSheet.IsEnabled = !updating; AddSheet.IsEnabled = !updating;
            UpdateLaunchButtons(); UpdateTray(); UpdatePulse(); ShowUpdateOffer();
        }

        void UpdateLaunchButtons()
        {
            StartButton.IsEnabled = !busy && ready && !outcomeUnknown && !runtimeActive;
            Show(StartButton, !runtimeActive && !outcomeUnknown && workState != "running");
            Show(OpenDesktopButton, workState == "running");
            OpenDesktopButton.IsEnabled = !busy && !outcomeUnknown && workState == "running";
            Show(StatusGlyph, StartButton.Visibility != Visibility.Visible && OpenDesktopButton.Visibility != Visibility.Visible);
            Show(StopButton, stopAvailable && !Flag(Child(readinessReport, "capabilities"), "recover_session"));
            StopButton.IsEnabled = !busy && !outcomeUnknown && stopAvailable;
            Show(ForceStopButton, Flag(Child(readinessReport, "capabilities"), "force_stop") && Child(readinessReport, "force_stop") != null);
            ForceStopButton.IsEnabled = !busy && pendingOutcome == null;
        }

        void UpdatePulse()
        {
            bool active = (busy && (activeOperationAction == "start" || activeOperationAction == "stop")) || workState == "starting" || workState == "stopping" || workState == "restarting";
            if (active == pulsing) return;
            pulsing = active;
            var scale = (ScaleTransform)Pulse.RenderTransform;
            if (!active) { Pulse.BeginAnimation(OpacityProperty, null); scale.BeginAnimation(ScaleTransform.ScaleXProperty, null); scale.BeginAnimation(ScaleTransform.ScaleYProperty, null); Pulse.Opacity = 0; return; }
            // The ring fades in from nothing and back to nothing, so the loop restart never shows as a pop.
            var period = TimeSpan.FromSeconds(2.2);
            var grow = new DoubleAnimation(0.8, 1.2, period) { RepeatBehavior = RepeatBehavior.Forever, EasingFunction = new SineEase { EasingMode = EasingMode.EaseOut } };
            scale.BeginAnimation(ScaleTransform.ScaleXProperty, grow); scale.BeginAnimation(ScaleTransform.ScaleYProperty, grow);
            var glow = new DoubleAnimationUsingKeyFrames { Duration = period, RepeatBehavior = RepeatBehavior.Forever };
            glow.KeyFrames.Add(new EasingDoubleKeyFrame(0, KeyTime.FromPercent(0)));
            glow.KeyFrames.Add(new EasingDoubleKeyFrame(0.3, KeyTime.FromPercent(0.3), new SineEase { EasingMode = EasingMode.EaseInOut }));
            glow.KeyFrames.Add(new EasingDoubleKeyFrame(0, KeyTime.FromPercent(1), new SineEase { EasingMode = EasingMode.EaseInOut }));
            Pulse.BeginAnimation(OpacityProperty, glow);
        }

        void TrackUnknownOutcome(Dictionary<string, object> result)
        {
            if (activeOperationAction == "diagnose" || activeOperationAction == "get-settings" || activeOperationAction == "list-profiles" || activeOperationAction == "get-profile-view") return;
            if (!outcomeUnknown) { unknownOperationAction = activeOperationAction; unknownHostOperationId = Text(result, "operation_id", ""); }
            outcomeUnknown = true;
            if (pendingOutcome == null) pendingOutcome = Bridge.PendingOperation(result);
            if (activeOperationAction == "start" && result.ContainsKey("receipt")) pendingStartReceipt = Text(result, "receipt", "");
        }

        void ResolveHostPreparation(Dictionary<string, object> report)
        {
            if (!outcomeUnknown || unknownOperationAction != "prepare-host" || pendingOutcome != null) return;
            var preparation = Child(report, "host_preparation");
            string code = Text(preparation, "code", ""), id = Text(preparation, "operation_id", "");
            if (code == "outcome_unknown")
            {
                if (String.IsNullOrEmpty(unknownHostOperationId) && id.Length == 32 && id.All(Uri.IsHexDigit)) unknownHostOperationId = id;
                return;
            }
            if (!new[] { "ready", "restart_required", "uac_cancelled", "unsupported_host", "unsafe_path", "dism_failed", "feature_unavailable",
                "error", "feature_query_failed", "feature_missing", "source_missing", "download_failed", "access_denied", "hypervisor_disabled",
                "virtualization_unavailable", "hypervisor_unavailable", "servicing_busy", "feature_pending", "engine_probe_failed", "engine_probe_timeout", "engine_invalid" }.Contains(code)) return;
            if (!String.IsNullOrEmpty(unknownHostOperationId) && id != unknownHostOperationId
                && !(id.Length == 0 && (code == "ready" || code == "engine_probe_failed"))) return;
            outcomeUnknown = false; unknownOperationAction = null; unknownHostOperationId = null;
        }

        async Task<bool> RunAction(string action, bool selectDiagnostics, object payload = null)
        {
            if (!BeginOperation(action)) return false;
            if (selectDiagnostics) Navigate(AppPage.Diagnostics);
            Dictionary<string, object> completed = null;
            try
            {
                completed = await Run(action, payload);
                if (closing) return false;
                ResolveHostPreparation(completed);
                if (action != "diagnose") operationResult = completed;
                if ((action == "recover-session" || action == "force-stop") && Bridge.Ok(completed) && (pendingOutcome == null || pendingOutcome.IsCompleted)) { outcomeUnknown = false; pendingOutcome = null; pendingStartReceipt = null; }
                Display(completed);
                SetOperation(action == "diagnose" && completed.ContainsKey("checks") ? "" : Friendly(completed));
                if (action == "prepare-components" || action == "prepare-host" || action == "verify-host" || action == "repair-gateway" || action == "recover-session" || action == "force-stop" || action == "stop" || action == "start")
                    await RefreshAfterAsync(completed);
                if (action == "prepare-host" && Flag(completed, "restart_required")) SetOperation("Подготовка завершена. Перезагрузи ПК самостоятельно, затем нажми «Проверить снова».");
                else if (action == "diagnose") CheckedAtText.Text = completed.ContainsKey("checks") || completed.ContainsKey("blockers") ? "Проверено в " + DateTime.Now.ToString("HH:mm") : "Проверка не обновилась. Повтори.";
            }
            catch (Exception error)
            {
                FailedAction(action, completed);
                var failure = operationResult;
                failure["detail"] = error.ToString();
                completed = failure;
                try { if (action != "diagnose") await RefreshAfterAsync(failure); } catch (Exception) { }
                reportText = error.ToString() + Environment.NewLine + Environment.NewLine + reportText;
            }
            finally
            {
                if (!closing)
                {
                    Busy(false);
                    if (action == "start" && Bridge.Ok(completed) && ready && workState == "running" && !outcomeUnknown) HidePanelForSession("Windows started");
                    else if (panelHiddenForSession && (workState == "stopped" || workState == "failed" || outcomeUnknown || (action == "start" && !Bridge.Ok(completed)))) ShowPanelAutomatically("after " + action + ", work=" + workState);
                    UpdateTray();
                }
            }
            return Bridge.Ok(completed);
        }

        void FailedAction(string action, Dictionary<string, object> completed)
        {
            if (closing) return;
            if (completed != null && Bridge.Ok(completed)) Display(Bridge.Failure(Bridge.Message(completed) + " Не удалось обновить проверку. Проверь состояние повторно."));
            else if (action == "diagnose" || action == "get-settings") Display(Bridge.Failure("Не удалось выполнить проверку. Проверь доступ к папке и целостность компонентов."));
            else Display(Bridge.Unknown("Действие не подтверждено. Исход операции неизвестен. Нажми «Проверить снова».", "operation_failed"));
            SetOperation(Bridge.Message(operationResult));
            if (action == "diagnose") CheckedAtText.Text = "Проверка не обновилась. Повтори.";
        }

        async Task RefreshAfterAsync(Dictionary<string, object> completed)
        {
            if (closing) return;
            var check = await Run("diagnose", null);
            if (closing) return;
            ResolveHostPreparation(check);
            Display(check);
            if (!Bridge.Ok(completed))
            {
                operationResult = completed;
                if (!Flag(Child(readinessReport, "capabilities"), "recover_session"))
                {
                    StatusText.Text = "Действие не завершено";
                    string detail = Friendly(completed); // keep the specific cause (for example a rejected connection) from the action result
                    SetNextStep(detail, completed);
                    Show(NextActionButton, !stopAvailable);
                }
            }
            SetOperation(Friendly(completed));
            CheckedAtText.Text = "Проверено в " + DateTime.Now.ToString("HH:mm");
        }

        // Supervisor messages are written for logs; the full text stays in the copied report.
        static string Friendly(Dictionary<string, object> result)
        {
            string message = Bridge.Message(result);
            if (message == null) return "";
            // Start results end with the receipt path on a second line; only the first line is for people.
            int lineEnd = message.IndexOf('\n'); if (lineEnd >= 0) message = message.Substring(0, lineEnd).TrimEnd();
            string code = Text(result, "code", "");
            if (code == "runtime_error" || code == "supervisor_exited")
                message = "Запуск Windows не подтверждён. Открой «Проверка» и нажми «Сообщить о проблеме»: журналы приложатся сами.";
            return WithAdvice(message, result);
        }

        static string WithAdvice(string detail, Dictionary<string, object> result)
        {
            string advice = Text(result, "advice", "").Trim();
            return advice.Length == 0 || detail.Contains(advice) ? detail : (detail + " " + advice).Trim();
        }

        void SetNextStep(string detail, Dictionary<string, object> result = null)
        {
            string advice = Text(result, "advice", "").Trim();
            string step = advice.Length > 0 && advice.Length <= Bridge.AdviceMaxLength && advice.IndexOfAny(new[] { '\r', '\n' }) < 0 ? advice : (detail ?? "").Trim();
            NextStepText.Text = step.Length > 0 && step.Length <= Bridge.AdviceMaxLength && step.IndexOfAny(new[] { '\r', '\n' }) < 0
                ? step : "Подробности и следующие действия — в разделе «Проверка».";
        }

        async void OnStart(object sender, RoutedEventArgs e)
        {
            if (startPending) return;
            startPending = true;
            try { if (await CommitPendingSettingsAsync()) await RunAction("start", false); }
            finally { startPending = false; }
        }
        async void OnStop(object sender, RoutedEventArgs e) { await StopSessionAsync(false); }

        bool SessionStopped { get { return workState == "stopped" && gatewayState == "stopped" && !busy && !outcomeUnknown && pendingOutcome == null; } }
        async Task<bool> StopSessionAsync(bool exit)
        {
            if (stopTask == null || stopTask.IsCompleted) stopTask = StopSessionCoreAsync();
            bool stopped = await stopTask;
            if (exit && stopped && SessionStopped) Close();
            return stopped;
        }
        async Task<bool> StopSessionCoreAsync()
        {
            if (busy || pendingOutcome != null) return false;
            if (!SessionStopped)
            {
                bool recover = Flag(Child(readinessReport, "capabilities"), "recover_session");
                if (!recover && (!stopAvailable || outcomeUnknown)) return false;
                if (!await RunAction(recover ? "recover-session" : "stop", false)) return false;
            }
            return SessionStopped;
        }
        async void OnForceStop(object sender, RoutedEventArgs e)
        {
            if (busy || pendingOutcome != null || !Flag(Child(readinessReport, "capabilities"), "force_stop")) return;
            Bridge.Event("force_stop_offered", (string)null);
            if (System.Windows.MessageBox.Show(this,
                "Принудительное выключение может повредить данные Windows и потерять несохранённую работу. Продолжить?",
                "Принудительно выключить Windows", System.Windows.MessageBoxButton.YesNo, MessageBoxImage.Warning, System.Windows.MessageBoxResult.No) != System.Windows.MessageBoxResult.Yes)
            { Bridge.Event("force_stop_declined", (string)null); return; }
            Bridge.Event("force_stop_confirmed", (string)null);
            await ForceStopConfirmedAsync();
        }
        async Task ForceStopConfirmedAsync()
        {
            // Read the current capability and session after confirmation, never retain a token across an await.
            if (busy || pendingOutcome != null || !Flag(Child(readinessReport, "capabilities"), "force_stop")) return;
            var session = Child(readinessReport, "force_stop");
            if (session != null) await RunAction("force-stop", false, new Dictionary<string, object> { { "confirmed", true }, { "session", session } });
        }
        void OnOpenDesktop(object sender, RoutedEventArgs e) { var task = RunAction("show-desktop", false); }
        void OnRefresh(object sender, RoutedEventArgs e) { var task = RunAction("diagnose", true); }
        void OnDiagnosticAction(object sender, RoutedEventArgs e) { OnRefresh(sender, e); }
        void OnTogglePassed(object sender, RoutedEventArgs e) { showPassed = !showPassed; RenderChecks(shownChecks, shownMessage); Busy(busy); }
        void OnPrepare(object sender, RoutedEventArgs e)
        {
            if (App.UpdateProbePending || runtimeActive || busy || outcomeUnknown) return;
            try
            {
                var saved = AppUpdate.SavedOffer(Bridge.Root);
                if (saved != null) { updateOffer = saved; Navigate(AppPage.Updates); OnUpdate(sender, e); return; }
                var task = RunAction("prepare-components", false);
            }
            catch (Exception error) { SetOperation("Не удалось прочитать каталог восстановления: " + error.Message); }
        }
        void OnRepairGateway(object sender, RoutedEventArgs e) { var task = RunAction("repair-gateway", false); }
        void OnPrepareHost(object sender, RoutedEventArgs e) { var task = RunAction("prepare-host", false); }
        const string ReportNote = "Журналы очищаются от путей, имён и паролей. Снимки не очищаются: на них могут быть личные данные.";
        string shownThumbs = "";

        void OnReportProblem(object sender, RoutedEventArgs e)
        {
            var draft = BugReport.LoadDraft(Bridge.Root);
            loadingDraft = true;
            reportId = Text(draft, "report_id", reportId ?? BugReport.NewId());
            ReportWhat.Text = Text(draft, "what", ReportWhat.Text);
            legacyReportSteps = Text(draft, "steps", "");
            // The contact outlives the draft: it is the one thing nobody wants to type twice.
            string contact = Text(draft, "contact", "");
            ReportContact.Text = contact.Length > 0 ? contact : ReportContact.Text.Length > 0 ? ReportContact.Text : BugReport.LoadContact(Bridge.Root);
            reportImages.Clear();
            if (draft != null && draft.ContainsKey("images") && draft["images"] is IEnumerable)
                reportImages.AddRange(((IEnumerable)draft["images"]).Cast<object>().Select(Convert.ToString).Where(File.Exists).Take(3));
            loadingDraft = false;
            ShowReportState(null);
            OpenSheet("Сообщить о проблеме", ReportSheet);
            ReportWhat.Focus();
        }

        void ShowReportState(string status)
        {
            // Three snapshots is the limit: the add button goes away instead of standing there pale.
            Show(ReportImagesButton, reportImages.Count < 3);
            RenderReportThumbs();
            Show(ReportContactHint, ReportContact.Text.Length == 0);
            // The status takes the place of the note, so the card keeps its height and its buttons.
            reportStatus = status ?? "";
            ReportContents.Text = reportStatus.Length > 0 ? reportStatus : ReportNote;
            ReportContents.Foreground = reportStatus.Length > 0 ? Ink : Grey;
            Show(ReportSaveButton, reportSendFailed);
            ReportSaveButton.IsEnabled = ReportSendButton.IsEnabled = ReportImagesButton.IsEnabled = !reportBusy;
            // Fields stay locked while packing, so the package always matches what is on screen.
            ReportWhat.IsReadOnly = ReportContact.IsReadOnly = reportBusy;
        }

        void OnReportEdited(object sender, TextChangedEventArgs e)
        {
            if (loadingDraft) return;
            // A changed description needs a new package; after a send attempt also a new id, since the receiver keeps its first archive.
            if (reportId == null || reportSendFailed) { reportId = BugReport.NewId(); reportSendFailed = false; Show(ReportSaveButton, false); }
            reportZip = null;
            Show(ReportContactHint, ReportContact.Text.Length == 0);
            BugReport.SaveDraft(Bridge.Root, new Dictionary<string, object> { { "report_id", reportId }, { "what", ReportWhat.Text }, { "steps", legacyReportSteps },
                { "contact", ReportContact.Text }, { "images", reportImages.ToArray() } });
            BugReport.SaveContact(Bridge.Root, ReportContact.Text);
        }

        void OnReportImages(object sender, RoutedEventArgs e)
        {
            var dialog = new Microsoft.Win32.OpenFileDialog { Filter = "Снимки (PNG, JPEG)|*.png;*.jpg;*.jpeg", Multiselect = true, Title = "Снимки к отчёту, до трёх" };
            if (dialog.ShowDialog(this) == true) AddReportImages(dialog.FileNames);
        }

        void AddReportImages(IEnumerable<string> paths)
        {
            var fresh = paths.Where(path => !reportImages.Contains(path)).ToList();
            int room = 3 - reportImages.Count;
            reportImages.AddRange(fresh.Take(room));
            OnReportEdited(null, null);
            ShowReportState(fresh.Count > room ? "Взяты только три снимка." : null);
        }

        // Ctrl+V with a picture on the clipboard (Win+Shift+S, Print Screen) or copied PNG/JPEG files adds snapshots; text still pastes into the field.
        void OnReportKey(object sender, KeyEventArgs e)
        {
            if (e.Key != Key.V || (Keyboard.Modifiers & ModifierKeys.Control) == 0 || reportBusy) return;
            try
            {
                if (Clipboard.ContainsText() && Keyboard.FocusedElement is System.Windows.Controls.TextBox) return;
                if (Clipboard.ContainsImage())
                {
                    if (reportImages.Count >= 3) { ShowReportState("Снимков уже три: убери лишний."); e.Handled = true; return; }
                    var picture = Clipboard.GetImage();
                    if (picture == null) return;
                    AddReportImages(new[] { SaveShot(picture) }); e.Handled = true;
                }
                else if (Clipboard.ContainsFileDropList())
                {
                    var files = Clipboard.GetFileDropList().Cast<string>().Where(path => new[] { ".png", ".jpg", ".jpeg" }.Contains(System.IO.Path.GetExtension(path).ToLowerInvariant()) && File.Exists(path)).ToArray();
                    if (files.Length > 0) { AddReportImages(files); e.Handled = true; }
                }
            }
            catch (Exception) { }  // the clipboard is busy or holds something else: the key falls through to the field
        }

        // PNG keeps text sharp; a very large one is saved as JPEG so it stays under the 5 MB the package takes per snapshot.
        static string SaveShot(System.Windows.Media.Imaging.BitmapSource picture)
        {
            string folder = System.IO.Path.Combine(Bridge.Root, "logs", "reports", "shots"); Directory.CreateDirectory(folder);
            string stem = System.IO.Path.Combine(folder, DateTime.Now.ToString("yyyyMMdd-HHmmss-fff"));
            var frame = System.Windows.Media.Imaging.BitmapFrame.Create(picture);
            var png = new System.Windows.Media.Imaging.PngBitmapEncoder(); png.Frames.Add(frame);
            using (var memory = new MemoryStream())
            {
                png.Save(memory);
                if (memory.Length <= 5 * 1024 * 1024 - 65536) { File.WriteAllBytes(stem + ".png", memory.ToArray()); return stem + ".png"; }
            }
            var jpeg = new System.Windows.Media.Imaging.JpegBitmapEncoder { QualityLevel = 85 }; jpeg.Frames.Add(frame);
            using (var file = File.Create(stem + ".jpg")) jpeg.Save(file);
            return stem + ".jpg";
        }

        void RenderReportThumbs()
        {
            string key = String.Join("|", reportImages);
            if (key == shownThumbs) return;
            shownThumbs = key; ReportThumbs.Children.Clear();
            foreach (string path in reportImages.ToArray())
            {
                System.Windows.Media.Imaging.BitmapImage image;
                try
                {
                    image = new System.Windows.Media.Imaging.BitmapImage();
                    image.BeginInit(); image.CacheOption = System.Windows.Media.Imaging.BitmapCacheOption.OnLoad; image.DecodePixelHeight = 68; image.UriSource = new Uri(path); image.EndInit(); image.Freeze();
                }
                catch (Exception) { continue; }  // an unreadable file gets no thumbnail; the package notes it
                string own = path;
                var remove = new Border { HorizontalAlignment = HorizontalAlignment.Right, VerticalAlignment = VerticalAlignment.Top, Width = 16, Height = 16, CornerRadius = new CornerRadius(8), Margin = new Thickness(2),
                    Background = new SolidColorBrush(Color.FromArgb(0x99, 0, 0, 0)), Child = new SymbolIcon { Symbol = SymbolRegular.Dismiss12, FontSize = 10, Foreground = Brushes.White } };
                var thumb = new System.Windows.Controls.Button { Width = 44, Height = 34, Padding = new Thickness(0), BorderThickness = new Thickness(0), Background = Brushes.Transparent, Margin = new Thickness(0, 0, 6, 0), Cursor = Cursors.Hand,
                    ToolTip = "Убрать снимок", Content = new Border { CornerRadius = new CornerRadius(8), ClipToBounds = true, Background = GreySoft,
                        Child = new Grid { Children = { new System.Windows.Controls.Image { Source = image, Stretch = Stretch.UniformToFill }, remove } } } };
                System.Windows.Automation.AutomationProperties.SetName(thumb, "Убрать снимок " + System.IO.Path.GetFileName(path));
                thumb.Click += delegate { if (reportBusy) return; reportImages.Remove(own); OnReportEdited(null, null); ShowReportState(null); };
                ReportThumbs.Children.Add(thumb);
            }
        }

        // Collects with Python when it runs; otherwise a minimal package that says why the check is missing.
        async Task<string> BuildReportAsync()
        {
            if (reportZip != null && File.Exists(reportZip)) return reportZip;
            var payload = new Dictionary<string, object> { { "report_id", reportId }, { "what", ReportWhat.Text }, { "steps", legacyReportSteps },
                { "contact", ReportContact.Text }, { "images", reportImages.ToArray() } };
            var reply = await Run("collect-report", payload);
            var report = Child(reply, "report");
            if (Bridge.Ok(reply) && report != null) return reportZip = System.IO.Path.Combine(Bridge.Root, Text(report, "zip", "").Replace('/', '\\'));
            if (Bridge.KitProblem(Bridge.Root) == null) throw new InvalidOperationException(Bridge.Message(reply));
            // The controls are read here, on the UI thread; only the packing runs in the background.
            string id = reportId, what = ReportWhat.Text, steps = legacyReportSteps, contact = ReportContact.Text, reason = Bridge.Message(reply);
            return reportZip = await Task.Run(() => BugReport.MinimalZip(Bridge.Root, id, what, steps, contact, reason));
        }

        bool ReportFilled()
        {
            if (ReportWhat.Text.Trim().Length == 0) { ShowReportState("Опиши, что произошло."); ReportWhat.Focus(); return false; }
            if (ReportContact.Text.Trim().Length < 3) { ShowReportState("Оставь Telegram, чтобы мы могли ответить."); ReportContact.Focus(); return false; }
            return true;
        }

        // Fallback after a failed send: the same package, kept locally to retry or pass on.
        async void OnReportSave(object sender, RoutedEventArgs e)
        {
            if (!ReportFilled()) return;
            reportBusy = true; ShowReportState("Собираю журналы…");
            try
            {
                string zip = await BuildReportAsync();
                ShowReportState("Архив сохранён и выделен в Проводнике.");
                System.Diagnostics.Process.Start("explorer.exe", "/select,\"" + zip + "\"");
            }
            catch (Exception error) { ShowReportState("Не удалось собрать отчёт: " + error.Message); }
            finally { reportBusy = false; ShowReportState(reportStatus); }
        }

        async void OnReportSend(object sender, RoutedEventArgs e)
        {
            if (!ReportFilled()) return;
            reportBusy = true; ShowReportState("Собираю журналы и отправляю…");
            string zip = null;
            try
            {
                zip = await BuildReportAsync();
                if (BugReport.ReceiverUrl.Length == 0) throw new System.Net.WebException("Адрес поддержки не задан");
                var answer = await BugReport.SendAsync(reportId, zip);
                string number = Text(answer, "issue_number", "");
                Bridge.Event("report_sent", new Dictionary<string, object> { { "report_id", reportId }, { "issue_number", number } });
                BugReport.ClearDraft(Bridge.Root);
                ShowReportState("Отправлено, спасибо. Номер обращения: " + (number.Length > 0 ? number : reportId.Substring(0, 8)) + ".");
                reportId = null; reportZip = null; legacyReportSteps = ""; reportImages.Clear(); reportSendFailed = false;
                // The description goes, the contact stays for next time; pasted snapshots were part of the sent package.
                loadingDraft = true; ReportWhat.Text = ""; loadingDraft = false;
                BugReport.ClearShots(Bridge.Root);
            }
            catch (Exception error)
            {
                Bridge.Event("report_send_failed", new Dictionary<string, object> { { "report_id", reportId }, { "error", error.GetType().Name } });
                reportSendFailed = zip != null;
                ShowReportState(zip == null ? "Не удалось собрать отчёт: " + error.Message : "Не удалось отправить. Описание сохранено: нажми «Отправить» позже или сохрани архив.");
            }
            finally { reportBusy = false; ShowReportState(reportStatus); }
        }

        void OnNextAction(object sender, RoutedEventArgs e) { RunSuggested(suggestedAction, sender, e); }
        // One meaning per action code, for the home button and the buttons in the check rows alike.
        void RunSuggested(string action, object sender, RoutedEventArgs e)
        {
            if (busy) return;
            if (action == "settings") Navigate(AppPage.Settings);
            else if (action == "connection") Navigate(AppPage.Connection);
            else if (action == "repair_gateway") OnRepairGateway(sender, e);
            else if (action == "recover_session") { var task = StopSessionAsync(false); }
            else if (action == "windows_features") OnPrepareHost(sender, e);
            else if (action == "verify_host") { var task = RunAction("verify-host", false); }
            else if (action == "host_guidance")
            {
                try { System.Diagnostics.Process.Start(new System.Diagnostics.ProcessStartInfo("https://support.microsoft.com/en-us/windows/experience/enable-virtualization-on-windows") { UseShellExecute = true }); }
                catch (Exception) { SetOperation("Не удалось открыть инструкцию Microsoft. Открой support.microsoft.com и найди «Включение виртуализации в Windows»."); }
            }
            else if (action == "prepare") OnPrepare(sender, e);
            else if (action == "report") OnReportProblem(sender, e);
            else OnRefresh(sender, e);
        }
        void OnShortcut(object sender, RoutedEventArgs e)
        {
            try { SetOperation("Ярлык создан: " + PortableEntry.CreateShortcut(Bridge.Root, Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory))); }
            catch (Exception error) { SetOperation(error.Message); }
        }

        // ---------- Report display ----------
        static bool ActiveVmState(string state)
        {
            return state == "starting" || state == "restarting" || state == "running" || state == "reconnecting" || state == "stopping"
                || state == "shutdown-unconfirmed" || state == "connection-failed" || state == "control-unavailable-guest-running" || state == "failed";
        }

        static string VmState(string state, bool gateway = false)
        {
            switch (state)
            {
                case "stopped": return gateway ? "выключен" : "выключена";
                case "starting": return "запускается";
                case "restarting": return "перезагружается";
                case "running": return "работает";
                case "reconnecting": return "восстанавливает связь";
                case "connection-failed": return "ошибка подключения";
                case "control-unavailable-guest-running": return "работает без управления";
                case "shutdown-unconfirmed": return "выключение не подтверждено";
                case "failed": return "ошибка сеанса";
                case "stopping": return "выключается";
                default: return "состояние неизвестно";
            }
        }

        static string RuntimeHeading(string work, string gateway)
        {
            if (ActiveVmState(work)) return work == "failed" || work == "connection-failed" ? "Сеанс Windows требует проверки" : "Windows " + VmState(work);
            if (ActiveVmState(gateway)) return gateway == "connection-failed" ? "Ошибка подключения шлюза" : gateway == "failed" ? "Сеанс шлюза требует проверки" : "Шлюз " + VmState(gateway, true);
            return "Готово к запуску";
        }

        static string DisplayState(Dictionary<string, object> report) { return Text(Child(report, "windows_display"), "status", ""); }
        static List<string> UnavailableFolders(Dictionary<string, object> report)
        {
            var files = Child(report, "host_files");
            var items = files != null && files.ContainsKey("unavailable") ? files["unavailable"] as IEnumerable : null;
            return (items ?? new object[0]).Cast<object>().OfType<Dictionary<string, object>>()
                .Select(item => Text(item, "label", "Папка ПК") + ": " + (Text(item, "status", "") == "protected" ? "защищённая папка" : "папка недоступна")).ToList();
        }
        static string FileSharingState(Dictionary<string, object> report)
        {
            string state = Text(Child(report, "host_files"), "status", "");
            return state == "ready" && UnavailableFolders(report).Count > 0 ? "partial" : state;
        }

        static string ClipboardStatusDetail(Dictionary<string, object> report)
        {
            var clipboard = Child(report, "clipboard");
            string state = Text(clipboard, "status", "off"), code = Text(clipboard, "code", "");
            if (state == "off") return "Выключен";
            if (state == "waiting" || state == "connecting") return "Ожидается помощник Windows";
            if (state == "ready")
            {
                DateTimeOffset confirmed;
                return DateTimeOffset.TryParse(Text(clipboard, "last_transfer_utc", ""), out confirmed)
                    ? "Последняя передача подтверждена в " + confirmed.ToLocalTime().ToString("HH:mm:ss")
                    : "Связь есть. Передача ещё не подтверждена";
            }
            if (code.Contains("BUSY")) return "Буфер занят. Копирование повторится автоматически";
            if (code.Contains("RESTORING")) return "Восстанавливается предыдущая копия. Дождись завершения";
            if (code.Contains("TEXT_TOO_LARGE")) return "Текст слишком большой. Передай его файлом или скопируй частями";
            if (code.Contains("SOURCE") || code.Contains("FILES_FAILED") || code.Contains("TRANSFER_FAILED")) return "Файлы передать не удалось. Скопируй их ещё раз";
            if (code.Contains("CLEANUP")) return "Не удалось очистить временную копию. Проверь свободное место";
            if (code == "GUEST_STATUS_STALE") return "Помощник Windows давно не подтверждал состояние";
            return "Общий буфер не готов. Сохрани работу и перезапусти Windows из панели";
        }

        Dictionary<string, object> MergeRuntimeStatus(Dictionary<string, object> update)
        {
            if (Text(update, "report_kind", "") != "runtime_status") return update;
            bool hasFullCheck = readinessReport != null && Text(readinessReport, "report_kind", "preflight") == "preflight";
            var result = readinessReport == null ? new Dictionary<string, object>() : new Dictionary<string, object>(readinessReport);
            foreach (var item in update)
                if (item.Key != "checks" && item.Key != "blockers" && item.Key != "ok" && item.Key != "message" && item.Key != "checked_utc" && item.Key != "gateway_version" && item.Key != "report_kind") result[item.Key] = item.Value;
            var checks = Child(result, "checks") != null ? new Dictionary<string, object>(Child(result, "checks")) : new Dictionary<string, object>();
            var liveChecks = Child(update, "checks");
            if (liveChecks != null) foreach (var item in liveChecks) checks[item.Key] = item.Value;
            if (!hasFullCheck) checks["full_check"] = new Dictionary<string, object> { { "passed", false }, { "title", "Нужна проверка комплекта" },
                { "detail", "Нажми «Проверить снова» перед запуском Windows." }, { "action", "retry" }, { "action_label", "Проверить комплект" } };
            var blockers = new List<Dictionary<string, object>>();
            foreach (var item in checks)
            {
                var check = item.Value as Dictionary<string, object>;
                if (check == null || Flag(check, "passed")) continue;
                var blocker = new Dictionary<string, object>(check); blocker["code"] = item.Key; blockers.Add(blocker);
            }
            result["checks"] = checks; result["blockers"] = blockers.ToArray(); result["ok"] = blockers.Count == 0;
            result["message"] = blockers.Count == 0 ? Bridge.Message(update) : Text(blockers[0], "title", "Нужна проверка");
            result["report_kind"] = hasFullCheck ? "preflight" : "runtime_status";
            var capabilities = Child(result, "capabilities");
            if (capabilities != null)
            {
                capabilities = new Dictionary<string, object>(capabilities);
                capabilities["test_profile"] = hasFullCheck && Flag(Child(checks, "gateway_package"), "passed") && Flag(Child(checks, "runtime_state"), "passed") && !Flag(capabilities, "stop");
                result["capabilities"] = capabilities;
            }
            return result;
        }

        static readonly string[] PackageChecks = { "runtime_files", "application_files", "engine_identity", "guest_files" };

        static List<Dictionary<string, object>> Checks(Dictionary<string, object> result)
        {
            var checks = new List<Dictionary<string, object>>();
            var package = new List<Dictionary<string, object>>();
            var source = Child(result, "checks");
            if (source != null)
                foreach (var item in source)
                {
                    var check = item.Value as Dictionary<string, object>; if (check == null) continue;
                    var row = new Dictionary<string, object>(check); if (!row.ContainsKey("title")) row["title"] = item.Key;
                    row["detail"] = WithAdvice(Text(row, "detail", ""), row);
                    if (PackageChecks.Contains(item.Key)) package.Add(row); else checks.Add(row);
                }
            // Everything ships inside the ZIP, so its parts are one row: "the program's files", fine or damaged.
            if (package.Count > 0)
            {
                var broken = package.Where(item => !Flag(item, "passed")).ToList();
                var lead = broken.FirstOrDefault(item => Text(item, "action", "") == "prepare") ?? broken.FirstOrDefault();
                checks.Add(new Dictionary<string, object> { { "title", "Программа" }, { "passed", broken.Count == 0 },
                    { "detail", broken.Count == 0 ? "На месте" : String.Join(" ", broken.Select(item => Text(item, "detail", "")).Distinct()) },
                    { "action", Text(lead, "action", "retry") }, { "action_label", Text(lead, "action_label", "") } });
            }
            // A reply from before Python could run (a lone EXE, a partial unpack) has only blockers; show them as rows.
            else if (result != null && result.ContainsKey("blockers") && result["blockers"] is IEnumerable)
                foreach (var blocker in ((IEnumerable)result["blockers"]).Cast<object>().OfType<Dictionary<string, object>>())
                {
                    var row = new Dictionary<string, object>(blocker); row["passed"] = false; row["detail"] = WithAdvice(Text(row, "detail", ""), row); checks.Add(row);
                }
            return checks.OrderBy(item => Flag(item, "passed") ? 2 : Flag(item, "setup_required") ? 1 : 0).ToList();
        }

        void Display(Dictionary<string, object> result)
        {
            result = MergeRuntimeStatus(result);
            bool isReadiness = result.ContainsKey("checks");
            if (isReadiness)
            {
                runtimePollFailed = false;
                readinessReport = result;
                if (!settingsLoaded && result.ContainsKey("settings")) LoadSettings(result);
                if (result.ContainsKey("host")) { settingsHost = Child(result, "host"); }
                ready = Bridge.Ok(result);
                if (pendingOutcome != null && pendingOutcome.IsCompleted) { outcomeUnknown = false; pendingOutcome = null; }
                var startup = Child(result, "startup");
                if (pendingStartReceipt != null && startup != null && Text(startup, "receipt", "") == pendingStartReceipt
                    && (Text(startup, "phase", "") == "ready" || (!Flag(startup, "supervisor_active") && (Text(startup, "phase", "") == "stopped" || Text(startup, "phase", "") == "error"))))
                { outcomeUnknown = false; pendingStartReceipt = null; }
                var capabilities = Child(result, "capabilities");
                stopAvailable = Flag(capabilities, "stop") || Flag(capabilities, "recover_session"); testAvailable = Flag(capabilities, "test_profile");
                var runtime = Child(result, "runtime");
                workState = Text(runtime, "work", "unknown"); gatewayState = Text(runtime, "gateway", "unknown");
                runtimeActive = ActiveVmState(workState) || ActiveVmState(gatewayState);
                var connection = Child(result, "connection");
                var selected = Child(connection, "selected_profile");
                string lastFailure = Text(startup, "gateway_error_message", "");
                if (selected == null) { ConnectionValue.Text = "Добавить подключение"; ConnectionDetail.Text = "Вставь свою ссылку или купи Proxy в магазине"; }
                else
                {
                    string protocol = Text(selected, "protocol", ""); protocol = protocol == "hysteria2" ? "Hysteria2" : protocol.ToUpperInvariant();
                    ConnectionValue.Text = Text(selected, "name", "Профиль");
                    ConnectionDetail.Text = protocol + ", " + (Flag(selected, "needs_correction") ? "нужно исправить адрес" : Flag(selected, "needs_credentials") ? "нужно ввести пароль заново" : Flag(connection, "verified") ? "подключено и проверено" : lastFailure.Length > 0 ? "последний запуск не удался" : "проверится при запуске")
                        + Environment.NewLine + (Text(selected, "protocol", "") == "hysteria2" ? "TCP и UDP. Интернет: только IPv4." : "Только TCP. Интернет: только IPv4.");
                    ConnectionDetail.ToolTip = (lastFailure.Length > 0 && !Flag(connection, "verified") ? lastFailure + Environment.NewLine : "") + "Внешний IPv6 недоступен. Локальная сеть Windows сохраняет IPv6. Для программ с UDP выбери Hysteria2.";
                }
            }
            else
            {
                operationResult = result;
                if (Flag(result, "outcome_unknown")) TrackUnknownOutcome(result);
            }
            var report = readinessReport ?? result;
            var checks = Checks(report);
            var unavailable = UnavailableFolders(report);
            var clipboard = Child(report, "clipboard");
            string clipboardState = Text(clipboard, "status", "off"), clipboardDetail = ClipboardStatusDetail(report);
            // The switch already shows on or off; the caption only reports what the running bridge is doing.
            ClipboardDetail.Text = clipboardState == "off" ? "" : clipboardDetail; Show(ClipboardDetail, ClipboardDetail.Text.Length > 0);
            bool fileServerStopped = FileSharingState(report) == "failed" && Text(Child(report, "host_files"), "code", "") == "FILE_SERVER_STOPPED";
            var hostFiles = Child(report, "host_files");
            bool fileRecovery = Flag(hostFiles, "recovery_required") || Flag(hostFiles, "recovery_log_failed") || Flag(hostFiles, "recovery_channel_failed");
            string recoveryDetail = Flag(hostFiles, "recovery_log_failed") ? "Не удалось записать журнал восстановления. Нажми «Сообщить о проблеме» в разделе «Проверка»." :
                "Открой журнал восстановления: " + Text(hostFiles, "recovery_log", "подробности в отчёте проверки");
            if (Flag(hostFiles, "recovery_channel_failed")) recoveryDetail = "Канал отчёта файлового сервера недоступен. Сохрани работу в Windows, выключи её в панели и запусти заново. " + recoveryDetail;
            if (unavailable.Count > 0) checks.Add(new Dictionary<string, object> { { "passed", false },
                { "title", FileSharingState(report) == "partial" ? "Часть папок ПК недоступна" : "Папки ПК недоступны" },
                { "detail", String.Join(Environment.NewLine, unavailable) } });
            if (fileServerStopped) checks.Add(new Dictionary<string, object> { { "passed", false },
                { "title", "Файловый сервер остановился" }, { "detail", FileServerRestart } });
            if (fileRecovery) checks.Add(new Dictionary<string, object> { { "passed", false },
                { "title", "Операция с файлами требует проверки" }, { "detail", recoveryDetail } });
            // Preflight checks can all pass while the launch itself failed; show that failure where the message points.
            // A slow start may still come up after the timeout; a running Windows clears the row.
            string launchReceipt = operationResult != null && !Bridge.Ok(operationResult) && !runtimeActive ? Text(operationResult, "receipt", "") : "";
            if (launchReceipt.Length > 0) checks.Insert(0, new Dictionary<string, object> { { "passed", false },
                { "title", "Последний запуск не подтверждён" },
                { "detail", WithAdvice("Причина записана в журнал. Отправь отчёт, журналы приложатся сами.", operationResult) }, { "action", "report" }, { "action_label", "Сообщить о проблеме" } });
            if (clipboardState == "failed" || clipboardState == "unconfirmed") checks.Add(new Dictionary<string, object> { { "passed", false },
                { "title", "Общий буфер обмена недоступен" }, { "detail", clipboardDetail } });
            bool setupRequired = checks.Any(item => !Flag(item, "passed") && Flag(item, "setup_required"));
            int failed = checks.Count(item => !Flag(item, "passed") && !Flag(item, "setup_required"));
            int warnings = checks.Count(item => Flag(item, "passed") && Flag(item, "warning"));
            ApplyCheckState(checks.Count == 0 ? 0 : failed > 0 || warnings > 0 ? 3 : setupRequired ? 2 : 1);
            DiagnosticSummary.Text = checks.Count == 0 ? "Не выполнялась" : failed == 0 ? (setupRequired ? "Нужна настройка" : warnings > 0 ? warnings == 1 ? "1 предупреждение" : "Предупреждений: " + warnings : "Всё в порядке") : failed == 1 ? "1 проблема" : failed + (failed < 5 ? " проблемы" : " проблем");
            ChecksHeroTitle.Text = failed > 0 || warnings > 0 ? DiagnosticSummary.Text : checks.Count == 0 ? "Проверка не выполнялась" : setupRequired ? "Нужна настройка" : "Всё в порядке";
            ChecksHeroDetail.Text = checks.Count == 0 ? "ПК и комплект" : setupRequired && failed == 0 ? "Добавь или выбери подключение для запуска Windows." : checks.All(item => !Flag(item, "passed")) ? "Остальное проверится после исправления" : "Пройдено " + checks.Count(item => Flag(item, "passed")) + " из " + checks.Count;

            Dictionary<string, object> blocker = null;
            if (!Bridge.Ok(result))
            {
                var blockers = result.ContainsKey("blockers") ? result["blockers"] as IEnumerable : null;
                if (blockers != null) blocker = blockers.Cast<object>().OfType<Dictionary<string, object>>().OrderBy(item => Flag(item, "setup_required")).FirstOrDefault();
                if (blocker == null && isReadiness) blocker = checks.FirstOrDefault(item => !Flag(item, "passed"));
            }
            StatusText.Text = blocker == null ? Friendly(result) : Text(blocker, "title", Bridge.Message(result));
            if (StatusText.Text.Length > 56) StatusText.Text = "Нужна проверка";
            if (blocker == null && !Bridge.Ok(result) && (Text(result, "code", "") == "runtime_error" || Text(result, "code", "") == "supervisor_exited")) StatusText.Text = "Запуск не подтверждён";
            if (isReadiness && Bridge.Ok(result)) StatusText.Text = RuntimeHeading(workState, gatewayState);
            SetNextStep(blocker == null ? (Bridge.Ok(result) ? "Сначала поднимется защищённое подключение, затем Windows." : Friendly(result)) : Text(blocker, "detail", Bridge.Message(result)), blocker ?? result);
            if (isReadiness && Bridge.Ok(result) && runtimeActive) SetNextStep("Windows: " + VmState(workState) + ". Шлюз: " + VmState(gatewayState, true) + ".");
            suggestedAction = blocker == null ? "retry" : Text(blocker, "action", "retry");
            NextActionButton.Content = blocker == null ? "Проверить снова" : Text(blocker, "action_label", "Проверить снова");
            bool restore = blocker != null && (suggestedAction == "prepare" || suggestedAction == "repair_gateway" || suggestedAction == "recover_session");
            NextActionButton.Style = (Style)FindResource(restore || suggestedAction == "connection" ? "Pill" : "SoftPill");
            if (suggestedAction == "connection") NextActionButton.SetResourceReference(System.Windows.Controls.Control.BackgroundProperty, "AccentDeep");
            else NextActionButton.ClearValue(System.Windows.Controls.Control.BackgroundProperty);
            Show(NextActionButton, !Bridge.Ok(result) && !stopAvailable);
            if (!Bridge.Ok(result))
            {
                // A known cause is shown as its first sentence with its own button; only an unexplained failure points to Проверка.
                if (blocker == null) { StatusText.Text = outcomeUnknown ? "Действие не подтверждено" : "Действие не завершено"; SetNextStep("Причина и что делать дальше в разделе «Проверка»."); }
            }
            if (Flag(Child(report, "capabilities"), "recover_session"))
            {
                StatusText.Text = "Windows завершилась с ошибкой";
                SetNextStep("Заверши прерванный сеанс перед новым запуском.");
                suggestedAction = "recover_session"; NextActionButton.Content = "Завершить прерванный сеанс";
                Show(NextActionButton, true); Show(StopButton, false);
            }

            string displayState = DisplayState(report);
            if (Child(report, "windows_settings") != null && (displayState == "failed" || displayState == "unconfirmed") && blocker == null)
                SetNextStep(displayState == "failed" ? "Windows не применила выбранное разрешение. Выбери другое после выключения." : "Windows ещё не подтвердила разрешение.");
            string filesState = FileSharingState(report);
            if (blocker == null && (filesState == "failed" || filesState == "unavailable")) SetNextStep("Проверь доступность выбранных папок ПК. Windows подключит их снова при следующем входе.");
            if (blocker == null && fileServerStopped) SetNextStep("Проверь последние файлы. Сохрани работу в Windows, выключи её в панели и запусти заново.");
            if (blocker == null && filesState == "partial") SetNextStep("Часть папок ПК недоступна. Открой «Проверка», чтобы узнать какие и почему.");
            if (blocker == null && fileRecovery) SetNextStep(fileServerStopped || Flag(hostFiles, "recovery_channel_failed")
                ? "Сохрани работу в Windows, выключи её в панели и запусти заново. Подробности — в разделе «Проверка»."
                : Flag(hostFiles, "recovery_log_failed") ? "Открой «Проверка» и отправь отчёт: журнал восстановления файлов не удалось сохранить."
                : "Открой журнал восстановления файлов в разделе «Проверка».");
            UpdateHero();
            if (StatusText.Text != shownStatus) { shownStatus = StatusText.Text; Rise(StatusText, 0); Rise(NextStepText, 60); }
            string warning = runtimeActive ? Text(report, "network_warning", "") : "";
            NetworkText.Text = warning; Show(NetworkText, warning.Length > 0);

            RenderChecks(checks, Bridge.Message(result));
            var lines = checks.Select(item => (Flag(item, "warning") ? "Предупреждение: " : Flag(item, "passed") ? "Готово: " : Flag(item, "setup_required") ? "Настройка: " : "Нужно исправить: ") + Text(item, "title", "Проверка") + Environment.NewLine + Text(item, "detail", "")).ToList();
            if (checks.Count == 0) lines.Add(Bridge.Message(result));
            if (operationResult != null && !Bridge.Ok(operationResult))
                lines.Insert(0, WithAdvice(Bridge.Message(operationResult) + Environment.NewLine + Text(operationResult, "detail", ""), operationResult));
            if (warning.Length > 0) lines.Add(warning);
            if (clipboardState != "off") lines.Add("Общий буфер обмена: " + clipboardDetail + Environment.NewLine + Text(clipboard, "code", ""));
            string reportPath = Text(report, "diagnostic_report", "");
            if (reportPath.Length > 0) lines.Add("Отчёт: " + reportPath);
            reportText = String.Join(Environment.NewLine + Environment.NewLine, lines);
            Busy(busy);
            if (!settingsDirty)
            {
                SettingsNote.Foreground = Grey;
                SettingsNote.Text = runtimeActive ? "Настройки можно менять, когда Windows выключена." : "";
            }
        }

        void RenderChecks(List<Dictionary<string, object>> checks, string message)
        {
            shownChecks = checks; shownMessage = message;
            string signature = new JavaScriptSerializer().Serialize(checks.Select(item => new object[] { Flag(item, "passed"), Flag(item, "warning"), Flag(item, "setup_required"), Text(item, "title", ""), Text(item, "detail", ""), Text(item, "action_label", "") }).ToArray()) + message + showPassed;
            if (signature == displayedChecks) return;
            displayedChecks = signature; CheckCards.Children.Clear(); checkActions.Clear();
            // The page never scrolls: problems come first with their own action, passed checks
            // take the place of the problems on request, or show at once when nothing is wrong.
            var passed = checks.Where(item => Flag(item, "passed") && !Flag(item, "warning")).ToList();
            var problems = checks.Where(item => !Flag(item, "passed") || Flag(item, "warning")).ToList();
            if (problems.Count == 0 || showPassed)
            {
                // Two columns of one-line rows hold every check (13 at most) with short titles and results.
                var grid = new UniformGrid { Columns = 2, Margin = new Thickness(6, 6, 6, 6) };
                foreach (var item in passed) grid.Children.Add(PassedRow(Text(item, "title", "Проверка"), Text(item, "detail", "")));
                if (passed.Count > 0) CheckCards.Children.Add(grid);
            }
            else
            {
                // Up to three problems keep two lines of detail; more get one line, and past five the rest wait for the next check.
                foreach (var item in problems.Take(5)) CheckCards.Children.Add(CheckRow(item, problems.Count > 3 ? 1 : 2));
                if (problems.Count > 5) CheckCards.Children.Add(new TextBlock { Text = "Ещё " + (problems.Count - 5) + ", они появятся после исправления этих.", Style = (Style)FindResource("Caption"), Margin = new Thickness(50, 0, 16, 8) });
            }
            // The header line doubles as the switch, so the list keeps its full height for problems.
            bool canToggle = problems.Count > 0 && passed.Count > 0;
            PassedToggle.Content = showPassed ? "Показать проблемы и предупреждения" : "Пройдено " + checks.Count(item => Flag(item, "passed")) + " из " + checks.Count;
            PassedToggle.ToolTip = showPassed ? null : "Показать пройденные проверки";
            Show(PassedToggle, canToggle); Show(ChecksHeroDetail, !canToggle);
            if (checks.Count == 0) CheckCards.Children.Add(new TextBlock { Text = message, Style = (Style)FindResource("Caption"), Margin = new Thickness(16, 6, 16, 10) });
        }

        // 0 not run, 1 all passed, 2 setup needed, 3 problems: the home row and the page header always agree.
        void ApplyCheckState(int state)
        {
            Brush soft = state == 0 ? GreySoft : state == 1 ? GreenSoft : state == 2 ? BlueSoft : OrangeSoft;
            Brush ink = state == 0 ? Grey : state == 1 ? GreenInk : state == 2 ? BlueInk : OrangeInk;
            var symbol = state == 0 ? SymbolRegular.Pulse24 : state == 1 ? SymbolRegular.Checkmark24 : state == 2 ? SymbolRegular.Info24 : SymbolRegular.Warning24;
            DiagnosticPill.Background = soft; DiagnosticSummary.Foreground = ink;
            ChecksHeroBadge.Background = soft; ChecksHeroGlyph.Foreground = ink; ChecksHeroGlyph.Symbol = symbol;
            // The home badge stays a solid tile like its neighbours, only its colour and symbol follow the result.
            DiagnosticBadge.Background = state == 0 ? Teal : state == 1 ? Green : state == 2 ? Blue : Orange;
            DiagnosticGlyph.Symbol = symbol;
        }

        UIElement PassedRow(string title, string detail)
        {
            // "Title: result" in one line; results are kept short in portable_app.py so they fit the column.
            var line = new TextBlock { FontSize = 13, Foreground = Ink, TextTrimming = TextTrimming.CharacterEllipsis, VerticalAlignment = VerticalAlignment.Center };
            line.Inlines.Add(new System.Windows.Documents.Run(detail.Length > 0 ? title + ": " : title));
            line.Inlines.Add(new System.Windows.Documents.Run(detail) { Foreground = Grey });
            return new DockPanel { Margin = new Thickness(10, 4, 8, 4), ToolTip = detail.Length > 0 ? title + ": " + detail : null, Background = Brushes.Transparent, Children = {
                new SymbolIcon { Symbol = SymbolRegular.Checkmark16, FontSize = 13, Foreground = GreenInk, Margin = new Thickness(0, 0, 7, 0), VerticalAlignment = VerticalAlignment.Center }, line } };
        }

        UIElement CheckRow(Dictionary<string, object> item, int detailLines = 2)
        {
            bool setupRequired = Flag(item, "setup_required");
            string title = Text(item, "title", "Проверка"), detail = Text(item, "detail", ""), action = Text(item, "action", "retry"), label = Text(item, "action_label", "");
            var row = new DockPanel { Margin = new Thickness(16, 7, 12, 7), Background = Brushes.Transparent };
            var dot = new Border { Width = 22, Height = 22, CornerRadius = new CornerRadius(11), Background = setupRequired ? BlueSoft : OrangeSoft, Margin = new Thickness(0, 0, 12, 0), VerticalAlignment = VerticalAlignment.Top,
                Child = new SymbolIcon { Symbol = setupRequired ? SymbolRegular.Info16 : SymbolRegular.Warning16, FontSize = 12, Foreground = setupRequired ? BlueInk : OrangeInk } };
            DockPanel.SetDock(dot, Dock.Left); row.Children.Add(dot);
            // "Проверить снова" already sits in the header; a row only offers an action that fixes it.
            if (action != "retry" && label.Length > 0)
            {
                var button = new System.Windows.Controls.Button { Style = (Style)FindResource("SoftPill"), Content = label, Height = 30, FontSize = 12.5, Margin = new Thickness(10, 0, 0, 0), VerticalAlignment = VerticalAlignment.Center };
                button.Click += (sender, e) => RunSuggested(action, sender, e);
                DockPanel.SetDock(button, Dock.Right); row.Children.Add(button); checkActions.Add(button);
            }
            var text = new StackPanel { Children = { new TextBlock { Text = title, FontSize = 14, FontWeight = FontWeights.SemiBold, Foreground = Ink, TextTrimming = TextTrimming.CharacterEllipsis } } };
            // A clamped detail keeps every problem on the page without scrolling; the full text is in the tooltip.
            if (detail.Length > 0) text.Children.Add(new TextBlock { Text = detail, Style = (Style)FindResource("Caption"), Margin = new Thickness(0, 1, 0, 0), MaxHeight = 17 * detailLines, TextTrimming = TextTrimming.CharacterEllipsis, ToolTip = detail });
            row.Children.Add(text);
            return row;
        }

        void UpdateHero()
        {
            bool running = workState == "running";
            bool attention = !ready && readinessReport != null && !runtimeActive;
            StatusIcon.Background = running ? GreenSoft : attention ? GreySoft : BlueSoft;
            StatusGlyph.Foreground = running ? Green : attention ? Grey : Blue;
            Pulse.Fill = running ? Green : Blue;
        }

        static string FormatGiB(int mib) { return ((decimal)mib / 1024).ToString("0.######", CultureInfo.CurrentCulture); }

        // ---------- Offers: the shop page and its bot link are in ShopPage.cs; until the bot exists the link leads to the seller ----------
        const string ContactUrl = "https://t.me/benbadben";

        // A window without a resize frame comes out square on Windows 11 unless the corners are asked for explicitly (DWMWA_WINDOW_CORNER_PREFERENCE = DWMWCP_ROUND).
        [System.Runtime.InteropServices.DllImport("dwmapi.dll")]
        static extern int DwmSetWindowAttribute(IntPtr hwnd, int attribute, ref int value, int size);

        void RoundWindowCorners()
        {
            try
            {
                var handle = new System.Windows.Interop.WindowInteropHelper(this).Handle;
                int round = 2;
                if (handle != IntPtr.Zero) DwmSetWindowAttribute(handle, 33, ref round, sizeof(int));
            }
            catch (Exception) { }  // before Windows 11 the call is absent and the corners stay as the system draws them
        }

        // The shop card is calm: no animation, it only refreshes the catalog in the background.
        void StartShopNudge()
        {
            var refresh = RefreshShopAsync();
        }
        // ---------- Updates from GitHub Releases ----------
        AppUpdate.Offer updateOffer;
        bool updating, checkingUpdate, updateHandedOff, closeAfterUpdateCancel;
        CancellationTokenSource updateCancel;

        async void StartUpdateCheck()
        {
            string report = AppUpdate.TakeReport(Bridge.Root);
            if (report != null)
            {
                UpdateStatusTitle.Text = "Результат обновления"; UpdateStatusText.Text = report;
                ShowUpdateOffer(); Navigate(AppPage.Updates);
                await Task.Delay(TimeSpan.FromHours(6));
            }
            while (!closing)
            {
                await Task.Delay(TimeSpan.FromSeconds(8));
                if (!closing && !updating) await CheckUpdateAsync();
                await Task.Delay(TimeSpan.FromHours(6));
            }
        }

        async void OnCheckUpdates(object sender, RoutedEventArgs e)
        {
            await CheckUpdateAsync();
        }

        async void OnUpdatesRow(object sender, RoutedEventArgs e)
        {
            Navigate(AppPage.Updates);
            if (!updating) await CheckUpdateAsync();
        }

        async Task CheckUpdateAsync()
        {
            if (App.UpdateProbePending || checkingUpdate || closing || updating) return;
            checkingUpdate = true; ShowUpdateOffer();
            UpdateStatusTitle.Text = "Проверяем обновления";
            UpdateStatusText.Text = "Ищем новую версию…";
            UpdateCaption.Text = "Проверяем наличие новой версии";
            try
            {
                var result = await AppUpdate.CheckAsync(ReleaseInfo.Read(Bridge.Root).ReleaseId);
                if (closing) return;
                updateOffer = result.Offer; UpdateStatusText.Text = result.Message;
                if (updateOffer == null) { try { updateOffer = AppUpdate.SavedOffer(Bridge.Root); } catch (Exception) { } }
                UpdateStatusTitle.Text = result.Title;
                UpdateCaption.Text = updateOffer == null || updateOffer.Repair ? result.Title : "Доступна версия " + updateOffer.Id;
                if (updateOffer != null && updateOffer.Offline) UpdateStatusText.Text += " Файлы можно восстановить кнопкой «Обновить».";
            }
            catch (Exception)
            {
                UpdateStatusTitle.Text = "Не удалось проверить";
                UpdateStatusText.Text = "Нет связи с сервером. Проверь интернет и повтори.";
                UpdateCaption.Text = "Не удалось проверить обновления";
                try { updateOffer = AppUpdate.SavedOffer(Bridge.Root); } catch (Exception) { updateOffer = null; }
                if (updateOffer != null)
                {
                    UpdateStatusText.Text = "Нет связи. «Обновить» восстановит файлы из сохранённой копии.";
                    UpdateCaption.Text = "Можно восстановить файлы";
                }
            }
            finally { checkingUpdate = false; ShowUpdateOffer(); }
        }

        void SetStyle(System.Windows.Controls.Button button, string key) { var style = (Style)FindResource(key); if (button.Style != style) button.Style = style; }

        void ShowUpdateOffer()
        {
            bool offered = updateOffer != null;
            Show(UpdatePill, offered && !updating && !updateOffer.Repair);
            Show(UpdateProgress, updating || checkingUpdate);
            if (!updating) UpdateProgress.IsIndeterminate = checkingUpdate;
            CheckUpdatesButton.IsEnabled = !App.UpdateProbePending && !checkingUpdate && !busy && !updating && !updateHandedOff;
            // No pale inactive buttons: while checking nothing is offered, while updating only the text action "Отменить" remains.
            bool idle = !updating && !checkingUpdate && !updateHandedOff;
            Show(CheckUpdatesButton, idle); Show(InstallUpdateButton, updating || (idle && offered));
            // Alone, "Проверить" is the main button; beside "Обновить" it is the quiet one.
            SetStyle(CheckUpdatesButton, offered ? "SoftPill" : "Pill"); Grid.SetColumnSpan(CheckUpdatesButton, offered ? 1 : 2); CheckUpdatesButton.Margin = new Thickness(0, 0, offered ? 5 : 0, 0);
            SetStyle(InstallUpdateButton, updating ? "TextAction" : "Pill"); Grid.SetColumn(InstallUpdateButton, updating ? 0 : 1); Grid.SetColumnSpan(InstallUpdateButton, updating ? 2 : 1);
            InstallUpdateButton.HorizontalAlignment = updating ? HorizontalAlignment.Center : HorizontalAlignment.Stretch; InstallUpdateButton.Margin = new Thickness(updating ? 0 : 5, 0, 0, 0);
            // At the latest version the same action only re-checks and repairs files; say so instead of offering an "update".
            InstallUpdateButton.Content = updating ? "Отменить" : offered && updateOffer.Repair ? "Восстановить" : "Обновить";
            InstallUpdateButton.IsEnabled = !App.UpdateProbePending && !checkingUpdate && !updateHandedOff && (updating || (offered && !busy && !runtimeActive && !outcomeUnknown));
            // The badge says the state before any text is read: working, new version, trouble, or up to date.
            string said = UpdateStatusTitle.Text + " " + UpdateStatusText.Text;
            bool trouble = !updating && (said.Contains("Не удалось") || said.Contains("не установлено") || said.Contains("прервано"));
            bool working = updating || updateHandedOff || checkingUpdate, available = offered && !updateOffer.Repair;
            bool unknown = !working && !trouble && !available && (said.Contains("не определена") || UpdateStatusTitle.Text == "Проверить новую версию");
            UpdateGlyph.Symbol = working ? SymbolRegular.ArrowSync24 : trouble ? SymbolRegular.Warning24 : available ? SymbolRegular.ArrowDownload24 : unknown ? SymbolRegular.Info24 : SymbolRegular.Checkmark24;
            UpdateGlyph.Foreground = working || (!trouble && available) ? BlueInk : trouble ? OrangeInk : unknown ? Grey : GreenInk;
            UpdateBadge.Background = working || (!trouble && available) ? BlueSoft : trouble ? OrangeSoft : unknown ? GreySoft : GreenSoft;
        }

        void UpdateBytesProgress(Dictionary<string, object> value)
        {
            Dispatcher.Invoke(delegate
            {
                string phase = Text(value, "phase", "");
                string title = phase == "bootstrap" || phase == "planned" ? "Готовим обновление" : phase == "prepared" ? "Файлы готовы" : phase == "downloading" ? "Скачиваем обновление" : phase == "assembling" ? "Готовим файлы" : "Проверяем файлы";
                UpdateStatusTitle.Text = title; UpdateCaption.Text = title;
                long done = 0, total = 0;
                bool measured = Int64.TryParse(Text(value, "done_bytes", ""), out done) && Int64.TryParse(Text(value, "total_bytes", ""), out total) && total > 0;
                // One bar for the whole operation: each phase owns a slice and the bar never moves back, so phases no longer look like restarts.
                double low = phase == "bootstrap" ? 0 : phase == "downloading" ? 20 : phase == "assembling" ? 90 : phase == "prepared" || phase == "checking" ? 98 : 10;
                double high = phase == "bootstrap" ? 10 : phase == "downloading" ? 90 : phase == "assembling" ? 98 : phase == "prepared" || phase == "checking" ? 100 : 20;
                double overall = low + (high - low) * (measured ? Math.Min(1.0, done / (double)total) : 0);
                UpdateProgress.IsIndeterminate = false;
                UpdateProgress.Value = Math.Max(UpdateProgress.Value, Math.Min(100, overall));
                UpdatePercent.Text = UpdateProgress.Value.ToString("0") + "%"; Show(UpdatePercent, true);
                // The line under the title explains the stage instead of repeating it.
                UpdateStatusText.Text = (phase == "downloading" ? "Скачиваем только изменённые файлы." : phase == "assembling" ? "Собираем новые файлы из скачанных частей." :
                    phase == "prepared" || phase == "checking" ? "Проверяем файлы перед установкой." : "Сверяем установленные файлы с новой версией.")
                    + " Программа не изменена, можно отменить.";
            });
        }

        async void OnUpdate(object sender, RoutedEventArgs e)
        {
            if (updating) { if (updateCancel != null) updateCancel.Cancel(); return; }
            if (App.UpdateProbePending || updateOffer == null || checkingUpdate) return;
            if (runtimeActive || busy || outcomeUnknown) { SetOperation("Сначала выключи Windows, потом обновляй."); return; }
            Keyboard.ClearFocus();
            if (!await CommitPendingSettingsAsync()) return;
            if (runtimeActive || busy || outcomeUnknown || closing) return;
            updating = true; updateCancel = new CancellationTokenSource(); Busy(true);
            StatusText.Text = "Обновляем Pocket Windows";
            SetNextStep("На время установки панель закроется и откроется сама.");
            UpdateStatusTitle.Text = "Готовим обновление";
            UpdateStatusText.Text = "Сверяем файлы с новой версией. Программа не изменена, можно отменить.";
            UpdatePercent.Text = "0%"; Show(UpdatePercent, true);
            UpdateProgress.IsIndeterminate = false; UpdateProgress.Value = 0;
            AppUpdate.Package package = null;
            try
            {
                try { package = await AppUpdate.PrepareOfferAsync(Bridge.Root, updateOffer, UpdateBytesProgress, updateCancel.Token); }
                catch (OperationCanceledException) { throw; }
                catch (Exception)
                {
                    updateCancel.Token.ThrowIfCancellationRequested();
                    if (updateOffer.Offline || updateOffer.IndexUrl == null || updateOffer.Bytes <= 0 || runtimeActive || outcomeUnknown || closing) throw;
                    string size = Math.Ceiling(updateOffer.Bytes / 1048576.0).ToString("0") + " МБ";
                    if (System.Windows.MessageBox.Show(this, "Не удалось загрузить только изменения. Скачать полный пакет объёмом " + size + "?",
                        "Обновление Pocket Windows", MessageBoxButton.YesNo, MessageBoxImage.Question, MessageBoxResult.No) != MessageBoxResult.Yes) throw;
                    updateCancel.Token.ThrowIfCancellationRequested();
                    package = await AppUpdate.PrepareDownloadAsync(Bridge.Root, updateOffer, true, UpdateBytesProgress, updateCancel.Token);
                }
                updateCancel.Token.ThrowIfCancellationRequested();
                if (runtimeActive || outcomeUnknown) throw new InvalidOperationException("Сначала выключи Windows.");
                AppUpdate.Launch(Bridge.Root, package);
                updateHandedOff = true; ShowUpdateOffer();
                // Say it before the window disappears, so closing reads as a step of the update and not as a crash.
                UpdateStatusTitle.Text = "Устанавливаем обновление"; Show(UpdatePercent, false);
                UpdateStatusText.Text = "Панель закроется и откроется сама через минуту или две.";
                StatusText.Text = "Устанавливаем обновление"; SetNextStep("Панель откроется сама, когда установка закончится.");
                await Task.Delay(2500);
                Close();
            }
            catch (OperationCanceledException)
            {
                UpdateStatusTitle.Text = "Обновление отменено"; UpdateCaption.Text = "Загрузка отменена";
                UpdateStatusText.Text = "Программа не изменилась. Загруженное сохранено: повтор продолжит с этого места.";
            }
            catch (Exception error)
            {
                UpdateStatusTitle.Text = "Не удалось обновить"; UpdateCaption.Text = "Обновление не установлено";
                UpdateStatusText.Text = error.Message;
            }
            finally
            {
                if (!updateHandedOff) AppUpdate.Discard(package);
                updateCancel.Dispose(); updateCancel = null; updating = false;
                if (!closing)
                {
                    Busy(false); UpdateProgress.IsIndeterminate = false; Show(UpdatePercent, false);
                    if (readinessReport != null) Display(readinessReport);
                    ShowUpdateOffer();
                    if (closeAfterUpdateCancel) Close();
                }
            }
        }

        static void OpenContact(string message)
        {
            try { System.Diagnostics.Process.Start(new System.Diagnostics.ProcessStartInfo(ContactUrl + "?text=" + Uri.EscapeDataString(message)) { UseShellExecute = true }); }
            catch (Exception) { System.Windows.MessageBox.Show("Не удалось открыть Telegram. Ссылка на бота: " + ContactUrl, "Pocket Windows"); }
        }

        // ---------- Lifecycle, tray, polling ----------
        void StartLifecycle()
        {
            trayIcon = new Forms.NotifyIcon { Icon = System.Drawing.Icon.ExtractAssociatedIcon(System.Reflection.Assembly.GetExecutingAssembly().Location), Text = "Pocket Windows" };
            trayIcon.DoubleClick += delegate { ShowPanel(false, "tray double click"); };
            trayIcon.MouseUp += delegate (object sender, Forms.MouseEventArgs e) { if (e.Button == Forms.MouseButtons.Right) ShowTrayMenu(); };
            lifecycleTimer.Tick += async delegate { await RefreshRuntimeAsync(); };
            lifecycleTimer.Start(); UpdateTray();
        }

        void UpdateTray()
        {
            if (trayIcon == null || closing) return;
            trayIcon.Visible = runtimeActive || panelHiddenForSession;
            if (trayIcon.Visible && !trayPromotionStarted) PromoteTrayIcon();
        }

        TrayMenu.Item[] TrayItems()
        {
            bool canStop = !busy && pendingOutcome == null && (Flag(Child(readinessReport, "capabilities"), "recover_session") || (!outcomeUnknown && stopAvailable));
            return new[]
            {
                new TrayMenu.Item { Text = "Открыть панель", Icon = SymbolRegular.Open20, Tint = Blue, Run = delegate { ShowPanel(false, "tray menu"); } },
                new TrayMenu.Item { Text = "Выключить Windows", Icon = SymbolRegular.Power20, Tint = Red, Enabled = canStop,
                    Run = async delegate { ShowPanel(false, "tray: stop Windows"); await StopSessionAsync(false); } },
                new TrayMenu.Item { Text = "Выключить Windows и выйти", Icon = SymbolRegular.Power20, Tint = Red, Enabled = canStop || SessionStopped,
                    Run = async delegate { ShowPanel(false, "tray: stop Windows and exit"); await StopSessionAsync(true); } }
            };
        }
        void ShowTrayMenu() { TrayMenu.ShowAt(Forms.Cursor.Position, TrayItems()); }

        // Windows registers the icon a moment after it appears; retry briefly, then give up quietly.
        void PromoteTrayIcon()
        {
            trayPromotionStarted = true;
            string exe = System.Reflection.Assembly.GetExecutingAssembly().Location; int tries = 0;
            var timer = new DispatcherTimer { Interval = TimeSpan.FromSeconds(1) };
            timer.Tick += delegate
            {
                bool done = TrayPromotion.TryPromote(exe);
                if (done || ++tries >= 6) { timer.Stop(); UiLog("tray icon promotion: " + (done ? "done" : "no registry entry")); }
            };
            timer.Start();
        }

        // Why the panel hid or reappeared goes to logs/events.jsonl, so a flicker can be explained afterwards.
        static void UiLog(string message) { Bridge.Event("ui", message); }

        void HidePanelForSession(string why)
        {
            panelHiddenForSession = true; attentionPolls = 0; lastAttention = null; UpdateTray(); Hide();
            UiLog("panel hidden: " + why);
            if (trayIcon != null && !trayNoticeShown)
            {
                trayNoticeShown = true;
                trayIcon.ShowBalloonTip(4000, "Pocket Windows", "Панель свёрнута в трей, значок у часов. Двойной щелчок открывает её, меню выключает Windows.", Forms.ToolTipIcon.Info);
            }
        }

        void ShowPanelAutomatically(string why)
        {
            if (!panelDismissedByUser) { ShowPanel(true, "auto: " + why); return; }
            // The user closed the panel on purpose: say so from the tray instead of reopening the window.
            UiLog("auto-show skipped, user closed the panel: " + why);
            if (trayIcon != null && !attentionNoticeShown)
            {
                attentionNoticeShown = true;
                trayIcon.ShowBalloonTip(5000, "Pocket Windows", "Windows требует внимания. Открой панель двойным щелчком по значку.", Forms.ToolTipIcon.Warning);
            }
        }
        internal void ShowExistingPanel()
        {
            if (closing || updateHandedOff) return;
            closeRequested = false; closeAfterUpdateCancel = false;
            ShowPanel(false, "another Launcher startup");
        }

        void ShowPanel(bool home, string why)
        {
            bool wasHidden = !IsVisible;
            panelDismissedByUser = false; panelHiddenForSession = false; attentionPolls = 0; lastAttention = null; attentionNoticeShown = false;
            if (home && wasHidden) Navigate(AppPage.Home);
            Show(); if (WindowState == WindowState.Minimized) WindowState = WindowState.Normal;
            Activate(); UpdateTray();
            UiLog("panel shown: " + why);
        }

        // Counts consecutive polls with the same reason; only a confirmed one brings the hidden panel back.
        void Attention(string reason)
        {
            attentionPolls = reason == null ? 0 : reason == lastAttention ? attentionPolls + 1 : 1;
            lastAttention = reason;
            if (reason == null) return;
            if (panelHiddenForSession && AttentionPolicy.ShouldReopen(reason, attentionPolls))
            {
                ShowPanelAutomatically(reason + " x" + attentionPolls);
                if (reason == "status-unreadable") SetOperation("Не удалось обновить состояние. Повтори проверку.");
            }
            else UiLog("poll: " + reason + " x" + attentionPolls + (panelHiddenForSession ? ", panel stays in the tray" : ""));
        }

        async void OnClosing(object sender, CancelEventArgs e)
        {
            if (closing) return;
            if (App.UpdateProbePending) { FinishClosing(); return; }
            if (updateHandedOff) { FinishClosing(); return; }
            if (updating && !updateHandedOff)
            { e.Cancel = true; closeAfterUpdateCancel = true; if (updateCancel != null) updateCancel.Cancel(); return; }
            // While Windows runs the tray icon is its only handle, so the panel can hide but never quit.
            if (runtimeActive || outcomeUnknown || pendingOutcome != null || (busy && activeOperationAction != "save-settings"))
            { e.Cancel = true; panelDismissedByUser = true; HidePanelForSession("closed by the user while Windows runs"); return; }
            e.Cancel = true;
            closeRequested = true;
            if (closePending) return;
            closePending = true;
            try
            {
                await Dispatcher.Yield(DispatcherPriority.Background);
                if (!await CommitPendingSettingsAsync()) return;
                if (!closeRequested || runtimeActive || outcomeUnknown || pendingOutcome != null || busy || (startAttempted && !SessionStopped)) return;
                FinishClosing();
                Close();
            }
            finally { closePending = false; closeRequested = false; }
        }

        void FinishClosing()
        {
            closing = true; lifecycleTimer.Stop(); saveTimer.Stop(); toastTimer.Stop();
            if (trayIcon != null) { trayIcon.Visible = false; trayIcon.Dispose(); trayIcon = null; }
        }

        async Task RefreshRuntimeAsync()
        {
            if (closing || busy || runtimePolling || (!runtimeActive && !panelHiddenForSession && !outcomeUnknown)) return;
            runtimePolling = true; int revision = operationRevision;
            try
            {
                var report = await Run("status", null);
                if (closing || busy || revision != operationRevision) return;
                if (report == null || !report.ContainsKey("checks"))
                {
                    runtimePollFailed = true;
                    UiLog("poll: status not readable: " + Bridge.Message(report));
                    Attention(AttentionPolicy.Classify(false, workState, gatewayState, outcomeUnknown));
                    if (IsVisible) { StatusText.Text = "Состояние Windows не подтверждено"; SetNextStep(Bridge.Message(report), report); CheckedAtText.Text = "Состояние не обновилось. Повтори проверку."; }
                    return;
                }
                bool wasUnknown = outcomeUnknown;
                ResolveHostPreparation(report);
                report = MergeRuntimeStatus(report);
                var state = Child(report, "runtime");
                bool changed = wasUnknown != outcomeUnknown || runtimePollFailed || readinessReport == null || state == null || pendingStartReceipt != null
                    || workState != Text(state, "work", "unknown") || gatewayState != Text(state, "gateway", "unknown")
                    || Bridge.Ok(report) != Bridge.Ok(readinessReport) || Flag(report, "network_verified") != Flag(readinessReport, "network_verified")
                    || DisplayState(report) != DisplayState(readinessReport)
                    || new JavaScriptSerializer().Serialize(Child(report, "host_files")) != new JavaScriptSerializer().Serialize(Child(readinessReport, "host_files"))
                    || new JavaScriptSerializer().Serialize(Child(report, "host_preparation")) != new JavaScriptSerializer().Serialize(Child(readinessReport, "host_preparation"))
                    || new JavaScriptSerializer().Serialize(Child(report, "clipboard")) != new JavaScriptSerializer().Serialize(Child(readinessReport, "clipboard"))
                    || new JavaScriptSerializer().Serialize(Child(report, "checks")) != new JavaScriptSerializer().Serialize(Child(readinessReport, "checks"))
                    || new JavaScriptSerializer().Serialize(Child(report, "capabilities")) != new JavaScriptSerializer().Serialize(Child(readinessReport, "capabilities"))
                    || new JavaScriptSerializer().Serialize(Child(report, "force_stop")) != new JavaScriptSerializer().Serialize(Child(readinessReport, "force_stop"))
                    || Text(report, "network_warning", "") != Text(readinessReport, "network_warning", "")
                    || Text(report, "message", "") != Text(readinessReport, "message", "") || (pendingOutcome != null && pendingOutcome.IsCompleted);
                if (changed) { Display(report); Busy(false); }
                Attention(AttentionPolicy.Classify(true, workState, gatewayState, outcomeUnknown));
                string display = DisplayState(report);
                if (panelHiddenForSession && (display == "failed" || display == "unconfirmed") && !displayNoticeShown && trayIcon != null)
                {
                    displayNoticeShown = true; UiLog("poll: Windows display " + display);
                    trayIcon.ShowBalloonTip(5000, "Pocket Windows", "Разрешение Windows не подтверждено. Открой панель, чтобы посмотреть подробности.", Forms.ToolTipIcon.Warning);
                }
                UpdateTray();
            }
            catch (Exception error)
            {
                UiLog("poll: exception " + error.GetType().Name);
                if (!closing && !busy && revision == operationRevision)
                { runtimePollFailed = true; Attention(AttentionPolicy.Classify(false, workState, gatewayState, outcomeUnknown)); }
            }
            finally { runtimePolling = false; }
        }

        // ---------- Settings: saved automatically ----------
        void LoadSettings(Dictionary<string, object> reply)
        {
            originalSettings = new Dictionary<string, object>(Child(reply, "settings"));
            originalWindows = Child(reply, "windows_settings");
            originalViewer = Child(reply, "viewer_settings");
            originalFiles = Child(reply, "file_settings");
            if (reply.ContainsKey("host")) settingsHost = Child(reply, "host");
            settingsLoaded = true; ResetSettings(); Busy(busy);
        }

        void ResetSettings()
        {
            applyingSettings = true;
            try
            {
                int memory; Int32.TryParse(Text(originalSettings, "work_memory_mib", "4096"), out memory);
                MemoryInput.Text = FormatGiB(memory); CpuInput.Text = Text(originalSettings, "vcpus", "2");
                int selected = DefaultMode;
                if (originalWindows != null && !Flag(originalWindows, "fit"))
                    for (int index = 0; index < Modes.GetLength(0); index++)
                        if (Text(originalWindows, "width", "") == Modes[index, 0].ToString() && Text(originalWindows, "height", "") == Modes[index, 1].ToString()) selected = index;
                ResolutionBox.SelectedIndex = selected;                FullscreenSwitch.IsChecked = Flag(originalViewer, "start_fullscreen");
                ClipboardSwitch.IsChecked = originalViewer == null || !originalViewer.ContainsKey("share_clipboard") || Flag(originalViewer, "share_clipboard");
                DirectRuSwitch.IsChecked = !originalSettings.ContainsKey("direct_ru") || Flag(originalSettings, "direct_ru");
                string mode = Text(originalFiles, "mode", "off");
                folders.Clear();
                var saved = originalFiles != null && originalFiles.ContainsKey("folders") ? originalFiles["folders"] as IEnumerable : null;
                if (saved != null) foreach (var folder in saved) folders.Add(Convert.ToString(folder));
                FilesSwitch.IsChecked = mode != "off"; FilesAll.IsChecked = mode != "selected"; FilesSelected.IsChecked = mode == "selected";
                UpdateFilesRows(); UpdateWindowsSummary();
            }
            finally { applyingSettings = false; }
        }

        // Leaves room for the PC itself: a quarter of the memory (at least 4 GiB) and of the cores (at least 2).
        int MemoryLimitGiB()
        {
            int total; if (!Int32.TryParse(Text(settingsHost, "ram_total_mib", "0"), out total) || total <= 0) return 32;
            return Math.Max(1, Math.Min(32, (total - Math.Max(4096, total / 4)) / 1024));
        }
        int CpuLimit()
        {
            int cores; if (!Int32.TryParse(Text(settingsHost, "logical_processors", "0"), out cores) || cores <= 0) return 32;
            return Math.Max(1, Math.Min(32, cores - Math.Max(2, cores / 4)));
        }

        void UpdateFilesRows()
        {
            bool on = FilesSwitch.IsChecked == true;
            Show(FoldersRow, on); Show(FilesChoiceButton, on); Show(FolderPanel, FilesSelected.IsChecked == true); Show(AddFolderButton, FilesSelected.IsChecked == true);
            FilesDetail.Text = !on ? "Windows не видит файлы ПК" : FilesSelected.IsChecked == true ? (folders.Count == 0 ? "Добавь папку" : "Папки ПК в Проводнике: " + folders.Count) : "Диски ПК в Проводнике Windows";
            FolderPanel.Children.Clear();
            foreach (string folder in folders)
            {
                var row = new DockPanel { Margin = new Thickness(0, 2, 0, 2) };
                string path = folder;
                var remove = new System.Windows.Controls.Button { Style = (Style)FindResource("TextAction"), Content = "Убрать", Foreground = Red };
                remove.Click += delegate { folders.Remove(path); UpdateFilesRows(); ScheduleSave(); };
                DockPanel.SetDock(remove, Dock.Right); row.Children.Add(remove);
                row.Children.Add(new TextBlock { Text = path, FontSize = 13.5, Foreground = Ink, VerticalAlignment = VerticalAlignment.Center, TextTrimming = TextTrimming.CharacterEllipsis });
                FolderPanel.Children.Add(row);
            }
        }

        void ScheduleSave() { if (applyingSettings || !settingsLoaded) return; settingsDirty = true; settingsRevision++; UpdateWindowsSummary(); saveTimer.Stop(); saveTimer.Start(); }
        async Task<bool> CommitPendingSettingsAsync()
        {
            Keyboard.ClearFocus(); saveTimer.Stop();
            if (settingsSave != null && !settingsSave.IsCompleted && !await settingsSave) return false;
            while (settingsDirty) if (!await SaveSettingsAsync()) return false;
            return true;
        }
        void OnSettingChanged(object sender, RoutedEventArgs e) { ScheduleSave(); }
        void OnSettingEdited(object sender, KeyboardFocusChangedEventArgs e) { ScheduleSave(); }
        void OnNumberKey(object sender, KeyEventArgs e) { if (e.Key == Key.Enter) { Keyboard.ClearFocus(); ScheduleSave(); } }
        void OnFilesSwitch(object sender, RoutedEventArgs e)
        {
            if (FilesSwitch.IsChecked == true && FilesSelected.IsChecked != true) FilesAll.IsChecked = true;
            UpdateFilesRows(); ScheduleSave();
        }
        void OnFilesMode(object sender, RoutedEventArgs e) { UpdateFilesRows(); ScheduleSave(); }
        void OnFilesChoice(object sender, RoutedEventArgs e) { OpenSheet("Доступ к файлам ПК", FilesSheet); }
        void OnAddFolder(object sender, RoutedEventArgs e)
        {
            using (var dialog = new Forms.FolderBrowserDialog { Description = "Папка ПК, которая будет видна в Windows" })
                if (dialog.ShowDialog() == Forms.DialogResult.OK && !folders.Any(item => String.Equals(item, dialog.SelectedPath, StringComparison.OrdinalIgnoreCase)))
                { folders.Add(dialog.SelectedPath); UpdateFilesRows(); ScheduleSave(); }
        }

        internal static bool TryGiB(string text, out decimal gib)
        {
            return Decimal.TryParse(text.Trim().Replace(',', '.'), NumberStyles.AllowDecimalPoint, CultureInfo.InvariantCulture, out gib);
        }
        void StepMemory(decimal delta)
        {
            decimal gib; if (!TryGiB(MemoryInput.Text, out gib)) gib = 4;
            gib = Math.Min(MemoryLimitGiB(), Math.Max(1, gib));
            gib = Math.Min(MemoryLimitGiB(), Math.Max(1, Math.Round((gib + delta) * 2, MidpointRounding.AwayFromZero) / 2));
            MemoryInput.Text = gib.ToString("0.#", CultureInfo.CurrentCulture); ScheduleSave();
        }
        void StepCpu(int delta)
        {
            int cpus; if (!Int32.TryParse(CpuInput.Text.Trim(), out cpus)) cpus = 2;
            cpus = Math.Min(CpuLimit(), Math.Max(1, cpus));
            CpuInput.Text = Math.Min(CpuLimit(), Math.Max(1, cpus + delta)).ToString(CultureInfo.InvariantCulture); ScheduleSave();
        }
        void OnMemoryDown(object sender, RoutedEventArgs e) { StepMemory(-0.5m); }
        void OnMemoryUp(object sender, RoutedEventArgs e) { StepMemory(0.5m); }
        void StepResolution(int delta)
        {
            int next = Math.Min(ResolutionBox.Items.Count - 1, Math.Max(0, ResolutionBox.SelectedIndex + delta));
            if (next != ResolutionBox.SelectedIndex) ResolutionBox.SelectedIndex = next; // SelectionChanged schedules the save
        }
        void OnResolutionDown(object sender, RoutedEventArgs e) { StepResolution(-1); }
        void OnResolutionUp(object sender, RoutedEventArgs e) { StepResolution(1); }        void OnCpuDown(object sender, RoutedEventArgs e) { StepCpu(-1); }
        void OnCpuUp(object sender, RoutedEventArgs e) { StepCpu(1); }

        bool TryGetSettings(out Dictionary<string, object> value, out string error)
        {
            value = null; error = null;
            decimal gib; int original; Int32.TryParse(Text(originalSettings, "work_memory_mib", "0"), out original);
            int memoryMax = Math.Max(MemoryLimitGiB(), (int)Math.Ceiling((decimal)original / 1024));
            if (!TryGiB(MemoryInput.Text, out gib) || gib < 1 || gib > memoryMax) { error = "Память: число от 1 до " + memoryMax + " ГБ, например 6 или 6,5."; return false; }
            // Unchanged text keeps an old exact MiB value such as 5000.
            int mib = MemoryInput.Text.Trim() == FormatGiB(original) ? original : (int)Math.Round(gib * 1024, MidpointRounding.AwayFromZero);
            int cpus;
            if (!Int32.TryParse(CpuInput.Text.Trim(), NumberStyles.None, CultureInfo.InvariantCulture, out cpus) || cpus < 1 || cpus > Math.Max(CpuLimit(), Convert.ToInt32(Text(originalSettings, "vcpus", "1")))) { error = "Процессоры: целое число от 1 до " + CpuLimit() + "."; return false; }
            bool filesOn = FilesSwitch.IsChecked == true;
            string mode = !filesOn ? "off" : FilesSelected.IsChecked == true ? "selected" : "all";
            if (mode == "selected" && folders.Count == 0) { error = "Добавь хотя бы одну папку ПК."; return false; }
            int resolution = Math.Max(0, ResolutionBox.SelectedIndex);
            value = new Dictionary<string, object>(originalSettings);
            value["schema"] = 1; value["work_memory_mib"] = mib; value["vcpus"] = cpus; value["direct_ru"] = DirectRuSwitch.IsChecked == true;
            value["windows"] = new Dictionary<string, object> { { "schema", 1 }, { "width", Modes[resolution, 0] }, { "height", Modes[resolution, 1] }, { "fit", false } };
            value["viewer"] = new Dictionary<string, object> { { "schema", 1 }, { "start_fullscreen", FullscreenSwitch.IsChecked == true }, { "remember_window", originalViewer == null || !originalViewer.ContainsKey("remember_window") || Flag(originalViewer, "remember_window") }, { "share_clipboard", ClipboardSwitch.IsChecked == true } };
            value["files"] = new Dictionary<string, object> { { "schema", 1 }, { "mode", mode }, { "folders", folders.ToArray() } };
            return true;
        }

        Task<bool> SaveSettingsAsync()
        {
            if (settingsSave == null || settingsSave.IsCompleted) settingsSave = SaveSettingsCoreAsync();
            return settingsSave;
        }
        async Task<bool> SaveSettingsCoreAsync()
        {
            Dictionary<string, object> value; string error;
            if (!settingsLoaded || runtimeActive) return false;
            if (!TryGetSettings(out value, out error)) { SettingsNote.Text = error; SettingsNote.Foreground = Red; return false; }
            SettingsNote.Foreground = Grey;
            if (!BeginOperation("save-settings")) { saveTimer.Start(); return false; }
            int revision = settingsRevision;
            Dictionary<string, object> completed = null;
            try
            {
                completed = await Run("save-settings", value);
                if (closing) return false;
                operationResult = completed;
                if (Bridge.Ok(completed))
                {
                    if (revision == settingsRevision) { settingsDirty = false; settingsLoaded = false; LoadSettings(completed); }
                    SetOperation("");
                    var check = await Run("diagnose", null);
                    if (!closing) Display(check);
                    if (!settingsDirty) SettingsNote.Text = "";
                }
                else { SettingsNote.Text = Friendly(completed); SettingsNote.Foreground = Red; SetOperation(Friendly(completed)); if (Flag(completed, "outcome_unknown")) TrackUnknownOutcome(completed); }
                return Bridge.Ok(completed);
            }
            catch (Exception) { FailedAction("save-settings", completed); SettingsNote.Text = Bridge.Message(operationResult); SettingsNote.Foreground = Red; return false; }
            finally { if (!closing) Busy(false); }
        }

        // ---------- Connection ----------
        async Task<Dictionary<string, object>> ProfileAction(string action, object payload)
        {
            if (action == "test-profile" && !testAvailable) return Bridge.Failure("Проверка подключения сейчас недоступна.");
            if (!BeginOperation(action)) return Bridge.Failure("Дождись завершения текущей операции.");
            Dictionary<string, object> result = null;
            try
            {
                result = await Run(action, payload);
                if (closing) return result;
                operationResult = result; SetOperation(Friendly(result));
                if (!Bridge.Ok(result)) { ProfileErrorText(Friendly(result)); if (Flag(result, "outcome_unknown")) TrackUnknownOutcome(result); return result; }
                ProfileErrorText("");
                if (action == "list-profiles" || action == "get-profile-view") SetOperation("");
                if (result.ContainsKey("profile")) LoadProfileView(Child(result, "profile"));
                if (action == "list-profiles") { profilesLoaded = true; LoadProfileList(result["profiles"]); }
                else if (action == "save-profile" || action == "select-profile" || action == "import-profile" || action == "delete-profile")
                {
                    var list = await Run("list-profiles", null);
                    if (Bridge.Ok(list)) { profilesLoaded = true; LoadProfileList(list["profiles"]); }
                    var status = await Run("status", null);
                    if (status != null && status.ContainsKey("checks")) Display(status);
                    SetOperation(Friendly(result));
                }
                else if (action == "test-profile") ProfileStateText.Text = Flag(result, "verified") ? "Проверка пройдена: сервер отвечает." : "Проверка не подтверждена. Подробности в разделе «Проверка».";
                return result;
            }
            catch (Exception)
            {
                if (result != null && Bridge.Ok(result)) { ProfileErrorText("Изменение сохранено, но состояние не обновилось. Нажми «Проверить снова»."); return result; }
                result = action == "list-profiles" || action == "get-profile-view" ? Bridge.Failure("Не удалось загрузить подключения. Проверь компоненты и повтори.")
                    : Bridge.Unknown("Исход действия с подключением неизвестен. Сначала нажми «Проверить снова».", "profile_operation_failed");
                if (!closing) { operationResult = result; SetOperation(Friendly(result)); if (Flag(result, "outcome_unknown")) TrackUnknownOutcome(result); ProfileErrorText(Friendly(result)); }
                return result;
            }
            finally { if (!closing) Busy(false); }
        }

        async Task LoadProfilesAsync()
        {
            if (busy) { ProfileErrorText("Дождись завершения текущей операции и открой снова."); return; }
            await ProfileAction("list-profiles", null);
        }

        void LoadProfileList(object source)
        {
            profiles = (source as IEnumerable ?? new object[0]).Cast<object>().OfType<Dictionary<string, object>>().ToList();
            ProfileList.Children.Clear();
            foreach (var item in profiles)
            {
                if (ProfileList.Children.Count > 0) ProfileList.Children.Add(new Border { Style = (Style)FindResource("Separator") });
                string id = Text(item, "profile_id", ""), protocol = Text(item, "protocol", "");
                protocol = protocol == "hysteria2" ? "Hysteria2" : protocol.ToUpperInvariant();
                bool selected = Flag(item, "selected");
                // The selected connection is marked by its blue check badge and bold name; no square fill inside the rounded group.
                var row = new DockPanel { Background = Brushes.Transparent };
                var edit = new System.Windows.Controls.Button { Style = (Style)FindResource("TextAction"), Content = "Изменить", VerticalAlignment = VerticalAlignment.Center, Margin = new Thickness(0, 0, 10, 0) };
                edit.Click += async delegate { var view = await ProfileAction("get-profile-view", new Dictionary<string, object> { { "profile_id", id } }); if (Bridge.Ok(view)) ShowEditor("Изменить подключение"); };
                DockPanel.SetDock(edit, Dock.Right); row.Children.Add(edit);
                var badge = new Border { Width = 30, Height = 30, CornerRadius = new CornerRadius(15), Background = selected ? Blue : GreySoft, Margin = new Thickness(16, 0, 14, 0), VerticalAlignment = VerticalAlignment.Center,
                    Child = new SymbolIcon { Symbol = selected ? SymbolRegular.Checkmark20 : SymbolRegular.Globe20, FontSize = 16, Foreground = selected ? Brushes.White : Grey } };
                DockPanel.SetDock(badge, Dock.Left); row.Children.Add(badge);
                row.Children.Add(new StackPanel { VerticalAlignment = VerticalAlignment.Center, Margin = new Thickness(0, 9, 0, 9), Children = {
                    new TextBlock { Text = Text(item, "name", "Профиль"), Style = (Style)FindResource("RowText"), FontWeight = selected ? FontWeights.SemiBold : FontWeights.Normal, TextTrimming = TextTrimming.CharacterEllipsis },
                    new TextBlock { Text = protocol + ", " + Text(item, "host", "") + (Flag(item, "needs_correction") ? ", нужно исправить адрес" : Flag(item, "needs_credentials") ? ", нужен пароль" : ""), Style = (Style)FindResource("Caption"), TextTrimming = TextTrimming.CharacterEllipsis, TextWrapping = TextWrapping.NoWrap } } });
                var button = new System.Windows.Controls.Button { Style = (Style)FindResource("RowNoScale"), Content = row, Padding = new Thickness(0), ToolTip = selected ? "Используется для запуска" : "Использовать для запуска" };
                button.Click += async delegate { if (!selected) await ProfileAction("select-profile", new Dictionary<string, object> { { "profile_id", id } }); };
                Rise(row, ProfileList.Children.Count * 45); ProfileList.Children.Add(button);
            }
            UpdateAddRows();
            Busy(busy);
        }

        void LoadProfileView(Dictionary<string, object> view)
        {
            if (view == null) return;
            profileId = Text(view, "profile_id", null);
            loadedProtocol = Text(view, "protocol", "hysteria2"); loadedObfs = Text(view, "obfs", "");
            authPresent = Flag(view, "auth_present") && !Flag(view, "needs_credentials");
            ProfileName.Text = Text(view, "name", ""); ProfileHost.Text = Text(view, "host", ""); ProfilePort.Text = Text(view, "port", "");
            ProfileSni.Text = Text(view, "tls_server_name", "");
            ProtocolBox.SelectedIndex = Math.Max(0, Array.IndexOf(Protocols, loadedProtocol));
            ObfsSwitch.IsChecked = loadedObfs == "salamander";
            ProxyAuthSwitch.IsChecked = loadedProtocol != "hysteria2" && Flag(view, "auth_present");
            ProfileAuth.Password = ProfileObfsPassword.Password = ProfilePassword.Password = ""; ProfileUser.Text = "";
            AuthCaption.Text = authPresent ? "сохранён, можно не вводить" : "пароль от сервера";
            EditorErrorText(""); UpdateProfileRows(); Busy(busy);
        }

        void NewProfile()
        {
            profileId = null; loadedProtocol = null; loadedObfs = null; authPresent = false;
            ProfileName.Text = ProfileHost.Text = ProfileSni.Text = ProfileUser.Text = ""; ProfilePort.Text = "443";
            ProfileAuth.Password = ProfileObfsPassword.Password = ProfilePassword.Password = "";
            AuthCaption.Text = "пароль от сервера";
            ProtocolBox.SelectedIndex = 0; ObfsSwitch.IsChecked = false; ProxyAuthSwitch.IsChecked = false;
            EditorErrorText(""); UpdateProfileRows(); Busy(busy);
        }

        void OnManualProfile(object sender, RoutedEventArgs e) { NewProfile(); ShowEditor("Новое подключение"); ProfileHost.Focus(); }
        void OnProtocolChanged(object sender, SelectionChangedEventArgs e) { UpdateProfileRows(); }
        void OnProfileToggle(object sender, RoutedEventArgs e) { UpdateProfileRows(); }
        void UpdateProfileRows()
        {
            if (TypeHttps == null) return; // SelectionChanged fires while XAML is still loading
            int kind = Math.Max(0, ProtocolBox.SelectedIndex); bool hy = kind == 0;
            TypeHysteria.IsChecked = kind == 0; TypeSocks.IsChecked = kind == 1; TypeHttp.IsChecked = kind == 2; TypeHttps.IsChecked = kind == 3;
            Show(HysteriaRows, hy); Show(AuthRow, hy); Show(ProxyRows, !hy); Show(ObfsRow, ObfsSwitch.IsChecked == true);
            Show(ProxyAuthRow, ProxyAuthSwitch.IsChecked == true); Show(SniRow, hy || kind == 3);
            UpdateHints();
        }
        // Grey hints sit inside empty fields; PasswordBox has no bindable text, so all are updated here.
        void UpdateHints()
        {
            Show(NameHint, ProfileName.Text.Length == 0); Show(HostHint, ProfileHost.Text.Length == 0); Show(SniHint, ProfileSni.Text.Length == 0);
            Show(AuthCaption, ProfileAuth.Password.Length == 0); Show(ObfsHint, ProfileObfsPassword.Password.Length == 0); Show(ProxyHint, ProfilePassword.Password.Length == 0);
        }
        void OnHintText(object sender, TextChangedEventArgs e) { if (TypeHttps != null) UpdateHints(); }
        void OnSecretChanged(object sender, RoutedEventArgs e) { if (TypeHttps != null) UpdateHints(); }
        void OnTypeClick(object sender, RoutedEventArgs e) { ProtocolBox.SelectedIndex = Convert.ToInt32(((FrameworkElement)sender).Tag, CultureInfo.InvariantCulture); }
        void ProfileErrorText(string text) { ProfileError.Text = text ?? ""; Show(ProfileError, !String.IsNullOrEmpty(text)); EditorErrorText(text); }
        void EditorErrorText(string text) { EditorError.Text = text ?? ""; Show(EditorError, !String.IsNullOrEmpty(text)); Show(EditorExtras, String.IsNullOrEmpty(text)); Show(ExportButton, profileId != null); Show(DeleteProfileButton, profileId != null); }

        bool CanReuseCredentials
        {
            get { return profileId != null && authPresent && Protocols[Math.Max(0, ProtocolBox.SelectedIndex)] == loadedProtocol && (ObfsSwitch.IsChecked == true ? "salamander" : "") == (loadedObfs ?? ""); }
        }

        bool TryProfileRequest(out Dictionary<string, object> request)
        {
            request = null; int port;
            if (String.IsNullOrWhiteSpace(ProfileHost.Text)) { EditorErrorText("Укажи адрес сервера."); return false; }
            if (!Int32.TryParse(ProfilePort.Text, NumberStyles.None, CultureInfo.InvariantCulture, out port) || port < 1 || port > 65535) { EditorErrorText("Порт: целое число от 1 до 65535."); return false; }
            int kind = Math.Max(0, ProtocolBox.SelectedIndex); bool hy = kind == 0;
            string name = String.IsNullOrWhiteSpace(ProfileName.Text) ? ProfileHost.Text.Trim() : ProfileName.Text.Trim();
            var profile = new Dictionary<string, object> { { "name", name }, { "protocol", Protocols[kind] }, { "host", ProfileHost.Text.Trim() }, { "port", port } };
            if ((hy || kind == 3) && !String.IsNullOrWhiteSpace(ProfileSni.Text)) profile["tls_server_name"] = ProfileSni.Text.Trim();
            bool obfs = ObfsSwitch.IsChecked == true;
            if (hy && obfs) profile["obfs"] = "salamander";
            if (hy)
            {
                if (ProfileAuth.Password.Length > 0)
                {
                    var secret = new Dictionary<string, object> { { "auth", ProfileAuth.Password } };
                    if (obfs) { if (ProfileObfsPassword.Password.Length == 0) { EditorErrorText("Введи пароль маскировки."); return false; } secret["obfs_password"] = ProfileObfsPassword.Password; }
                    profile["credentials"] = secret;
                }
                else if (ProfileObfsPassword.Password.Length > 0) { EditorErrorText("Для смены маскировки введи и основной пароль."); return false; }
                else if (!CanReuseCredentials) { EditorErrorText("Введи пароль. После смены типа или маскировки пароль нужен заново."); return false; }
            }
            else if (ProxyAuthSwitch.IsChecked != true) profile["credentials"] = new Dictionary<string, object>();
            else if (ProfileUser.Text.Length > 0 || ProfilePassword.Password.Length > 0)
            {
                if (ProfileUser.Text.Length == 0 || ProfilePassword.Password.Length == 0) { EditorErrorText("Нужны и логин, и пароль."); return false; }
                profile["credentials"] = new Dictionary<string, object> { { "username", ProfileUser.Text }, { "password", ProfilePassword.Password } };
            }
            else if (!CanReuseCredentials) { EditorErrorText("Введи логин и пароль. После смены типа пароль нужен заново."); return false; }
            request = new Dictionary<string, object> { { "profile", profile } };
            if (profileId != null) request["profile_id"] = profileId;
            EditorErrorText(""); return true;
        }

        // A saved or imported profile becomes the one used for the next start: that is what "add" means here.
        async Task UseProfile(Dictionary<string, object> result)
        {
            var saved = Child(result, "profile");
            if (!Bridge.Ok(result) || saved == null) return;
            if (!Flag(saved, "selected")) result = await ProfileAction("select-profile", new Dictionary<string, object> { { "profile_id", Text(saved, "profile_id", "") } });
            if (Bridge.Ok(result)) { LinkInput.Text = ""; Navigate(AppPage.Connection); SetOperation("Готово: «" + Text(saved, "name", "подключение") + "» будет использовано при запуске."); }
        }

        async void OnSaveProfile(object sender, RoutedEventArgs e) { Dictionary<string, object> request; if (TryProfileRequest(out request)) await UseProfile(await ProfileAction("save-profile", request)); }
        async void OnTestProfile(object sender, RoutedEventArgs e)
        {
            Dictionary<string, object> request;
            if (TryProfileRequest(out request)) await ProfileAction("test-profile", request);
        }
        void OnLinkKey(object sender, KeyEventArgs e) { if (e.Key == Key.Enter) OnAddLink(sender, e); }
        async void OnAddLink(object sender, RoutedEventArgs e)
        {
            string link = LinkInput.Text.Trim();
            if (link.Length == 0) { ProfileErrorText("Вставь ссылку вида hysteria2://пароль@адрес:порт"); LinkInput.Focus(); return; }
            await UseProfile(await ProfileAction("import-profile", new Dictionary<string, object> { { "uri", link } }));
        }

        async void OnImportFile(object sender, RoutedEventArgs e)
        {
            var file = new Microsoft.Win32.OpenFileDialog { Filter = "JSON профиль (*.json)|*.json", CheckFileExists = true };
            if (file.ShowDialog(this) != true) return;
            Dictionary<string, object> profile;
            try
            {
                if (new FileInfo(file.FileName).Length > 65536) { ProfileErrorText("Файл больше 64 КиБ."); return; }
                profile = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(File.ReadAllText(file.FileName));
                if (profile == null) { ProfileErrorText("Нужен объект профиля JSON."); return; }
            }
            catch (Exception) { ProfileErrorText("Не удалось прочитать профиль JSON. Проверь формат и доступ к файлу."); return; }
            if (Text(profile, "protocol", "") == "hysteria2" && String.IsNullOrEmpty(Text(Child(profile, "credentials"), "auth", "")))
            {
                NewProfile(); ProfileName.Text = Text(profile, "name", ""); ProfileHost.Text = Text(profile, "host", ""); ProfilePort.Text = Text(profile, "port", "443");
                ProfileSni.Text = Text(profile, "tls_server_name", ""); ObfsSwitch.IsChecked = Text(profile, "obfs", "") == "salamander"; UpdateProfileRows();
                ShowEditor("Введи пароль"); ProfileAuth.Focus(); return;
            }
            await UseProfile(await ProfileAction("import-profile", new Dictionary<string, object> { { "profile", profile } }));
        }

        // Deleting the selected connection leaves none selected: traffic never moves to another server silently.
        async void OnDeleteProfile(object sender, RoutedEventArgs e)
        {
            string id = profileId;
            if (busy || id == null) return;
            var saved = profiles.FirstOrDefault(item => Text(item, "profile_id", "") == id);
            // Without a selection the running session would be reported as needing setup.
            if (runtimeActive && Flag(saved, "selected")) { EditorErrorText("Это подключение выбрано для работающей Windows. Выключи Windows и удали его."); return; }
            string name = Text(saved, "name", "это подключение");
            if (System.Windows.MessageBox.Show(this, "Удалить «" + name + "»? Адрес и пароль будут стёрты с этого ПК. Работающий сеанс не изменится.",
                "Удалить подключение", MessageBoxButton.YesNo, MessageBoxImage.Warning, MessageBoxResult.No) != MessageBoxResult.Yes) return;
            if (Bridge.Ok(await ProfileAction("delete-profile", new Dictionary<string, object> { { "profile_id", id } }))) { NewProfile(); CloseSheet(); }
        }

        // Export opens in the same card: the profile being edited, otherwise the selected one.
        string exportId;
        void OnExportProfile(object sender, RoutedEventArgs e)
        {
            var selected = profiles.FirstOrDefault(item => Flag(item, "selected"));
            exportId = profileId ?? (selected != null ? Text(selected, "profile_id", null) : null);
            if (exportId == null) { ProfileErrorText("Сначала добавь подключение."); return; }
            ExportSecretsSwitch.IsChecked = false;
            OpenSheet("Экспорт подключения", ExportSheet);
        }

        async void OnExportChoose(object sender, RoutedEventArgs e)
        {
            var file = new Microsoft.Win32.SaveFileDialog { Title = "Экспорт подключения в новый файл", Filter = "JSON профиль (*.json)|*.json", DefaultExt = "json", AddExtension = true, OverwritePrompt = false, FileName = "connection.json" };
            if (file.ShowDialog(this) != true) return;
            var result = await ProfileAction("export-profile", new Dictionary<string, object> { { "profile_id", exportId }, { "destination", file.FileName }, { "include_secrets", ExportSecretsSwitch.IsChecked == true } });
            if (Bridge.Ok(result)) CloseSheet();
        }
    }
}
