; Inno Setup script - builds ShellStudio-Setup.exe from the PyInstaller folder (dist\ShellStudio)
#define AppName "Shell Studio"
#ifndef AppVersion
  #define AppVersion "1.1.0"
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
ChangesAssociations=yes

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Shortcuts:"

[Files]
Source: "dist\ShellStudio\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion
Source: "samples\*"; DestDir: "{app}\samples"; Flags: recursesubdirs ignoreversion

[Registry]
; double-clicking a .shellproj project file opens it in Shell Studio
Root: HKA; Subkey: "Software\Classes\.shellproj"; ValueType: string; ValueName: ""; ValueData: "ShellStudio.Project"; Flags: uninsdeletevalue
Root: HKA; Subkey: "Software\Classes\ShellStudio.Project"; ValueType: string; ValueName: ""; ValueData: "Shell Studio project"; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\ShellStudio.Project\DefaultIcon"; ValueType: string; ValueName: ""; ValueData: "{app}\ShellStudio.exe,0"
Root: HKA; Subkey: "Software\Classes\ShellStudio.Project\shell\open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\ShellStudio.exe"" ""%1"""

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\ShellStudio.exe"
Name: "{group}\Uninstall {#AppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\ShellStudio.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\ShellStudio.exe"; Description: "Open Shell Studio (it will offer to connect your AI apps)"; Flags: nowait postinstall skipifsilent
