#ifndef BundleDir
  #error Pass the frozen application directory as BundleDir.
#endif
#ifndef VCRedist
  #error Pass the verified Visual C++ redistributable as VCRedist.
#endif
#define AppExe "LightKeeper.exe"
#define AppVersion GetStringFileInfo(BundleDir + "\" + AppExe, "ProductVersion")
#if AppVersion == ""
  #error Build the application folder first.
#endif

[Setup]
AppId={{08A058BD-B849-4539-AEB6-7057B8DEA12F}
AppName=LightKeeper
AppVersion={#AppVersion}
VersionInfoVersion={#GetVersionNumbersString(BundleDir + "\" + AppExe)}
VersionInfoProductName=LightKeeper
VersionInfoDescription=LightKeeper installer
DefaultDirName={localappdata}\Programs\LightKeeper
DefaultGroupName=LightKeeper
DisableDirPage=yes
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64os
ArchitecturesInstallIn64BitMode=x64os
MinVersion=10.0.14393
OutputBaseFilename=LightKeeper-{#AppVersion}-Windows-x64-Setup
SetupIconFile=..\LightKeeper.ico
UninstallDisplayIcon={app}\{#AppExe}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
CloseApplications=no

[Tasks]
Name: "drivers"; Description: "Install USB drivers for the Maya2000Pro and USB650 if missing"
Name: "desktopicon"; Description: "Create a desktop shortcut"; Flags: unchecked

[Files]
Source: "{#BundleDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "{#VCRedist}"; DestName: "VC_redist.x64.exe"; Flags: dontcopy
Source: "{#BundleDir}\LightKeeper-USB-Drivers.exe"; DestName: "USB-Drivers-Setup.exe"; Flags: dontcopy

[Icons]
Name: "{autoprograms}\LightKeeper"; Filename: "{app}\{#AppExe}"; AppUserModelID: "LightKeeper.Window"
Name: "{autodesktop}\LightKeeper"; Filename: "{app}\{#AppExe}"; AppUserModelID: "LightKeeper.Window"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExe}"; Description: "Start LightKeeper"; Flags: nowait postinstall skipifsilent

[Code]
const
  VCRuntimeKey = 'SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\x64';

var
  UsbRestart: Boolean;

function HasRegisteredRuns(Home: String): Boolean;
var
  Match: TFindRec;
begin
  Result := FindFirst(Home + '\open_runs\*.json', Match);
  if Result then
    FindClose(Match);
end;

function InitializeSetup: Boolean;
var
  AppHome: String;
begin
  AppHome := GetEnv('LIGHTKEEPER_HOME');
  Result := not HasRegisteredRuns(ExpandConstant('{localappdata}\LightKeeper'));
  if (AppHome <> '') and HasRegisteredRuns(AppHome) then
    Result := False;
  if not Result then
    SuppressibleMsgBox('Finish the current LightKeeper runs before installing a new version.', mbError, MB_OK, IDOK);
end;

function ReadVCRuntime(Key: Integer): Boolean;
var
  Installed, Major, Minor, Build, Revision: Cardinal;
begin
  Result :=
    RegQueryDWordValue(Key, VCRuntimeKey, 'Installed', Installed) and (Installed = 1) and
    RegQueryDWordValue(Key, VCRuntimeKey, 'Major', Major) and
    RegQueryDWordValue(Key, VCRuntimeKey, 'Minor', Minor) and
    RegQueryDWordValue(Key, VCRuntimeKey, 'Bld', Build) and
    RegQueryDWordValue(Key, VCRuntimeKey, 'Rbld', Revision) and
    (ComparePackedVersion(PackVersionComponents(Major, Minor, Build, Revision),
       PackVersionComponents(14, 52, 37029, 0)) >= 0);
end;

function HasVCRuntime: Boolean;
begin
  Result := (ReadVCRuntime(HKLM64) or ReadVCRuntime(HKLM32)) and
            FileExists(ExpandConstant('{sys}\msvcp140.dll')) and
            FileExists(ExpandConstant('{sys}\vcruntime140_1.dll'));
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ExitCode: Integer;
begin
  Result := '';
  if HasVCRuntime then
    Exit;
  ExtractTemporaryFile('VC_redist.x64.exe');
  if not ShellExec('runas', ExpandConstant('{tmp}\VC_redist.x64.exe'), '/install /passive /norestart',
      '', SW_SHOWNORMAL, ewWaitUntilTerminated, ExitCode) then
    Result := 'Could not start Microsoft Visual C++ Runtime setup. ' + SysErrorMessage(ExitCode)
  else if (ExitCode = 3010) or (ExitCode = 1641) then begin
    NeedsRestart := True;
    Result := 'Restart Windows and rerun LightKeeper Setup to finish installation.'
  end else if not HasVCRuntime then
    Result := 'The required Microsoft Visual C++ x64 runtime is unavailable. Setup exit code ' +
      IntToStr(ExitCode) + '.';
end;

function HasDriverInStore(InfName: String): Boolean;
var
  Match: TFindRec;
begin
  Result := FindFirst(ExpandConstant('{sys}\DriverStore\FileRepository\') + InfName + '_amd64_*', Match);
  if Result then
    FindClose(Match);
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  ExitCode: Integer;
begin
  if (CurStep <> ssPostInstall) or not WizardIsTaskSelected('drivers') then
    Exit;
  if HasDriverInStore('ooi_maya2000pro.inf') and HasDriverInStore('ooi_usb650.inf') then
    Exit;
  ExtractTemporaryFile('USB-Drivers-Setup.exe');
  if ShellExec('runas', ExpandConstant('{tmp}\USB-Drivers-Setup.exe'),
      '/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /RESTARTEXITCODE=3010 /LOG',
      '', SW_SHOWNORMAL, ewWaitUntilTerminated, ExitCode) then begin
    if ExitCode = 3010 then
      UsbRestart := True
    else if ExitCode <> 0 then
      SuppressibleMsgBox('USB driver setup returned ' + IntToStr(ExitCode) +
        '. You can retry from LightKeeper after installation.', mbError, MB_OK, IDOK);
  end else
    SuppressibleMsgBox('USB driver setup could not start. ' + SysErrorMessage(ExitCode) +
      ' You can retry from LightKeeper after installation.', mbError, MB_OK, IDOK);
end;

function NeedRestart: Boolean;
begin
  Result := UsbRestart;
end;
