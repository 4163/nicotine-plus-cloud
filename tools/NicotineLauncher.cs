// SPDX-FileCopyrightText: 2026 Nicotine+ Contributors
// SPDX-License-Identifier: GPL-3.0-or-later

using System;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using Microsoft.Win32.SafeHandles;

class NicotineLauncher
{
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool AttachConsole(int dwProcessId);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern IntPtr GetStdHandle(int nStdHandle);

    const int ATTACH_PARENT_PROCESS = -1;
    const int STD_OUTPUT_HANDLE = -11;
    const int STD_ERROR_HANDLE = -12;

    static int Main(string[] args)
    {
        if (AttachConsole(ATTACH_PARENT_PROCESS))
        {
            IntPtr stdOut = GetStdHandle(STD_OUTPUT_HANDLE);
            if (stdOut != IntPtr.Zero)
            {
                var outStream = new FileStream(new SafeFileHandle(stdOut, false), FileAccess.Write);
                Console.SetOut(new StreamWriter(outStream, Encoding.Default) { AutoFlush = true });
            }
            IntPtr stdErr = GetStdHandle(STD_ERROR_HANDLE);
            if (stdErr != IntPtr.Zero)
            {
                var errStream = new FileStream(new SafeFileHandle(stdErr, false), FileAccess.Write);
                Console.SetError(new StreamWriter(errStream, Encoding.Default) { AutoFlush = true });
            }
        }

        string rootDir = AppDomain.CurrentDomain.BaseDirectory.TrimEnd('\\');
        string msysRoot = @"C:\tools\msys64";

        string envMsys = Environment.GetEnvironmentVariable("MSYS2_ROOT");
        if (!string.IsNullOrEmpty(envMsys) && Directory.Exists(envMsys))
        {
            msysRoot = envMsys;
        }

        string pythonExe = Path.Combine(msysRoot, @"ucrt64\bin\python3.exe");
        string pythonwExe = Path.Combine(msysRoot, @"ucrt64\bin\pythonw.exe");

        if (!File.Exists(pythonExe))
        {
            Console.WriteLine("Error: MSYS2 UCRT64 Python was not found at " + pythonExe);
            return 1;
        }

        string nicotineScript = Path.Combine(rootDir, "nicotine");
        if (!File.Exists(nicotineScript))
        {
            Console.WriteLine("Error: nicotine script was not found at " + nicotineScript);
            return 1;
        }

        bool isConsole = false;
        foreach (string arg in args)
        {
            if (arg == "-h" || arg == "--help" || arg == "-v" || arg == "--version" || arg == "-n" || arg == "--headless" || arg == "-r" || arg == "--rescan")
            {
                isConsole = true;
                break;
            }
        }

        string exeToRun = isConsole ? pythonExe : (File.Exists(pythonwExe) ? pythonwExe : pythonExe);

        ProcessStartInfo psi = new ProcessStartInfo();
        psi.FileName = exeToRun;
        psi.WorkingDirectory = rootDir;
        psi.UseShellExecute = false;

        if (isConsole)
        {
            psi.RedirectStandardOutput = true;
            psi.RedirectStandardError = true;
        }

        // Configure MSYS2 PATH and UTF-8
        string existingPath = Environment.GetEnvironmentVariable("PATH") ?? "";
        string msysBin = Path.Combine(msysRoot, @"ucrt64\bin");
        string msysUsr = Path.Combine(msysRoot, @"usr\bin");
        psi.EnvironmentVariables["PATH"] = msysBin + ";" + msysUsr + ";" + existingPath;
        psi.EnvironmentVariables["PYTHONUTF8"] = "1";

        // Construct argument string
        StringBuilder sb = new StringBuilder();
        sb.Append("\"").Append(nicotineScript).Append("\"");
        foreach (string arg in args)
        {
            sb.Append(" ");
            if (arg.Contains(" ") || arg.Contains("\""))
            {
                sb.Append("\"").Append(arg.Replace("\"", "\\\"")).Append("\"");
            }
            else
            {
                sb.Append(arg);
            }
        }

        psi.Arguments = sb.ToString();

        try
        {
            Process proc = Process.Start(psi);
            if (isConsole && proc != null)
            {
                proc.OutputDataReceived += (s, e) => { if (e.Data != null) Console.WriteLine(e.Data); };
                proc.ErrorDataReceived += (s, e) => { if (e.Data != null) Console.Error.WriteLine(e.Data); };
                proc.BeginOutputReadLine();
                proc.BeginErrorReadLine();
                proc.WaitForExit();
                return proc.ExitCode;
            }
            return 0;
        }
        catch (Exception ex)
        {
            Console.WriteLine("Failed to launch Nicotine+: " + ex.Message);
            return 1;
        }
    }
}
