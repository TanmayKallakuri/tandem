// tandem.exe: checks that tandem's files are there, starts it, and says in plain words what is
// wrong if it can't. The installer runs a copy of it too, to close a running tandem and to deal
// with personal files. Built by build_msi.py with the C# compiler that comes with Windows (C# 5).
using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Win32;

internal static class Launcher
{
    private const string UpgradeCode = "{UPGRADE_CODE}";
    private const string KeyTarget = "tandem/anthropic-api-key";
    private const string Title = "tandem couldn't start";
    private const string Website = "https://tandem-for-windows.vercel.app/#download";
    private const int WatchMs = 60000;

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern IntPtr OpenEvent(uint access, bool inherit, string name);
    [DllImport("kernel32.dll")]
    private static extern bool SetEvent(IntPtr handle);
    [DllImport("kernel32.dll")]
    private static extern bool CloseHandle(IntPtr handle);
    [DllImport("user32.dll")]
    private static extern bool AllowSetForegroundWindow(int pid);
    [DllImport("user32.dll")]
    private static extern bool SystemParametersInfo(int action, int param, IntPtr value, int flags);
    [DllImport("msi.dll", CharSet = CharSet.Unicode)]
    private static extern int MsiEnumRelatedProducts(string upgrade, int reserved, int index, StringBuilder product);
    [DllImport("msi.dll", CharSet = CharSet.Unicode)]
    private static extern int MsiGetProductInfo(string product, string property, StringBuilder value, ref int length);
    [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern bool CredRead(string target, int type, int flags, out IntPtr credential);
    [DllImport("advapi32.dll")]
    private static extern void CredFree(IntPtr credential);
    [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern bool CredDelete(string target, int type, int flags);

    [STAThread]
    private static int Main(string[] args)
    {
        Application.EnableVisualStyles();
        string home = Path.GetDirectoryName(Assembly.GetExecutingAssembly().Location);
        string first = args.Length > 0 ? args[0] : "";
        if (first == "--check")
            return Missing(home).Count == 0 ? 0 : 1;
        if (first == "--quit" && args.Length > 1)
        {
            return Quit(Path.GetFullPath(args[1]), args.Length > 2 ? args[2] : "");
        }
        if (first == "--remove-data")
        {
            bool ask = args.Length < 2 || args[1] != "yes";
            return RemoveData(ask, args.Length > 2 ? args[2] : KeyTarget);
        }
        if (first == "--forget-login")
            return ForgetLogin();
        return Start(home, args);
    }

    // ------------------------------------------------------------------ starting

    private static List<string> Missing(string home)
    {
        var bad = new List<string>();
        string list = Path.Combine(home, "files.txt");
        if (!File.Exists(list))
        {
            bad.Add("files.txt");
            return bad;
        }
        int listed = 0;
        foreach (string line in File.ReadAllLines(list, Encoding.UTF8))
        {
            int tab = line.IndexOf('\t');
            if (tab < 0)
                continue;
            listed++;
            string size = line.Substring(0, tab), name = line.Substring(tab + 1);
            var file = new FileInfo(Path.Combine(home, name));
            // "*": a library the person may swap for their own build of it (LGPL).
            if (!file.Exists || (size != "*" && file.Length.ToString() != size))
                bad.Add(name);
        }
        if (listed == 0)
            bad.Add("files.txt");  // emptied, so it says nothing
        return bad;
    }

    private static int Start(string home, string[] args)
    {
        List<string> bad = Missing(home);
        if (bad.Count > 0)
        {
            string some = string.Join("\n", bad.GetRange(0, Math.Min(3, bad.Count)).ToArray());
            return Problem(
                "Some of tandem's files are missing or damaged, for example:\n\n" + some +
                "\n\nA virus scanner may have removed them.", true,
                "missing or damaged: " + string.Join(", ", bad.ToArray()));
        }
        var line = new StringBuilder("-I -m tandem_start");
        foreach (string arg in args)
            line.Append(' ').Append(Quote(arg));
        var info = new ProcessStartInfo(Path.Combine(home, @"runtime\pythonw.exe"), line.ToString());
        info.UseShellExecute = false;
        info.WorkingDirectory = Environment.GetFolderPath(Environment.SpecialFolder.UserProfile);
        try
        {
            using (Process app = Process.Start(info))
            {
                AllowSetForegroundWindow(app.Id);
                if (!app.WaitForExit(WatchMs) || app.ExitCode == 0)
                    return 0;
                string what = app.ExitCode == 2
                    ? "tandem couldn't read your settings file.\n\nFix or delete " +
                      @"%APPDATA%\tandem\config.toml, then start tandem again."
                    : "tandem stopped while it was starting. The log may say why.";
                return Problem(what, app.ExitCode != 2, "tandem ended with code " + app.ExitCode);
            }
        }
        catch (Win32Exception exc)
        {
            return Problem(
                "Windows would not run part of tandem. tandem is not code-signed, so Smart App " +
                "Control or a virus scanner may be blocking it.\n\nWindows said: " + exc.Message, false,
                "could not start pythonw.exe: " + exc.Message);
        }
    }

    private static string Quote(string arg)
    {
        if (arg.Length > 0 && arg.IndexOfAny(new[] { ' ', '\t', '"' }) < 0)
            return arg;
        var out_ = new StringBuilder("\"");
        int slashes = 0;
        foreach (char c in arg)
        {
            if (c == '"')
                out_.Append('\\', slashes + 1);
            slashes = c == '\\' ? slashes + 1 : 0;
            out_.Append(c);
        }
        return out_.Append('\\', slashes).Append('"').ToString();
    }

    private static string InstalledProduct()
    {
        var code = new StringBuilder(39);
        return MsiEnumRelatedProducts(UpgradeCode, 0, 0, code) == 0 ? code.ToString() : null;
    }

    private static string About(string product, string property)
    {
        int length = 1024;
        var value = new StringBuilder(length);
        return MsiGetProductInfo(product, property, value, ref length) == 0 ? value.ToString() : "";
    }

    // Windows takes the files from the .msi that was opened, and asks for it if it is gone.
    private static bool HasInstaller(string product)
    {
        try
        {
            string name = About(product, "PackageName");
            return name.Length > 0 && File.Exists(Path.Combine(About(product, "InstallSource"), name));
        }
        catch (ArgumentException) { return false; }
    }

    private static int Problem(string message, bool filesHelp, string detail)
    {
        string product = InstalledProduct();
        bool canRepair = product != null && HasInstaller(product);
        if (filesHelp)
            message += canRepair
                ? "\n\nChoose Repair to put tandem's files back."
                : "\n\nTo put tandem's files back, download the installer again and open it. " +
                  "Your settings and login stay as they are.";
        string logs = Path.Combine(Environment.GetEnvironmentVariable("LOCALAPPDATA") ?? "", @"tandem\logs");
        string log = Path.Combine(logs, "startup.log");
        try
        {
            Directory.CreateDirectory(logs);
            File.AppendAllText(log, DateTime.Now.ToString("s") + " " + detail + Environment.NewLine);
        }
        catch (IOException) { }
        catch (UnauthorizedAccessException) { }

        var form = new Form
        {
            Text = Title, AutoSize = true, AutoSizeMode = AutoSizeMode.GrowAndShrink,
            FormBorderStyle = FormBorderStyle.FixedDialog, MaximizeBox = false, MinimizeBox = false,
            StartPosition = FormStartPosition.CenterScreen, AutoScaleMode = AutoScaleMode.Dpi,
            Font = SystemFonts.MessageBoxFont, Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath),
        };
        var column = new FlowLayoutPanel
        {
            FlowDirection = FlowDirection.TopDown, AutoSize = true, Padding = new Padding(16),
        };
        column.Controls.Add(new Label
        {
            Text = message + "\n\nThe log is here:\n" + log, AutoSize = true,
            MaximumSize = new Size(520, 0), Margin = new Padding(0, 0, 0, 16),
        });
        var buttons = new FlowLayoutPanel { AutoSize = true };
        if (filesHelp && !canRepair)
        {
            var website = new Button { Text = "Open the website", AutoSize = true };
            website.Click += delegate { Process.Start(Website); };
            buttons.Controls.Add(website);
        }
        if (filesHelp && canRepair)
        {
            var repair = new Button { Text = "Repair", AutoSize = true };
            repair.Click += delegate
            {
                string msiexec = Path.Combine(Environment.SystemDirectory, "msiexec.exe");
                Process.Start(msiexec, "/fa " + product + " /passive");
                form.Close();
            };
            buttons.Controls.Add(repair);
        }
        var open = new Button { Text = "Open log folder", AutoSize = true };
        open.Click += delegate { Process.Start(logs); };
        var close = new Button { Text = "Close", AutoSize = true };
        close.Click += delegate { form.Close(); };
        buttons.Controls.Add(open);
        buttons.Controls.Add(close);
        column.Controls.Add(buttons);
        form.Controls.Add(column);
        form.CancelButton = close;
        form.Shown += delegate { form.Activate(); };
        Application.Run(form);
        return 1;
    }

    // ------------------------------------------------------------------ for the installer

    // Only what runs from tandem's own folder: other copies of tandem or Python are not ours.
    private static List<Process> Running(string home, params string[] names)
    {
        var found = new List<Process>();
        string under = home.TrimEnd('\\', '.') + "\\";
        int self = Process.GetCurrentProcess().Id;
        foreach (string name in names)
            foreach (Process p in Process.GetProcessesByName(name))
                try
                {
                    if (p.Id != self && p.MainModule.FileName.StartsWith(under, StringComparison.OrdinalIgnoreCase))
                        found.Add(p);
                }
                catch (Win32Exception) { }  // as administrator, or another person's
                catch (InvalidOperationException) { }  // it just ended
        return found;
    }

    private static void Kill(List<Process> processes)
    {
        foreach (Process p in processes)
            try { p.Kill(); p.WaitForExit(5000); }
            catch (Win32Exception) { }
            catch (InvalidOperationException) { }
    }

    // Nonzero stops the installer, which is only right when tandem really can't be closed.
    private static int Quit(string home, string uiLevel)
    {
        // The watching tandem.exe first: it would report the app it watches as having failed.
        Kill(Running(home, "tandem"));
        // Restarted as administrator, it can be neither seen into nor asked.
        IntPtr ask = OpenEvent(0x0002, false, @"Local\tandem-tray-quit");
        if (ask == IntPtr.Zero && Marshal.GetLastWin32Error() == 5)
        {
            if (uiLevel != "2")  // 2: a silent install, which shows nothing
                MessageBox.Show(
                    "tandem is running as administrator. Right-click its icon next to the clock, " +
                    "choose Quit, then start this again.", "tandem", MessageBoxButtons.OK,
                    MessageBoxIcon.Information, MessageBoxDefaultButton.Button1,
                    (MessageBoxOptions)0x40000);  // topmost
            return 1;
        }
        List<Process> apps = Running(home, "pythonw", "python");
        if (ask != IntPtr.Zero)
        {
            if (apps.Count > 0)  // only then: another copy of tandem keeps running
            {
                SetEvent(ask);
                for (int i = 0; i < 300 && Running(home, "pythonw", "python").Count > 0; i++)
                    Thread.Sleep(100);
            }
            CloseHandle(ask);
        }
        List<Process> left = Running(home, "pythonw", "python", "ant");
        Kill(left);
        if (left.Count > 0)  // one of them may have been hiding the mouse pointer
            SystemParametersInfo(0x0057, 0, IntPtr.Zero, 0);  // SPI_SETCURSORS: the usual pointers
        return 0;
    }

    // "Start when I log in to Windows" (src/tandem/win/autostart.py).
    private static int ForgetLogin()
    {
        const string windows = @"Software\Microsoft\Windows\CurrentVersion\";
        try
        {
            foreach (string key in new[] { windows + "Run", windows + @"Explorer\StartupApproved\Run" })
                using (RegistryKey k = Registry.CurrentUser.OpenSubKey(key, true))
                    if (k != null)
                        k.DeleteValue("tandem-app", false);
        }
        catch (System.Security.SecurityException) { return 1; }
        catch (UnauthorizedAccessException) { return 1; }
        return 0;
    }

    // The same rules as uninstall.ps1: only what tandem itself writes, and only if asked for.
    private static int RemoveData(bool ask, string keyTarget)
    {
        var files = new List<string>();
        var folders = new List<string>();  // removed only if that leaves them empty
        string roaming = Environment.GetEnvironmentVariable("APPDATA");
        string local = Environment.GetEnvironmentVariable("LOCALAPPDATA");
        var what = new StringBuilder();
        if (!string.IsNullOrEmpty(roaming))
        {
            string dir = Path.Combine(roaming, "tandem");
            int before = files.Count;
            Add(files, dir, "config.toml", "config-*.tmp", "preferences.md", "setup.json", "tips.json");
            folders.Add(dir);
            if (files.Count > before)
                what.AppendLine("  • your settings and saved preferences");
        }
        if (!string.IsNullOrEmpty(local))
        {
            string dir = Path.Combine(local, "tandem");
            int before = files.Count;
            Add(files, dir, "logs", "workdir", "login", "tools");  // tools: what tandem downloaded
            folders.Add(dir);
            if (files.Count > before)
                what.AppendLine("  • activity and crash logs, and your Claude login if you logged in");
        }
        IntPtr credential;
        bool hasKey = CredRead(keyTarget, 1, 0, out credential);
        if (hasKey)
        {
            CredFree(credential);
            what.AppendLine("  • your saved Anthropic API key");
        }
        if (files.Count == 0 && !hasKey)
            return 0;
        if (ask && MessageBox.Show(
                "tandem was removed. These personal items are still on this computer:\n\n" + what +
                "\nDelete them too? Another copy of tandem on this computer would lose them as well. " +
                "A login is deleted from this computer only.", "Remove tandem", MessageBoxButtons.YesNo,
                MessageBoxIcon.Question, MessageBoxDefaultButton.Button2,
                (MessageBoxOptions)0x40000) != DialogResult.Yes)  // topmost
            return 0;

        var problems = new StringBuilder();
        // The key first: nothing may get in its way.
        if (hasKey && !CredDelete(keyTarget, 1, 0))
            problems.AppendLine("The API key could not be deleted. Remove it in Windows Credential Manager.");
        foreach (string file in files)
            try
            {
                if (Directory.Exists(file))
                    Directory.Delete(file, true);
                else
                    File.Delete(file);
            }
            catch (IOException) { problems.AppendLine("Could not delete " + file); }
            catch (UnauthorizedAccessException) { problems.AppendLine("Could not delete " + file); }
        foreach (string folder in folders)
            try
            {
                if (Directory.Exists(folder) && Directory.GetFileSystemEntries(folder).Length == 0)
                    Directory.Delete(folder);
            }
            catch (IOException) { }
            catch (UnauthorizedAccessException) { }
        if (problems.Length == 0)
            return 0;
        if (ask)
            MessageBox.Show(problems.ToString(), "Remove tandem");
        return 1;
    }

    private static void Add(List<string> to, string dir, params string[] patterns)
    {
        if (!Directory.Exists(dir))
            return;
        foreach (string entry in Directory.GetFileSystemEntries(dir))
            foreach (string pattern in patterns)
                if (Matches(Path.GetFileName(entry), pattern) && !to.Contains(entry))
                    to.Add(entry);
    }

    private static bool Matches(string name, string pattern)
    {
        int star = pattern.IndexOf('*');
        if (star < 0)
            return string.Equals(name, pattern, StringComparison.OrdinalIgnoreCase);
        return name.Length >= pattern.Length - 1 &&
               name.StartsWith(pattern.Substring(0, star), StringComparison.OrdinalIgnoreCase) &&
               name.EndsWith(pattern.Substring(star + 1), StringComparison.OrdinalIgnoreCase);
    }
}
