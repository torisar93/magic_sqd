// Ошибки на стороне техника (нет магнитолы, флешки, интернета, разрешения…) — окно «что сделать» вместо
// «отправьте лог разработчику» (владелец, 2026-09-24). Тексты — реальные строки из логов на сервере обеих
// платформ (номера логов рядом). Файлы общие: app/web/frontend/js/components/{user_errors,stage_run}.js —
// копии в android/app/src/main/assets/js/ сверяет tests/test_shared_frontend_copies.py.
"use strict";
const { read, assert, run } = require("./_util");

const CASES = [
  // ПК, adb (логи #734, #736, #786, #789, #557, #365, #156)
  ["Магнитола не подключена — установка не начиналась. Подключите её кабелем (или по Wi-Fi), проверьте отладку по USB и запустите этап заново. (adb: no devices/emulators found)", "no_device"],
  [String.raw`Команда завершилась с ошибкой (1): C:\Users\user\AppData\Local\Programs\Magic SQD\tools\adb.exe install -r C:\x\Everywhere_launcher2.39.apk adb.exe: no devices/emulators found`, "no_device"],
  ["adb: error: failed to get feature set: device 'R58N12ABCDE' not found", "no_device"],
  ["adb: error: failed to get feature set: device offline", "no_device"],
  ["Магнитола отключилась во время установки — дальше ничего не ставилось. (adb: device 'X' not found)", "link_lost"],
  ["Магнитола не разрешила отладку по USB — подтвердите запрос «Разрешить отладку» на её экране и запустите этап заново. (adb: device unauthorized)", "unauthorized"],
  // Android, ADB (логи #327, #698, #788, #585, #452, #325)
  ["ADB не подключён — сначала подключись к устройству", "no_device"],
  ["Устройство с ADB-интерфейсом не найдено среди подключённых по USB — проверь, что на магнитоле включена отладка по USB и это OTG-подключение.", "no_device"],
  ["Связь с магнитолой оборвалась во время установки «monguard_app.apk». Проверьте Wi-Fi или кабель, что магнитола не ушла в сон, и запустите этап заново. Техническая причина: Не удалось отправить OPEN для sync:", "link_lost"],
  ["'logcat -c': Не удалось отправить OPEN", "link_lost"],
  ["Магнитола перестала отвечать или связь с ней оборвалась (ADB: получено -1 из 24 байт заголовка).", "link_lost"],
  ["Пользователь отклонил разрешение на доступ к USB-устройству", "usb_permission"],
  // Android 1.1.21: комплект для флешки не скачан (логи №12893, №12896 — раньше 0 файлов и «успешно»)
  ["Комплект «stagelight_install» не скачан — нет связи с сервером. Подключите телефон к интернету (не к Wi-Fi магнитолы) и запустите этап ещё раз.", "no_internet"],
  ["Комплект «stagelight_install» скачался не весь — не хватает файлов: 3. Подключите телефон к интернету (не к Wi-Fi магнитолы) и запустите этап ещё раз.", "no_internet"],
  ["Нечего записывать на флешку — файлы этапа не скачаны. Подключите телефон к интернету (не к Wi-Fi магнитолы) и запустите этап ещё раз.", "no_internet"],
  ["Не удалось подключиться по TCP к 192.168.43.1:5555: ConnectException: failed to connect to /192.168.43.1 (port 5555) from /192.168.43.20 (port 41234) after 5000ms: isConnected failed: EHOSTUNREACH (No route to host)", "wifi_unreachable"],
  ["Ошибка установки: Не удалось подключиться по telnet к [fe80::1:2:3%en0]:23: [Errno 61] Connection refused", "wifi_unreachable"],
  ["Ошибка установки: Не удалось подключиться к 192.168.1.1:5555", "wifi_unreachable"],
  // Android: VPN не дал привязать соединение к Wi-Fi магнитолы (логи #880, #887)
  ["Не удалось подключиться по TCP к 192.168.196.29:5555: SocketException: Binding socket to network 193 failed: EPERM (Operation not permitted)", "wifi_vpn_blocked"],
  // Флешка (логи #781, #783, #749, #750, #767, #671, #289, #105)
  ["Флешка не найдена (нет USB mass storage устройств) — проверь OTG-подключение.", "flash_not_found"],
  ["Флешка не подключена — сначала подключись к ней", "flash_not_found"],
  ["Подключите флешку и выберите её в списке.", "flash_not_found"],
  ["Выберите флешку в списке накопителей.", "flash_not_selected"],
  ["Пользователь отклонил разрешение на доступ к флешке", "usb_permission"],
  ["Не удалось записать svlog.flag: флешка перестала отвечать. Выньте и снова вставьте флешку (и OTG-переходник) и повторите запись; если не помогло — отформатируйте флешку", "flash_io"],
  ["Ошибка записи: IOException: MAX_RECOVERY_ATTEMPTS Exceeded while trying to transfer command to device, please reattach device and try again", "flash_io"],
  ["Флешка перестала отвечать при подключении (could not claim interface!)", "flash_io"],
  ["Не удалось прочитать флешку (Index 8 out of bounds for length 8)", "flash_unreadable"],
  // Android: испорченная таблица FAT — libaums падал по памяти (логи №3807, №3833); «Форматировать» не поможет
  ["Флешка: не удалось подключиться — Флешка повреждена: её файловая система испорчена (таблица FAT), программа не может ни прочитать её, ни отформатировать. Отформатируйте флешку на компьютере в FAT32 или возьмите другую.", "flash_corrupted"],
  // ПК: FAT32 на флешке 58,6 ГБ (логи №2943, №3000, №3012)
  [String.raw`Флешка: запись не удалась — файлы этапа и выбранные приложения: Ошибка: Не удалось отформатировать H:\: Format-Volume : Size Not Supported`, "fat32_too_big"],
  ["Ошибка: Windows форматирует в FAT32 только флешки до 32 ГБ, а H: — 58.6 ГБ.", "fat32_too_big"],
  ["Не удалось записать magic_sqd.apk: сбой файловой системы флешки — отформатируйте флешку («Параметры флешки» → «Форматировать флешку») и запишите файлы заново.", "flash_unreadable"],
  // Способ «в системную папку» (BAIC U5 Plus) — про память магнитолы, не про флешку
  ["«HUR_7.2.1.apk» не установлено: на системном разделе магнитолы не хватает места для «HUR_7.2.1.apk»: нужно 58 МБ, свободно 12 МБ", "system_no_space"],
  ["«Yandex.apk» не установлено: не удалось записать в системный раздел «Yandex.apk»: adb: error: failed to copy 'x' to '/system/app/ru.yandex/ru.yandex.apk': remote couldn't create file: Read-only file system", "system_read_only"],
  ["«DuduAutoUi.apk» не установлено: системный раздел не открылся на запись (adb remount: remount of /system failed: Permission denied remount failed)", "system_read_only"],
  ["«DuduAutoUi.apk» не установлено: магнитола не дала права root (adb root: adbd cannot run as root in production builds)", "system_read_only"],
  ["Ошибка: [Errno 28] No space left on device: 'E:\\\\update.zip'", "no_space"],
  // Место кончилось на МАГНИТОЛЕ при установке по ADB — не «На флешке не хватает места» (ПК 1.1.24, №15840)
  ["adb: failed to install C:\\Users\\x\\Desktop\\a.apk: Failure [INSTALL_FAILED_INSUFFICIENT_STORAGE]", "unit_no_space"],
  ["adb: error: failed to copy 'a.apk' to '/data/local/tmp/desaysv-install-target.apk': remote write failed: No space left on device", "unit_no_space"],
  // ПК: место кончилось на диске компьютера ещё до записи (лог №7407) — не «на флешке»
  ["На диске компьютера (C:, свободно 0,0 МБ) не хватает места для файлов программы — она скачивает их к себе, а потом пишет на флешку. Запись на флешку не начиналась. ([Errno 28] No space left on device)", "pc_no_space"],
  ["Ошибка: [WinError 19] Носитель защищен от записи", "write_protected"],
  // QR ADB (логи #754, #766, #774, #675, #695)
  ["На флешке не найдена папка logs_*. Проверьте: файл svlog.flag был на флешке ДО того, как её вставили в магнитолу, и на экране появилась надпись «QNX OK».", "qr_no_logs"],
  ["В папке logs_20260924-0812 не найден файл bugreport-*.zip", "qr_no_bugreport"],
  ["Подозрительный размер файла bugreport-geely_g426-RQ3A.210805.001.A1-2026-09-26-16-02-52.zip: 0 байт", "qr_no_bugreport"],
  ["Не удалось открыть bugreport-x9h_a01g-2026-09-26.zip: File is not a zip file", "qr_no_bugreport"],
  // Android: сбой чтения недописанного отчёта (было голое «length=2; index=2», логи №1619, №5035, №5306).
  ["Отчёт bugreport-geely_fx11_j1-2026-10-12.zip на флешке повреждён или недописан — флешку вынули раньше, чем магнитола закончила запись.", "qr_no_bugreport"],
  ["Отчёт магнитолы на флешке повреждён или недописан — флешку вынули раньше, чем магнитола закончила запись.", "qr_no_bugreport"],
  ["Отчёт bugreport-x9h.zip на флешке повреждён или недописан (Error -3 while decompressing data: invalid block type)", "qr_no_bugreport"],
  ["Отчёт bugreport-zip на флешке повреждён или недописан (Bad magic number for central directory)", "qr_no_bugreport"],
  ["Подозрительный размер файла bugreport-x9h.zip: 314572800 байт", null],
  // Выбор и скачивание (логи #640, #788, #378, #631, #570)
  // Адрес прошлой магнитолы (логи #1226, #1339)
  ["ADB: не удалось подключиться — Не удалось подключиться по TCP к 192.168.223.69:5555: SocketTimeoutException: failed to connect after 5000ms — адрес не из сети телефона: похоже, это магнитола из прошлой машины. Выберите магнитолу из найденных устройств.", "wifi_other_network"],
  ["Выбраны приложения с одним и тем же именем пакета (ru.kinopoisk): «Кинопоиск_7.50.3_+30%_v3.4_PBT.apk», «Кинопоиск_7.50.3_+30%_T3_v2.apk». Они заменяют друг друга и не могут стоять вместе (второе не установится из-за другой подписи). Оставьте что-то одно и запустите этап заново.", "duplicate_package"],
  ["Не удалось скачать: Яндекс_Браузер.apk, ЯМ.apk. Проверьте интернет (телефон не должен быть в Wi-Fi магнитолы без интернета) и повторите.", "no_internet"],
  ["Файл не скачан: /data/user/0/ru.magicsqd.mobile/files/cars/Geely/Monjaro/SE/files/pack/optional/monguard_app.apk", "no_internet"],
  ["TimeoutError: The read operation timed out", "no_internet"],  // №1829: сеть оборвалась посреди скачивания
  // Файлов нет в каталоге сервера — устаревший список модели (логи №8650–8660: было HTTP 404 и «Нет интернета»)
  ["Этих файлов нет на сервере: ginputbridge.apk, atlas_settings.apk. Модель изменили — выйдите из неё и откройте заново (или перезапустите программу), список приложений обновится.", "file_not_on_server"],
  ["Не скачаны приложения: GLauncher.Link.1.1.apk — без них установка невозможна. Проверьте интернет (компьютер не должен быть подключён к Wi-Fi магнитолы без интернета) и запустите установку заново.", "no_internet"],
  ["На магнитоле уже установлена версия «Yandex.apk» новее (или такая же), чем в этой сборке — Android не позволяет тихо откатить версию назад.", "version_conflict"],
  // Запрет установки не снят: Haval M6 до 04.2026 без этапа «Разблокировка установки приложений» (№26193, ПК и Android)
  ["Не удалось установить BackButton.apk ни одним из способов (adb install / pm install / pm install -S / localinstall.apk):\nadb push + pm install: Failure [INSTALL_FAILED_INVALID_APK: INSTALL_FAILED_APK_NOT_ALLOWED_TO_INSTALL]", "install_not_allowed"],
  ["pm install: Failure [INSTALL_FAILED_INVALID_APK: INSTALL_FAILED_APK_NOT_ALLOWED_TO_INSTALL]", "install_not_allowed"],
  // Не ошибки техника — прежнее окно «отправьте разработчику» (логи #390, #299, #452, #718, #130)
  ["Ошибка установки: monji: session=1234 flags=0x116", null],
  ["3screen.apk: dex-хелпер не подтвердил успех (новых пакетов: нет): monji: session=1 flags=0x116", null],
  ["Неожиданная команда в ответе: 0x45534c43", null],
  ["Поля salt/password/sn не найдены ни в одном .txt внутри bugreport-zip", null],
  ["IOException: Item already exists!", null],
  ["Не удалось скачать файлы этапа: HTTP Error 404: Not Found", null],
  ["", null],
];

// Минимальный DOM: ровно то, что трогают stage_run.js и LabUI-заглушка.
function makeDocument() {
  class Node {
    constructor(tag) {
      this.tagName = String(tag).toUpperCase();
      this.children = []; this.parent = null; this.attrs = {}; this.dataset = {}; this._text = "";
      this.className = ""; this.style = {}; this.listeners = {}; this.disabled = false;
      const self = this;
      this.classList = {
        add: (...c) => { self.className = [...new Set([...self.className.split(" ").filter(Boolean), ...c])].join(" "); },
        remove: (...c) => { self.className = self.className.split(" ").filter((x) => x && !c.includes(x)).join(" "); },
        contains: (c) => self.className.split(" ").includes(c),
      };
    }
    set textContent(v) { this.children = []; this._text = String(v); }
    get textContent() { return this._text + this.children.map((c) => c.textContent).join(""); }
    append(...nodes) { nodes.forEach((node) => { if (node) { node.remove(); node.parent = this; this.children.push(node); } }); }
    appendChild(node) { this.append(node); return node; }
    replaceChildren(...nodes) { this.children.forEach((c) => { c.parent = null; }); this.children = []; this._text = ""; this.append(...nodes); }
    remove() { if (this.parent) { this.parent.children = this.parent.children.filter((c) => c !== this); this.parent = null; } }
    setAttribute(k, v) { this.attrs[k] = String(v); }
    getAttribute(k) { return this.attrs[k]; }
    addEventListener(kind, fn) { (this.listeners[kind] = this.listeners[kind] || []).push(fn); }
    focus() {}
    get isConnected() { return true; }
    all() { return this.children.flatMap((c) => [c, ...c.all()]); }
    querySelectorAll(selector) {
      if (selector.startsWith(":scope > .")) {
        const cls = selector.slice(":scope > .".length);
        return this.children.filter((c) => c.classList.contains(cls));
      }
      if (selector.startsWith(".") && !selector.includes(">") && !selector.includes(" ")) {
        return this.all().filter((c) => c.classList.contains(selector.slice(1)));
      }
      if (selector.startsWith("button")) return this.all().filter((c) => c.tagName === "BUTTON" && !c.disabled);
      return [];
    }
    querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  }
  const body = new Node("body");
  const listeners = {};
  return {
    body, activeElement: null,
    createElement: (tag) => new Node(tag),
    addEventListener: (kind, fn) => { (listeners[kind] = listeners[kind] || []).push(fn); },
    removeEventListener() {},
    querySelector: () => null,
  };
}

function load(android) {
  const document = makeDocument();
  const window = {
    LabUI: { busy: (host, title) => { const status = document.createElement("div"); host.append(status); return status; } },
  };
  if (android) window.AndroidBridge = { call: () => "{}" };
  const ctx = run(read("app/web/frontend/js/components/user_errors.js") + "\n" +
    read("app/web/frontend/js/components/stage_run.js"), { window, document, navigator: {}, setTimeout });
  return { window: ctx.window, document };
}

const texts = (node) => node.all().map((c) => c._text).filter(Boolean);
const find = (node, cls) => node.all().find((c) => c.classList.contains(cls));

module.exports = async function () {
  // 1) Распознавание — одинаковое на обеих платформах, отличаются только шаги.
  for (const android of [false, true]) {
    const { window } = load(android);
    for (const [message, expected] of CASES) {
      const rule = window.UserErrors.classify(message);
      const got = rule ? rule.id : null;
      assert(got === expected, `${android ? "Android" : "ПК"}: ${JSON.stringify(message.slice(0, 90))} → ${got}, ждали ${expected}`);
      if (rule) {
        assert(rule.title && rule.steps.length > 0, `у ${rule.id} есть заголовок и шаги`);
        assert(rule.keepMessage || rule.text, `у ${rule.id} есть пояснение`);
      }
    }
  }
  const pc = load(false).window.UserErrors.byId("no_device");
  const phone = load(true).window.UserErrors.byId("no_device");
  assert(pc.steps.some((s) => /Обновить/.test(s)) && !pc.steps.some((s) => /OTG/.test(s)), "ПК: шаги про «Обновить», без OTG");
  assert(phone.steps.some((s) => /OTG-переходник/.test(s)), "Android: шаги про OTG-переходник");
  // «Подключить» на Android, по USB есть устройство без ADB (UsbPicture.kt, разбор логов 04.11.2026): окно только по id,
  // сам текст «не найдено» по-прежнему ведёт к no_device.
  const noAdb = load(true).window.UserErrors.byId("usb_no_adb");
  assert(noAdb && noAdb.title === "По USB не видно ADB" && /флешк/.test(noAdb.steps[0]) && noAdb.steps.length === 3,
    "Android: окно usb_no_adb — сначала про флешку/переходник (06.11: все 5 случаев были не магнитола)");
  assert(CASES.every(([message]) => load(true).window.UserErrors.classify(message)?.id !== "usb_no_adb"), "usb_no_adb не ловит тексты сам");

  // 2) Итог этапа с ошибкой техника: окно «что сделать», без «отправьте разработчику» и кнопок лога.
  {
    const { window, document } = load(true);
    const reported = [];
    let retried = 0;
    window.StageRun.configure({ onUserError: (rule, message) => reported.push([rule.id, message]) });
    const runWin = window.StageRun.open({ title: "Установка приложений", retry: () => { retried++; } });
    runWin.finish({ success: false, message: "ADB не подключён — сначала подключись к устройству" });
    const view = find(document.body, "stage-run-result");
    assert(view.dataset.state === "user" && view.dataset.userError === "no_device", "окно ошибки техника: " + view.dataset.state);
    const all = texts(view);
    assert(all.includes("Магнитола не подключена"), "заголовок по-человечески: " + all.join(" | "));
    assert(all.includes("Что сделать") && all.some((t) => /OTG-переходник/.test(t)), "шаги видны");
    assert(!all.some((t) => /разработчику/.test(t)), "нет «отправьте лог разработчику»");
    const buttons = view.all().filter((c) => c.tagName === "BUTTON").map((b) => b._text);
    assert(!buttons.includes("Открыть лог") && buttons.includes("Повторить") && buttons.includes("Закрыть"), "кнопки: " + buttons);
    assert(all.includes("ADB не подключён — сначала подключись к устройству"), "исходный текст — в технических подробностях");
    assert(reported.length === 1 && reported[0][0] === "no_device", "платформа узнала, какое окно показано (строка в лог)");
    view.all().find((b) => b._text === "Повторить").onclick();
    await new Promise((r) => setTimeout(r, 5));
    assert(retried === 1, "«Повторить» запускает этап заново");
  }

  // 3) Обычная ошибка программы — прежнее окно с подсказкой и кнопками лога.
  {
    const { window, document } = load(false);
    const runWin = window.StageRun.open({ title: "Установка приложений" });
    runWin.finish({ success: false, message: "Ошибка установки: monji: session=1 flags=0x116" });
    const view = find(document.body, "stage-run-result");
    assert(view.dataset.state === "error", "обычная ошибка: " + view.dataset.state);
    assert(texts(view).some((t) => /отправьте разработчику/.test(t)), "подсказка про лог осталась");
    assert(view.all().some((c) => c._text === "Открыть лог"), "кнопка «Открыть лог» осталась");
  }

  // 4) Отдельное окно до запуска этапа: по id, поверх незавершённого этапа не открывается.
  {
    const { window, document } = load(false);
    const shown = window.StageRun.showUserError({ id: "no_device" });
    assert(shown && find(document.body, "stage-run-result").dataset.userError === "no_device", "окно «Магнитола не подключена» по id");
    shown.close();
    const running = window.StageRun.open({ title: "Идёт этап" });
    assert(window.StageRun.showUserError({ id: "no_device" }) === null, "идущий этап не закрываем чужим окном");
    assert(!running.finished, "идущий этап цел");
    assert(window.StageRun.showUserError({ message: "Ошибка установки: monji" }) === null, "не ошибка техника — окна нет");
  }

  // 5a) Очередь пройдена, но часть приложений пропущена (ПК runner.py / Android StageRunResult.Partial): не «Готово»,
  // а «Установлено не всё» с перечнем пропущенного целиком (лог #764: раньше Android останавливал очередь).
  {
    const { window, document } = load(true);
    const runWin = window.StageRun.open({ title: "Установка приложений" });
    const message = "Установка завершена, но не всё встало — пропущено: Settings.apk: pm install не вернул Success: " +
      "Failure [INSTALL_FAILED_CONFLICTING_PROVIDER: provider com.android.settings.files already used]. " +
      "Остальные приложения установлены.";
    runWin.finish({ success: true, partial: true, message });
    const view = find(document.body, "stage-run-result");
    assert(view.dataset.state === "partial", "состояние «не всё»: " + view.dataset.state);
    const all = texts(view);
    assert(all.includes("Установлено не всё") && all.includes(message), "заголовок и полный перечень: " + all.join(" | "));
    const buttons = view.all().filter((c) => c.tagName === "BUTTON").map((b) => b._text);
    assert(buttons.join() === "Продолжить", "как у успеха — «Продолжить»: " + buttons);
  }

  // 5) Блок для окна записи на флешку (ПК): шаги без подсказки про разработчика.
  {
    const { window } = load(false);
    const block = window.StageRun.userErrorBlock("Ошибка: [Errno 28] No space left on device");
    assert(block && block.rule.id === "no_space", "нет места на флешке");
    assert(texts(block.node).some((t) => /отформатируйте/.test(t)), "шаги в блоке");
    assert(window.StageRun.userErrorBlock("Ошибка: что-то странное") === null, "неизвестная ошибка — прежний hintBlock");
  }
};
