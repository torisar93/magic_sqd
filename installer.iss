; Инсталлятор Magic SQD (Inno Setup).
; Собирает установщик из уже готовой onedir-сборки в dist\magic_sqd
; (см. magic_sqd.spec) - сначала pyinstaller magic_sqd.spec, потом этот скрипт.
;
; Ставим БЕЗ прав администратора в {localappdata}\Programs — приложение само
; пишет рядом с exe (startup.log, crash.log, докачанный контент cars/apk через
; content_sync.py), поэтому Program Files (только с admin) сюда не подходит.

#define MyAppName "Magic SQD"
#define MyAppVersion "1.1.29"
#define MyAppPublisher "Magic SQD"
#define MyAppExeName "magic_sqd.exe"

[Setup]
AppId={{A89547EA-79F1-4C17-91BE-4E9DD9EFE223}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
; Только «для текущего пользователя», БЕЗ выбора в мастере: диалог позволял
; поставить «для всех пользователей» в Program Files, а там у обычной учётной
; записи нет прав на запись — программа не могла ни докачать контент, ни
; сохранить client_id, ни обновить инструкции (реальные логи: 17 записей от
; 9 разных пользователей за 4 дня, WinError 5). Без OverridesAllowed ключ
; /ALLUSERS и диалог выбора режима недоступны.
PrivilegesRequired=lowest
OutputDir=installer_output
OutputBaseFilename=MagicSQD_Setup_{#MyAppVersion}
SetupIconFile=assets\icon.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ArchitecturesInstallIn64BitMode=x64compatible
; Подстраховка для автообновления (см. app/web/api/update_api.py): наш
; процесс сам закрывается перед тем, как спавнить этот инсталлятор, но если
; вдруг не успеет — Restart Manager сам закроет magic_sqd.exe, держащий
; файлы, вместо ошибки "файл занят другим процессом". В /VERYSILENT диалог
; закрытия приложений не показывается, закрывает молча.
; force: в тихом автообновлении закрыть принудительно всё, что держит файлы программы. С «yes» Restart Manager
; только просил закрыться, а программа без окна (после окна она ещё останавливает adb и досылает журнал) не
; закрывалась: [InstallDelete] стирал незанятое, копирование спотыкалось о занятое, /SUPPRESSMSGBOXES отвечал
; «Прервать» — и программа больше не запускалась («Cannot find win-arm64», Honor на Windows 11, 30.09). *.pyd —
; модули Python из _internal, их тоже держит запущенная программа.
CloseApplications=force
CloseApplicationsFilter=*.exe,*.dll,*.pyd,*.chm
RestartApplications=no
; Журнал установки — всегда (%TEMP%\Setup Log ГГГГ-ММ-ДД #NNN.txt): автообновление запускает установщик без /LOG,
; и когда 1.1.11 → 1.1.12 у владельца закончилось программой, которая не запускается («No module named
; 'collections.abc'», 19.10.2026), понять, на каком файле оборвалось, было не из чего.
SetupLogging=yes

; Английская версия (с 1.1.4): язык установщика — по языку Windows (без вопроса), русский — первым.
ShowLanguageDialog=auto
LanguageDetectionMethod=uilanguage

[Languages]
Name: "russian"; MessagesFile: "compiler:Languages\Russian.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[CustomMessages]
russian.DesktopIcon=Создать значок на рабочем столе
english.DesktopIcon=Create a desktop shortcut
russian.AdditionalIcons=Дополнительные значки:
english.AdditionalIcons=Additional shortcuts:
russian.UninstallApp=Удалить {#MyAppName}
english.UninstallApp=Uninstall {#MyAppName}
russian.InstallingWebView2=Устанавливаю компонент WebView2 Runtime...
english.InstallingWebView2=Installing the WebView2 Runtime component...
russian.LaunchApp=Запустить {#MyAppName}
english.LaunchApp=Launch {#MyAppName}
russian.FilesInUse=Файлы {#MyAppName} заняты другой программой — обновление не начато, прежняя версия осталась. Закройте {#MyAppName} и запустите установку ещё раз.
english.FilesInUse={#MyAppName} files are in use by another program — the update has not started and the previous version is kept. Close {#MyAppName} and run the installer again.

[Tasks]
Name: "desktopicon"; Description: "{cm:DesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[InstallDelete]
; PyInstaller 6+ onedir кладёт ВЕСЬ код и app/web/frontend/ в _internal/
; рядом с exe (см. main_web.py: get_frontend_dir), а не прямо в {app} —
; [Files] ниже копирует/перезаписывает файлы поверх при каждой установке
; (в т.ч. при тихом автообновлении, см. app/web/api/update_api.py), но
; НИКОГДА не удаляет файлы, которых больше нет в новой версии (штатное
; поведение Inno Setup, не баг с нашей стороны). Реальный найденный случай:
; несколько переделок интерфейса подряд оставляли в _internal\app\web\
; frontend\ старые .js/.css от предыдущих версий на машине, обновлявшейся
; через автообновление год за годом — сломанный интерфейс ("Обновление
; снова сломало интерфейс, чистая установка в порядке" — на чистой
; установке этого мусора просто неоткуда взяться). Пользовательские данные
; (cars/, apk/, *.json конфиги, логи, admin_saved_login.json) лежат РЯДОМ
; с {app}\_internal, не внутри него (см. get_base_dir) — полностью убирать
; эту папку перед каждой установкой безопасно и не трогает их.
; С 1.1.13 _internal убирает не [InstallDelete], а [Code] (PrepareToInstall): папка ПЕРЕИМЕНОВЫВАЕТСЯ в
; _internal.old и удаляется только после удачной установки, а при сбое возвращается на место. [InstallDelete]
; стирал её сразу — и если копирование потом обрывалось (занятый файл, антивирус, место), откат Inno Setup
; стёртое не возвращал: программа не запускалась («Cannot find win-arm64» 30.09, «No module named
; 'collections.abc'» у владельца 19.10.2026 после 1.1.11 → 1.1.12).
; На случай машин, обновляющихся ещё с эпохи ДО PyInstaller 6 (плоская
; раскладка, без _internal\) — та же папка могла остаться прямо в {app}\app.
; Не мешает: если её нет, Inno Setup просто пропускает пункт без ошибки.
Type: filesandordirs; Name: "{app}\app"

[Files]
; server.json/submit.json/admin.json — ПЕРВЫМИ, раньше файлов программы: тихое обновление (update_api.py)
; бывает, что программу запускают раньше, чем установщик допишет всё, — новый exe со старым server.json
; (без app_build_secret) оставался без ключа закрытого каталога: всё 403, флешка — 0 файлов (лог №4505,
; ПК 1.1.1, 09.10.2026).
; Адрес своего сервера (cars/apk) и ключ для "Отправить на проверку" —
; чтобы конечному пользователю не пришлось создавать эти файлы руками
; (см. app/content_config.py, app/submit_config.py, server/README.md §7).
; Не в git — свои для боевого сервера, лежат рядом с installer.iss.
Source: "server.json"; DestDir: "{app}"; Flags: ignoreversion
Source: "submit.json"; DestDir: "{app}"; Flags: ignoreversion
; Адрес админ-API (см. app/admin_config.py) — раньше шёл только в отдельной
; admin-сборке (admin_installer.iss, убрана), теперь один и тот же exe для
; всех: функции администратора по умолчанию скрыты (см. app/web/bridge.py:
; WebApi.__init__), включаются либо тихим автовходом сохранёнными логином/
; паролем, либо явной разблокировкой ("Настройки" → 10 тапов по версии →
; вход). Без этого файла раздел "О приложении" не найдёт, куда входить.
; Содержимое не секретное (просто адрес сервера), поэтому в общем
; установщике безопасно.
Source: "admin.json"; DestDir: "{app}"; Flags: ignoreversion

; apk/ (общая библиотека APK) и cars/*/files, cars/*/usb_files (payload
; конкретных моделей — прошивки и т.п.) сюда не идут: content_sync.py
; докачивает их с сервера сам — по кнопке "Скачать" и перед установкой
; модели соответственно (см. app/content_sync.py). Без этого инсталлятор
; весит гигабайты вместо пары десятков мегабайт.
; cars\_shared\*\* — отдельно от files/usb_files: подпапки внутри
; cars/_shared/ (например freetuga/, 444 МБ) — общие payload-наборы
; техника произвольного размера и с произвольным именем (см.
; StepSpec.usb_shared_folder), подтягиваются точечно перед конкретным
; USB-этапом (см. content_sync.py:sync_shared_folder), а НЕ ставятся
; заранее — поэтому в инсталлятор не идут, как и apk/files/usb_files выше.
; Сами *.py-хелперы (load_sibling.py и т.п.) лежат ПРЯМО в _shared/, а не
; в подпапке, поэтому не попадают под "_shared\*\*" (нужны stages.py
; каждой модели ВСЕГДА — их, в отличие от подпапок, ставим как обычно).
; "_shared\*" (один "*") исключил бы и их — проверено отдельно, не ставить
; обратно без такой же проверки.
Source: "dist\magic_sqd\*"; DestDir: "{app}"; Excludes: "apk,files,usb_files,__pycache__,_shared\*\*"; Flags: ignoreversion recursesubdirs createallsubdirs

; WebView2 Runtime Bootstrapper (официальный, ~2 МБ, качает подходящую под
; архитектуру машины Evergreen-версию рантайма с серверов Microsoft) — без
; него на части машин (Windows без встроенного/предустановленного WebView2,
; реальный случай — клиент техника с "чистой" Windows 10 без WebView2)
; главное окно открывается ПУСТЫМ БЕЛЫМ (сам pywebview/WinForms успешно
; создаёт окно, а вот встроенный Chromium-рендерер (msedgewebview2.exe) не
; запускается вовсе — ни один JS в этом окне не выполняется, поэтому и
; startup.log, и debug_all.log выглядят чисто, без единой ошибки). В
; tools/, а не во временную папку — сама программа тоже умеет предложить
; поставить WebView2 при следующем запуске (см. app/webview2_check.py,
; main_web.py:_ensure_webview2), если этот шаг установки почему-то не
; сработал (не было интернета и т.п.), и для этого ей нужна своя копия.
Source: "assets\MicrosoftEdgeWebview2Setup.exe"; DestDir: "{app}\tools"; Flags: ignoreversion
; Разрешает .NET Framework грузить Python.Runtime.dll, даже если папка программы перенесена/синхронизирована
; (Zone.Identifier / Favorites / OneDrive — краш 28.11: Failed to resolve Python.Runtime.Loader.Initialize).
Source: "assets\magic_sqd.exe.config"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{group}\{cm:UninstallApp}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[UninstallDelete]
; Удаляем ВСЮ папку {app} целиком, а не только то, что перечислено в
; [Files] (что Inno Setup убирает сам) — программа сама пишет рядом с exe
; докачанный контент (cars/apk) и служебные файлы во время работы, среди
; которых admin_saved_login.json (см. app/admin_config.py) — логин/пароль
; администратора в открытом виде. Раньше здесь был точечный список файлов/
; папок для удаления (cars, apk, debug_logs, *.log и т.п.) — он не поспевал
; за новыми файлами (тот же admin_saved_login.json туда не попал) и оставлял
; чувствительные данные на диске после удаления программы. Полное удаление
; папки не зависит от того, что именно программа туда положит в будущем.
Type: filesandordirs; Name: "{app}"

[Code]
// См. официальную документацию Microsoft (Detect if a WebView2 Runtime is
// already installed, learn.microsoft.com/microsoft-edge/webview2/concepts/
// distribution) — при per-machine или per-user установке WebView2 версия
// пишется в один из этих двух путей реестра (ключ "pv"); отсутствие ключа
// или значение "" / "0.0.0.0" значит рантайма нет. Проверяем оба варианта
// установки, не только HKLM, — на части машин техников не бывает прав
// администратора, и WebView2 мог встать как per-user.
function IsWebView2Installed(): Boolean;
var
  Version: String;
begin
  Result := False;
  if RegQueryStringValue(HKLM, 'SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}', 'pv', Version) then
    if (Version <> '') and (Version <> '0.0.0.0') then
      Result := True;
  if not Result then
    if RegQueryStringValue(HKCU, 'Software\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}', 'pv', Version) then
      if (Version <> '') and (Version <> '0.0.0.0') then
        Result := True;
end;

// Замена _internal без риска оставить программу без неё (см. [InstallDelete]): до установки папка
// переименовывается (переименовать папку нельзя, пока любой файл в ней открыт, — это и проверка «всё ли
// закрыто»), после удачной установки удаляется, при сбое — возвращается на место.
var
  InternalMoved: Boolean;     // _internal отложена в OldDir
  UpdateAttempted: Boolean;   // ставим поверх уже установленной программы
  InstallFinished: Boolean;   // файлы скопированы целиком
  OldDir: String;

function InternalDir(): String;
begin
  Result := ExpandConstant('{app}\_internal');
end;

// Закрыть всё, что запущено из папки программы (сама программа, её adb из tools\), — с /F, как taskkill.
// Только по пути: чужой adb (Android Studio и т.п.) не трогаем.
procedure KillAppProcesses();
var
  ResultCode: Integer;
  AppDir, Params: String;
begin
  AppDir := AddBackslash(ExpandConstant('{app}'));
  StringChangeEx(AppDir, '''', '''''', True);
  Params := '-NoProfile -NonInteractive -ExecutionPolicy Bypass -Command "' +
    'Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -and ' +
    '$_.ExecutablePath.StartsWith(''' + AppDir + ''', [StringComparison]::OrdinalIgnoreCase) } | ' +
    'ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"';
  Log('Закрываю процессы, запущенные из папки программы');
  if not Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'), Params, '', SW_HIDE,
              ewWaitUntilTerminated, ResultCode) then
    Log('PowerShell не запустился');
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  I: Integer;
begin
  Result := '';
  if not DirExists(InternalDir()) then
    Exit;  // чистая установка
  UpdateAttempted := True;
  OldDir := ExpandConstant('{app}\_internal.old');
  if DirExists(OldDir) then
    DelTree(OldDir, True, True, True);  // остаток прошлой неудачной попытки
  if DirExists(OldDir) then
    OldDir := OldDir + '-' + GetDateTimeString('yyyymmddhhnnss', #0, #0);
  for I := 1 to 8 do
  begin
    if RenameFile(InternalDir(), OldDir) then
    begin
      InternalMoved := True;
      Log('_internal отложена: ' + OldDir);
      Exit;
    end;
    Log(Format('_internal занята, попытка %d', [I]));
    if I = 1 then
      KillAppProcesses();
    Sleep(1500);
  end;
  // Ничего не тронуто — прежняя версия на месте и запускается.
  Result := CustomMessage('FilesInUse');
  Log(Result);
end;

// Остатки прошлых неудачных попыток (_internal.old-…, _internal.failed-…) — после удачной установки они не нужны.
// Маска Windows «_internal.*» совпадает и с самой _internal (пустое расширение) — поэтому имя проверяется явно:
// без этой проверки уборка стирала только что установленную папку (поймано проверкой в ВМ 19.10.2026).
procedure CleanupLeftovers();
var
  FindRec: TFindRec;
  Name: String;
begin
  if FindFirst(ExpandConstant('{app}\_internal.*'), FindRec) then
  begin
    try
      repeat
        Name := LowerCase(FindRec.Name);
        if (FindRec.Attributes and FILE_ATTRIBUTE_DIRECTORY <> 0) and
           ((Pos('_internal.old', Name) = 1) or (Pos('_internal.failed', Name) = 1)) then
          DelTree(ExpandConstant('{app}\') + FindRec.Name, True, True, True);
      until not FindNext(FindRec);
    finally
      FindClose(FindRec);
    end;
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
  begin
    InstallFinished := True;
    if InternalMoved then
      if not DelTree(OldDir, True, True, True) then
        Log('Прежняя _internal удалилась не целиком: ' + OldDir);
    CleanupLeftovers();
  end;
end;

procedure DeinitializeSetup();
var
  ResultCode, I: Integer;
begin
  if not UpdateAttempted then
    Exit;
  if InstallFinished then
    Exit;
  if InternalMoved then
  begin
    Log('Установка не закончилась — возвращаю прежнюю _internal');
    // Недописанная новая _internal: удалить (файл может быть ещё занят антивирусом — несколько попыток), не
    // удаляется — отложить в сторону, чтобы прежняя встала на своё место.
    for I := 1 to 5 do
      if DirExists(InternalDir()) then
      begin
        DelTree(InternalDir(), True, True, True);
        if DirExists(InternalDir()) then
          Sleep(1000);
      end;
    if DirExists(InternalDir()) then
      RenameFile(InternalDir(), InternalDir() + '.failed-' + GetDateTimeString('yyyymmddhhnnss', #0, #0));
    if RenameFile(OldDir, InternalDir()) then
      Log('Прежняя _internal возвращена')
    else
      Log('Вернуть прежнюю _internal не удалось: ' + OldDir);
  end;
  // Тихое автообновление не получилось: программу закрыли ради него — запустить прежнюю версию, чтобы техник не
  // остался без программы (откроет окно обновления — можно повторить или скачать установщик вручную).
  if WizardSilent then
    if DirExists(InternalDir()) then
      if FileExists(ExpandConstant('{app}\{#MyAppExeName}')) then
        Exec(ExpandConstant('{app}\{#MyAppExeName}'), '', '', SW_SHOWNORMAL, ewNoWait, ResultCode);
end;

[Run]
; Молча ставит WebView2 Runtime, если его ещё нет (см. IsWebView2Installed
; выше и комментарий у Source: MicrosoftEdgeWebview2Setup.exe) — САМЫЙ
; первый Run, до запуска самой программы: без рантайма она всё равно
; откроется пустым белым окном. /silent /install — официальный ключ
; бутстраппера (см. документацию Microsoft), сам решает per-machine или
; per-user исходя из прав, с которыми запущен инсталлятор.
Filename: "{app}\tools\MicrosoftEdgeWebview2Setup.exe"; Parameters: "/silent /install"; StatusMsg: "{cm:InstallingWebView2}"; Check: not IsWebView2Installed; Flags: waituntilterminated

; БЕЗ skipifsilent (в отличие от admin_installer.iss/installer_debug.iss) —
; автообновление (app/web/api/update_api.py) ставит /VERYSILENT именно
; затем, чтобы программа сама перезапустилась после тихой установки; это
; сейчас единственный сценарий силент-установки в проекте.
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchApp}"; Flags: nowait postinstall
