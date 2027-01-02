using System;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Windows.Forms;
using Windows.Management.Deployment;

// The same executable runs under package identity and as an ordinary file.
static class Probe
{
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode)]
    static extern int GetCurrentPackageFullName(ref int length, StringBuilder name);

    static int Register(string url)
    {
        var manager = new PackageManager();
        var result = manager.AddPackageByAppInstallerFileAsync(
            new Uri(url), AddPackageByAppInstallerOptions.None, null).AsTask().GetAwaiter().GetResult();
        if (result.ExtendedErrorCode != null) throw result.ExtendedErrorCode;
        return 0;
    }

    [STAThread]
    static int Main(string[] args)
    {
        try
        {
            if (args.Length == 2 && args[0] == "register") return Register(args[1]);
            var local = Environment.GetEnvironmentVariable("LOCALAPPDATA");
            var directory = Path.Combine(local, "ConversationAnalytics.Servicing");
            var lease = Path.Combine(directory, "runner.lease");
            var shared = Path.Combine(local, "OnlyFans Conversational Analytics");
            var control = Path.Combine(shared, "runner.control");
            var name = new StringBuilder(512);
            int length = name.Capacity;
            int code = GetCurrentPackageFullName(ref length, name);
            if (args.Length == 1 && args[0] == "outside")
            {
                if (code != 15700 || File.ReadAllText(control).Length == 0) return 2;
                try { File.ReadAllText(lease); return 3; }
                catch (FileNotFoundException) { return 1; }
                catch (DirectoryNotFoundException) { return 1; }
            }
            if (code != 0 || !name.ToString().StartsWith("OFCA.Qualification.Direct_")) return 4;
            using (var window = new Form { Text = "MSIX runner probe" })
            {
                window.Shown += delegate {
                    Directory.CreateDirectory(directory);
                    Directory.CreateDirectory(shared);
                    File.WriteAllText(lease, name.ToString());
                    if (File.ReadAllText(lease) != name.ToString()) throw new IOException();
                    File.WriteAllText(control, name.ToString());
                };
                Application.Run(window);
            }
            return 0;
        }
        catch (Exception ex)
        {
            Console.Error.WriteLine(ex.ToString());
            return 5;
        }
    }
}
