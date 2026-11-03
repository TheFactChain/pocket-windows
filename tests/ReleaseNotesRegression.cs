using System;
using System.Linq;

// Release notes of Launcher: the built-in list is valid, the newest version comes first, text has no dashes, and broken input is rejected.
internal static class ReleaseNotesRegression
{
    static void Assert(bool value, string message) { if (!value) throw new Exception(message); }

    static int Main(string[] args)
    {
        var notes = ReleaseNotes.BuiltIn();
        Assert(notes.Count >= 18, "the history has every published release");
        Assert(notes[0].Id == "2026.11.03.1" && notes[0].Date == new DateTime(2026, 11, 3), "the newest release is first");
        for (int index = 1; index < notes.Count; index++)
            Assert(new Version(notes[index - 1].Id).CompareTo(new Version(notes[index].Id)) > 0 && notes[index - 1].Date >= notes[index].Date, "newest first at " + notes[index].Id);
        Assert(notes.All(note => note.Items.Count >= 1 && note.Items.Count <= 4 && note.Items.All(item => item[0].Length > 0)), "every release has up to four titled items");
        foreach (string id in new[] { "2026.11.03.1", "2026.11.02.5" })
        {
            var note = notes.Single(entry => entry.Id == id);
            Assert(note.Items.Count == 1 && note.Items[0][0] == "Внедрена поддержка Windows 10" && note.Items[0][1] == "", "Windows 10 note is one sentence");
        }
        Assert(notes.All(note => note.Items.All(item => !(item[0] + item[1]).Contains("—") && !(item[0] + item[1]).Contains("–") && !(item[0] + item[1]).Contains("·"))), "no dashes or middle dots in the texts");
        Assert(notes[0].DateText == "3 ноября 2026", "the date reads in Russian");
        Assert(ReleaseNotes.IndexOf(notes, "2026.11.01.4") == 4 && ReleaseNotes.IndexOf(notes, null) == 0 && ReleaseNotes.IndexOf(notes, "dev") == 0, "the list opens at the installed version");

        string mixed = "{\"releases\":[{\"id\":\"2026.01.02.1\",\"date\":\"2026-01-02\",\"items\":[{\"title\":\"A\\u0007B\",\"text\":\"t\"},{\"title\":\"\",\"text\":\"x\"},5]},"
            + "{\"id\":\"bad\",\"date\":\"2026-01-02\",\"items\":[{\"title\":\"A\"}]},{\"id\":\"2026.01.01.1\",\"date\":\"nope\",\"items\":[{\"title\":\"A\"}]},"
            + "{\"id\":\"2026.01.02.1\",\"date\":\"2026-01-02\",\"items\":[{\"title\":\"dup\"}]},{\"id\":\"2026.01.01.2\",\"date\":\"2026-01-01\",\"items\":[]}]}";
        var parsed = ReleaseNotes.Parse(mixed);
        Assert(parsed != null && parsed.Count == 1 && parsed[0].Items.Count == 1 && parsed[0].Items[0][0] == "AB", "invalid releases and items are skipped, control characters removed");
        Assert(ReleaseNotes.Parse("{\"releases\":[]}") == null && ReleaseNotes.Parse("[]") == null && ReleaseNotes.Parse("not json") == null && ReleaseNotes.Parse(null) == null, "nothing usable: rejected");
        Assert(ReleaseNotes.Parse(new string(' ', 70000)) == null, "an oversized document is rejected");
        Console.WriteLine("ok");
        return 0;
    }
}
