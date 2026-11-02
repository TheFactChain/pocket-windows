// Release notes shown on the Updates page: the copy built into Launcher.exe, newest version first.
// Notes of a version travel with that version, so a newer release is described after it is installed.
using System;
using System.Collections;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Text;
using System.Text.RegularExpressions;
using System.Web.Script.Serialization;

internal sealed class ReleaseNote
{
    internal string Id;
    internal DateTime Date;
    internal List<string[]> Items = new List<string[]>();  // { what was added, how it works }
    internal string DateText { get { return ReleaseNotes.DateText(Date); } }
}

internal static class ReleaseNotes
{
    const int MaxBytes = 65536, MaxReleases = 60, MaxItems = 4;
    static readonly Regex IdPattern = new Regex(@"^\d{4}\.\d{2}\.\d{2}\.\d{1,2}$", RegexOptions.Compiled);
    static readonly string[] Months = { "января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря" };

    internal static string DateText(DateTime date) { return date.Day + " " + Months[date.Month - 1] + " " + date.Year; }

    static string Clean(object value, int limit)
    {
        string text = value == null ? "" : Regex.Replace(Convert.ToString(value, CultureInfo.InvariantCulture), @"\p{C}", "").Trim();
        return text.Length > limit ? text.Substring(0, limit) : text;
    }

    // A release without a valid id, a date or any usable item is skipped; a document without releases is rejected.
    internal static List<ReleaseNote> Parse(string json)
    {
        try
        {
            if (json == null || json.Length > MaxBytes) return null;
            var root = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(json);
            var list = root != null && root.ContainsKey("releases") ? root["releases"] as IEnumerable : null;
            if (list == null) return null;
            var result = new List<ReleaseNote>();
            foreach (object entry in list.Cast<object>().Take(MaxReleases))
            {
                var map = entry as Dictionary<string, object>;
                if (map == null) continue;
                string id = map.ContainsKey("id") ? Clean(map["id"], 16) : "";
                DateTime date;
                if (!IdPattern.IsMatch(id) || result.Any(known => known.Id == id)
                    || !map.ContainsKey("date") || !DateTime.TryParseExact(Clean(map["date"], 10), "yyyy-MM-dd", CultureInfo.InvariantCulture, DateTimeStyles.None, out date)) continue;
                var note = new ReleaseNote { Id = id, Date = date };
                var items = map.ContainsKey("items") ? map["items"] as IEnumerable : null;
                if (items != null)
                    foreach (object raw in items.Cast<object>().Take(MaxItems))
                    {
                        var item = raw as Dictionary<string, object>;
                        if (item == null) continue;
                        string title = item.ContainsKey("title") ? Clean(item["title"], 48) : "", text = item.ContainsKey("text") ? Clean(item["text"], 130) : "";
                        if (title.Length > 0) note.Items.Add(new[] { title, text });
                    }
                if (note.Items.Count > 0) result.Add(note);
            }
            return result.Count > 0 ? result : null;
        }
        catch (Exception) { return null; }
    }

    internal static List<ReleaseNote> BuiltIn()
    {
        using (var stream = Assembly.GetExecutingAssembly().GetManifestResourceStream("release-notes.json"))
        using (var reader = new StreamReader(stream, Encoding.UTF8)) return Parse(reader.ReadToEnd()) ?? new List<ReleaseNote>();
    }

    // Where to open the list: at the installed version, or at the newest one when this build is not in the list (development build).
    internal static int IndexOf(List<ReleaseNote> notes, string releaseId)
    {
        int index = notes.FindIndex(note => note.Id == releaseId);
        return index < 0 ? 0 : index;
    }
}
