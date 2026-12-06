; Inno Setup script - builds ShellStudio-Setup.exe from the PyInstaller folder (dist\ShellStudio)
#define AppName "Shell Studio"
#ifndef AppVersion
  #define AppVersion "1.0.0"
#endif

[Setup]
AppId={{6B0E8F2C-5D7A-4C1E-9B3A-51E1A0C5D7F4}
AppName={#AppName}
AppVersion={#AppVersion}
AppPublisher=LibertyPrime27
AppPublisherURL=https://github.com/LibertyPrime27/shell-studio
DefaultDirName={localappdata}\Programs\ShellStudio
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=dist
OutputBaseFilename=ShellStudio-Setup
SetupIconFile=studio\icon.ico
UninstallDisplayIcon={app}\ShellStudio.exe
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesInstallIn64BitMode=x64compatible

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Shortcuts:"

[Files]
Source: "dist\ShellStudio\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion
Source: "samples\*"; DestDir: "{app}\samples"; Flags: recursesubdirs ignoreversion

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\ShellStudio.exe"
Name: "{group}\Uninstall {#AppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\ShellStudio.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\ShellStudio.exe"; Description: "Open Shell Studio (it will offer to connect your AI apps)"; Flags: nowait postinstall skipifsilent
