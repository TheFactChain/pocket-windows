using System;
using System.Collections.Generic;
using System.Reflection;
using System.IO;
using System.Text.RegularExpressions;
using System.Threading.Tasks;

internal static class LauncherSharedSourceRegression
{
    static void Assert(bool value, string message) { if (!value) throw new Exception(message); }
    static int Main(string[] args)
    {
        try
        {
            var unavailable = Bridge.RunAsync(args[0], "test-profile", new { password = "C9-PAYLOAD-SECRET" }).GetAwaiter().GetResult();
            string actionId = Convert.ToString(unavailable["action_id"]);
            Assert(Bridge.AdviceMaxLength == 120, "launcher and backend share the home advice limit");
            var transport = Bridge.CompleteActionReply(Bridge.Unknown("Связь прервалась", "transport_error"), "start", actionId, false);
            Assert(Convert.ToString(transport["advice"]).Length <= Bridge.AdviceMaxLength, "local backend fallback advice fits the home limit");
            Assert(Regex.IsMatch(actionId, "^[0-9a-f]{32}$"), "local kit failure keeps a generated operation ID");
            string events = File.ReadAllText(Path.Combine(Bridge.Root, "logs", "events.jsonl"));
            Assert(events.Contains(actionId) && events.Contains("action_started") && events.Contains("action_finished"), "operation lifecycle uses the same ID");
            Assert(!events.Contains("C9-PAYLOAD-SECRET"), "operation history never includes payload secrets");
            string scripts = Path.Combine(args[0], "scripts");
            Directory.CreateDirectory(scripts);
            File.WriteAllText(Path.Combine(scripts, "Prepare-Host.ps1"),
                "@{ok=$false;code='feature_missing';child_action_id=$env:POCKET_WINDOWS_ACTION_ID} | ConvertTo-Json -Compress");
            var helper = Bridge.RunAsync(args[0], "prepare-host", null).GetAwaiter().GetResult();
            Assert(Convert.ToString(helper["action_id"]) == Convert.ToString(helper["child_action_id"]), "PowerShell inherits the operation ID without a command line argument");
            var late = new TaskCompletionSource<Dictionary<string, object>>();
            var replyType = typeof(Bridge).GetNestedType("PendingReply", BindingFlags.NonPublic);
            var lateUnknown = (Dictionary<string, object>)Activator.CreateInstance(replyType,
                BindingFlags.Instance | BindingFlags.NonPublic, null,
                new object[] { Bridge.Unknown("Операция продолжается", "timeout"), late.Task }, null);
            var correlated = Bridge.CompleteActionReply(lateUnknown, "start", actionId, false);
            Assert(Convert.ToString(correlated["action_id"]) == actionId, "pending response retains action ID");
            late.SetResult(new Dictionary<string, object> { { "ok", true } });
            Assert(Convert.ToString(Bridge.PendingOperation(correlated).GetAwaiter().GetResult()["action_id"]) == actionId,
                "settled response retains its original action ID");
            foreach (string code in new[] { "ready", "restart_required", "uac_cancelled", "outcome_unknown", "unsupported_host", "unsafe_path",
                "dism_failed", "feature_unavailable", "invalid_result", "error", "feature_query_failed", "feature_missing", "source_missing",
                "download_failed", "access_denied", "hypervisor_disabled", "virtualization_unavailable", "hypervisor_unavailable", "servicing_busy", "feature_pending", "future_code" })
            {
                var diagnostics = new Dictionary<string, object> { { "error_code", "0x800f081f" }, { "stage", "enable" } };
                var source = new Dictionary<string, object> { { "ok", code == "ready" }, { "code", code }, { "message", "canonical English" }, { "diagnostics", diagnostics } };
                var result = Bridge.CompleteHostPreparationAsync(args[0], source).GetAwaiter().GetResult();
                if (code == "ready")
                {
                    Assert(!Bridge.Ok(result) && result.ContainsKey("blockers"), "ready requires a working verification kit");
                    Assert(Object.ReferenceEquals(result["preparation_result"], source), "kit failure retains preparation diagnostics");
                }
                else
                {
                    Assert(Bridge.Message(result) != "canonical English", "localized outcome: " + code);
                    if (code == "unsupported_host")
                        Assert(Bridge.Message(result).Contains("Windows 10") && Bridge.Message(result).Contains("2004"), "unsupported host explains the Windows 10 version floor");
                    Assert(Object.ReferenceEquals(result["diagnostics"], diagnostics), "structured diagnostics retained");
                    if (code == "future_code") Assert(!Bridge.Message(result).Contains("BIOS"), "unknown failure never invents firmware cause");
                    if (code == "restart_required") Assert((bool)result["restart_required"], "restart does not require Python or probe");
                }
            }
            var delayed = new TaskCompletionSource<Dictionary<string, object>>();
            var pendingType = typeof(Bridge).GetNestedType("PendingReply", BindingFlags.NonPublic);
            var pending = (Dictionary<string, object>)Activator.CreateInstance(pendingType,
                BindingFlags.Instance | BindingFlags.NonPublic, null,
                new object[] { Bridge.Unknown("Подготовка продолжается", "timeout"), delayed.Task }, null);
            var waiting = Bridge.CompleteHostPreparationAsync(args[0], pending).GetAwaiter().GetResult();
            Assert(Bridge.PendingOperation(waiting) != null, "timeout retains the ongoing preparation");
            delayed.SetResult(new Dictionary<string, object> { { "ok", false }, { "code", "source_missing" }, { "message", "canonical English" } });
            var settled = Bridge.PendingOperation(waiting).GetAwaiter().GetResult();
            Assert(Bridge.Message(settled) != "canonical English" && (string)settled["code"] == "source_missing", "late helper outcome is localized without losing its cause");
            var latePreparation = new TaskCompletionSource<Dictionary<string, object>>();
            var engineVerification = new TaskCompletionSource<Dictionary<string, object>>();
            var preparation = new Dictionary<string, object> { { "ok", true }, { "code", "ready" } };
            var pendingVerification = (Dictionary<string, object>)Activator.CreateInstance(pendingType,
                BindingFlags.Instance | BindingFlags.NonPublic, null,
                new object[] { Bridge.Unknown("Проверка продолжается", "timeout"), engineVerification.Task }, null);
            pendingVerification["preparation_result"] = preparation;
            var lateReply = (Dictionary<string, object>)Activator.CreateInstance(pendingType,
                BindingFlags.Instance | BindingFlags.NonPublic, null,
                new object[] { Bridge.Unknown("Подготовка продолжается", "timeout"), latePreparation.Task }, null);
            var chain = Bridge.CompleteHostPreparationAsync(args[0], lateReply).GetAwaiter().GetResult();
            // The late preparation continuation hands off the same PendingReply shape as a timed out verify-host.
            latePreparation.SetResult(pendingVerification);
            var chainCompletion = Bridge.PendingOperation(chain);
            Assert(!chainCompletion.IsCompleted, "late preparation remains pending while its engine verification is running");
            engineVerification.SetResult(new Dictionary<string, object> { { "ok", false }, { "code", "engine_probe_failed" }, { "message", "Проверка двигателя не пройдена" } });
            var engineResult = chainCompletion.GetAwaiter().GetResult();
            Assert(Bridge.PendingOperation(engineResult) == null && (string)engineResult["code"] == "engine_probe_failed",
                "late preparation resolves to the final engine outcome, never a nested pending reply");
            Assert(Object.ReferenceEquals(engineResult["preparation_result"], preparation), "flattening retains the preparation result");
            Console.WriteLine("PASS host preparation bridge"); return 0;
        }
        catch (Exception error) { Console.Error.WriteLine(error); return 1; }
    }
}
