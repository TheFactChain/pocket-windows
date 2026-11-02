// "Что нового" card on the Updates page. The notes themselves are in ReleaseNotes.cs.
using System;
using System.Collections.Generic;
using System.Windows;
using System.Windows.Controls;

namespace WindowsClaude.Launcher
{
    public partial class MainWindow
    {
        List<ReleaseNote> releaseNotes;
        int notesIndex;

        void OnReleaseNotes(object sender, RoutedEventArgs e)
        {
            if (releaseNotes == null) releaseNotes = ReleaseNotes.BuiltIn();
            if (releaseNotes.Count == 0) return;
            notesIndex = ReleaseNotes.IndexOf(releaseNotes, ReleaseInfo.Read(Bridge.Root).ReleaseId);
            ShowNote();
            OpenSheet("Что нового", NotesSheet);
        }

        void OnNotesNewer(object sender, RoutedEventArgs e) { if (notesIndex > 0) { notesIndex--; ShowNote(); } }
        void OnNotesOlder(object sender, RoutedEventArgs e) { if (notesIndex < releaseNotes.Count - 1) { notesIndex++; ShowNote(); } }

        void ShowNote()
        {
            var note = releaseNotes[notesIndex];
            string installed = ReleaseInfo.Read(Bridge.Root).ReleaseId;
            NotesVersion.Text = "Версия " + note.Id;
            NotesDate.Text = note.DateText;
            Show(NotesBadge, note.Id == installed);
            NotesBadgeText.Text = "Установлена";
            NotesCounter.Text = (notesIndex + 1) + " из " + releaseNotes.Count;
            NotesNewer.IsEnabled = notesIndex > 0;
            NotesOlder.IsEnabled = notesIndex < releaseNotes.Count - 1;
            NotesItems.Children.Clear();
            for (int index = 0; index < note.Items.Count; index++)
            {
                if (index > 0) NotesItems.Children.Add(new Border { Style = (Style)FindResource("Separator") });
                var row = new StackPanel { Margin = new Thickness(0, 3, 0, 3), Children = {
                    new TextBlock { Text = note.Items[index][0], Style = (Style)FindResource("RowText"), FontWeight = FontWeights.SemiBold, TextTrimming = TextTrimming.CharacterEllipsis, TextWrapping = TextWrapping.NoWrap },
                    new TextBlock { Text = note.Items[index][1], Style = (Style)FindResource("Caption"), TextWrapping = TextWrapping.Wrap, MaxHeight = 36, TextTrimming = TextTrimming.CharacterEllipsis, ToolTip = note.Items[index][1] } } };
                NotesItems.Children.Add(row);
                Rise(row, 40 * index);
            }
        }
    }
}
