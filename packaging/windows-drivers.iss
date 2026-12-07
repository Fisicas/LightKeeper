#ifndef DriverDir
  #error Pass the verified driver directory as DriverDir.
#endif

[Setup]
AppName=LightKeeper USB Drivers
AppVersion=1.0
CreateAppDir=no
Uninstallable=no
PrivilegesRequired=admin
ArchitecturesAllowed=x64os
ArchitecturesInstallIn64BitMode=x64os
MinVersion=10.0.14393
OutputBaseFilename=LightKeeper-USB-Drivers
SetupIconFile=..\LightKeeper.ico
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern

[Files]
Source: "{#DriverDir}\*.inf"; DestDir: "{tmp}\drivers"; Flags: ignoreversion deleteafterinstall
Source: "{#DriverDir}\*.cat"; DestDir: "{tmp}\drivers"; Flags: ignoreversion deleteafterinstall
Source: "{#DriverDir}\amd64\*.dll"; DestDir: "{tmp}\drivers\amd64"; Flags: ignoreversion deleteafterinstall

[Code]
var
  DriverResult: Integer;
  DriverNeedsRestart: Boolean;

procedure StageDriver(InfName, DeviceName: String);
var
  ExitCode: Integer;
begin
  if not Exec(ExpandConstant('{sys}\pnputil.exe'),
      '/add-driver "' + ExpandConstant('{tmp}\drivers\') + InfName + '" /install',
      '', SW_HIDE, ewWaitUntilTerminated, ExitCode) then begin
    Log('Could not start Windows PnPUtil: ' + SysErrorMessage(ExitCode));
    DriverResult := 1;
  end else if ExitCode = 3010 then
    DriverNeedsRestart := True
  else if ExitCode <> 0 then begin
    Log(DeviceName + ' driver returned ' + IntToStr(ExitCode));
    DriverResult := 1;
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep <> ssPostInstall then
    Exit;
  StageDriver('OOI_Maya2000Pro.inf', 'Maya2000Pro');
  StageDriver('OOI_USB650.inf', 'USB650');
  if DriverResult <> 0 then
    SuppressibleMsgBox('Windows could not add one or both spectrometer drivers. See the setup log and retry USB driver setup when LightKeeper is idle.', mbError, MB_OK, IDOK);
end;

function NeedRestart: Boolean;
begin
  Result := DriverNeedsRestart;
end;

function GetCustomSetupExitCode: Integer;
begin
  Result := DriverResult;
end;
