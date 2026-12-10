package ru.magicsqd.mobile

import android.content.Context
import android.net.Uri
import android.provider.OpenableColumns
import android.webkit.JavascriptInterface
import android.webkit.WebView
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform
import me.jahnen.libaums.core.fs.FileSystem
import org.json.JSONArray
import org.json.JSONObject
import ru.magicsqd.mobile.usb.AdbConsoleFormat
import ru.magicsqd.mobile.usb.AdbEchoStats
import ru.magicsqd.mobile.usb.AdbHandshakeResult
import ru.magicsqd.mobile.usb.AdbLinkLostException
import ru.magicsqd.mobile.usb.AdbPermissions
import ru.magicsqd.mobile.usb.AdbSession
import ru.magicsqd.mobile.usb.ApkOperationProgress
import ru.magicsqd.mobile.usb.AdbShellResult
import ru.magicsqd.mobile.usb.AskInputBroker
import ru.magicsqd.mobile.usb.InstallEngine
import ru.magicsqd.mobile.usb.MotionOptimize
import ru.magicsqd.mobile.usb.InstalledApp
import ru.magicsqd.mobile.usb.MdnsResolve
import ru.magicsqd.mobile.usb.NetworkScan
import ru.magicsqd.mobile.usb.PyCtxBridge
import ru.magicsqd.mobile.usb.StageRunResult
import ru.magicsqd.mobile.usb.UsbConnectOutcome
import ru.magicsqd.mobile.usb.UsbFlashSession
import ru.magicsqd.mobile.usb.readQrAdbBugreportZip
import ru.magicsqd.mobile.usb.scanUsbStageItems
import ru.magicsqd.mobile.usb.UsbPlan
import ru.magicsqd.mobile.usb.UsbPlanFile
import ru.magicsqd.mobile.usb.writeUsbPlan
import ru.magicsqd.mobile.usb.writeQrAdbFlag
import ru.magicsqd.mobile.usb.writeQrAdbPrepFlag
import ru.magicsqd.mobile.usb.writeUsbStage
import java.io.File

/** Public methods are called synchronously by Chaquopy while reading HTTP chunks. */
class ApkDownloadProgress(private val emit: (String, Long, Long) -> Unit,
                          private val cancelled: () -> Boolean) {
    fun update(path: String, done: Long, total: Long) = emit(path, done, total)
    fun checkCancelled() {
        if (cancelled()) error(CANCELLED_MESSAGE)
    }
    fun isCancelled(): Boolean = cancelled()

    companion object {
        const val CANCELLED_MESSAGE = "Очередь остановлена пользователем"
    }
}

/**
 * Мост JS<->Kotlin для мобильного интерфейса (assets/index.html). `call()` —
 * единственная точка входа для БЫСТРЫХ синхронных операций (список машин из
 * уже скачанного локально cars/). Синхронизация с сервером (может занять
 * время — сотни мелких HTTP-запросов, см. content_sync.py) идёт в фоновом
 * потоке и сообщает о завершении через evaluateJavascript(
 * "window.__onBridgeEvent(...)") — тот же принцип событийной шины, что и в
 * desktop-версии (app/web/frontend/js/events.js), источник событий другой.
 */
class WebBridge(private val context: Context, private val webView: WebView) {

    companion object {
        // Тот же адрес, что и в server.json на десктопе — публичный
        // content-сервер, не секрет.
        private const val BASE_URL = "https://magicsqd.ru/content"
        /** «Подключить» по проводу: сколько ждать появления магнитолы по USB (см. AdbSession.connectBlocking). */
        private const val ADB_USB_WAIT_MS = 20_000L
        /** Вход истёк (/auth/me — 401): что сказать вместо «Нет связи с сервером» (см. sessionExpired). Те же тексты на ПК
         * (app/web/api/offline_api.py). */
        private const val SESSION_EXPIRED_CATALOG =
            "Вход в аккаунт истёк — войдите в аккаунт заново (тот же email и пароль), и каталог APK скачается."
        private const val SESSION_EXPIRED_OFFLINE =
            "Вход в аккаунт истёк — войдите в аккаунт заново (тот же email и пароль), и модель скачается заранее."
        /** «Доп. действие» → функция cars/_shared/adb_permissions.py (её же вызывает ПК), см. runPyAction. */
        private val PY_ACTIONS = mapOf(
            "grant_permissions" to "grant_all_permissions",
            "mock_location" to "set_mock_location_app",
            "launch_activity" to "launch_main_activity",
            "uninstall_app" to "uninstall_app",
            "disable_app" to "disable_app",
            "enable_app" to "enable_app",
        )
        // ИИ-чат (см. chat_bridge.py, server/backend.py: POST /chat) — тот же
        // сервер/ключ, что и в submit.json на десктопе (X-Submit-Key — не
        // настоящий секрет, анти-спам заглушка, лежит в каждом установленном
        // клиенте, см. server/backend.py докстринг).
        private const val CHAT_URL = "https://magicsqd.ru/chat"
        private const val CHAT_KEY = "61e6801f05e4c1a86d9e7175bfd64b1b3d02fa35d20618b5"
        // Аккаунт техника (см. auth_bridge.py, server/backend.py: протокол
        // /auth/*) — голый хост, auth_bridge.py сам достраивает конкретные
        // пути. Отдельно от BASE_URL/CHAT_URL просто для читаемости.
        private const val AUTH_BASE_URL = "https://magicsqd.ru"
        // Лог одной попытки установки (см. installLogSend, server/backend.py:
        // POST /install_log) — тот же ключ-заглушка от спама, что и у чата,
        // не отдельный секрет (см. комментарий про CHAT_KEY выше).
        private const val INSTALL_LOG_URL = "https://magicsqd.ru/install_log"
        // «Сообщить о проблеме» (см. reportSend, server/backend.py: POST /report) — тот же ключ-заглушка.
        private const val REPORT_URL = "https://magicsqd.ru/report"
        // Пульс (см. startHeartbeat, ping_bridge.py, desktop app/ping_client.py) — счётчик пользователей и
        // распределение по версиям в админке; тот же интервал, что на desktop (sync_api.PING_INTERVAL_SECONDS).
        private const val PING_URL = "https://magicsqd.ru/ping"
        private const val PING_INTERVAL_MS = 3L * 60 * 1000
        // ИИ-мастер: команда ИИ на магнитоле (aiShell) — дольше обычной консоли (dumpsys бывает медленным), вывод — ИИ.
        private const val AI_SHELL_TIMEOUT_MS = 30_000
        private const val AI_OUTPUT_LIMIT = 8000
    }

    // AdbSession/UsbFlashSession — общие на процесс синглтоны БЕЗ внутренней
    // синхронизации (см. их код): например runAdbCommands() дёргает
    // AdbSession.shell()/push()/installApk() МНОГО раз за один вызов, так что
    // блокировки внутри отдельных методов не спасли бы от гонки, если две
    // такие последовательности стартуют одновременно (двойной тап по
    // "Выполнить"/действию из "actions"-этапа, которые НЕ дизейблятся на
    // время выполнения — специально, они задуманы повторно нажимаемыми) —
    // конкурентные bulkTransfer на одном USB-соединении могут перепутать
    // ответы между двумя логическими потоками команд. Проще всего — не
    // давать двум таким операциям идти одновременно вообще, как и на
    // desktop (один adb.exe-процесс блокирующе выполняет этап за этапом).
    private val operationBusy = java.util.concurrent.atomic.AtomicBoolean(false)

    /** Устанавливается из MainActivity сразу после создания моста — сам
     * ActivityResultLauncher должен быть зарегистрирован в Activity ДО
     * onStart (см. registerForActivityResult), поэтому мост не может завести
     * его сам, только запросить у Activity через эту функцию (см.
     * pickPersonalApks/onApksPicked ниже — "Добавить свой APK..." на
     * apps/usb-этапах, тот же порт desktop stage_wizard.js:pickPersonalApks,
     * но там native-диалог pywebview, здесь — Storage Access Framework). */
    var pickApksLauncher: ((Array<String>) -> Unit)? = null

    /** MainActivity: спросить разрешение на уведомления и потом вызвать done (ответ любой). */
    var requestNotifications: ((done: () -> Unit) -> Unit)? = null

    private fun runExclusive(onBusy: () -> Unit, body: () -> Unit) {
        if (!operationBusy.compareAndSet(false, true)) {
            onBusy()
            return
        }
        // Служба «Идёт установка» на время операции: свёрнутую программу без неё Android замораживал посреди заливки
        // (логи 14.10: по Wi-Fi обрыв в 29 из 43 случаев) — см. OperationService.kt.
        OperationKeeper.begin(context, runCatching { uiLanguage() == "en" }.getOrDefault(false))
        Thread {
            try {
                body()
            } catch (e: AdbLinkLostException) {
                // Последняя страховка: обрыв связи в операции, которая его не ждала (консоль, кнопки «Доп.
                // действий»), ронял всю программу (лог #1266). Теперь — строка в журнал.
                AdbSession.markLinkLost()
                pushAdbLog("Связь с магнитолой оборвалась — операция прервана. Переподключитесь и повторите.")
            } catch (e: Exception) {
                val where = e.stackTrace.firstOrNull { it.className.startsWith("ru.magicsqd") }
                pushAdbLog("Операция прервалась из-за ошибки программы: ${e.javaClass.simpleName}: ${e.message}" +
                    (where?.let { " (${it.fileName}:${it.lineNumber})" } ?: ""))
            } finally {
                operationBusy.set(false)
                OperationKeeper.end()
            }
        }.start()
    }

    init {
        OperationKeeper.onNote = { pushAdbLog(it) }
        AppSelfUpdate.onStatus = { stage, message -> pushAppUpdate(stage, message) }
        if (!Python.isStarted()) Python.start(AndroidPlatform(context))
        // Закрытый каталог: ключ шифрования и токен официальной сборки — до синхронизации (фоновый
        // поток: импорт python-модулей не на главном). configureCatalog перед applyCatalogSession.
        Thread { configureCatalog(); applyCatalogSession() }.start()
        webView.keepScreenOn = context.getSharedPreferences("settings", Context.MODE_PRIVATE)
            .getBoolean("keep_screen_on", true)
        // Если техник уже входил раньше — сразу подтягиваем его заявки на
        // модерации в фоне, без отдельного действия (см. app/web/api/
        // auth_api.py:status на desktop — та же идея, тут ещё проще: сама
        // cookie либо ещё валидна 30 дней, либо auth_bridge.py тихо
        // вернёт ok:false, и JS просто ничего не покажет).
        authSyncMyCars()
        startHeartbeat()
        startInstallLogRecovery()
        startDeviceModelsRefresh()
        startClientConfigRefresh()
        startUiBundleRefresh()
        // До 1.0.41 при каждом «Получить пароль» сюда падала копия bugreport-zip (разбор жалоб «пароль
        // неверный»); сбор выключен — прежние копии убираем.
        Thread { File(context.filesDir, "qr_adb_debug").deleteRecursively() }.start()
    }

    /** Пульс раз в PING_INTERVAL_MS, пока процесс жив: client_id, версия, platform=android. Раньше Android
     * не пинговал вовсе — в админке «Новые установки» считались только компьютеры. Ошибки сети глотаются. */
    private fun startHeartbeat() {
        val version = try {
            context.packageManager.getPackageInfo(context.packageName, 0).versionName ?: ""
        } catch (_: Exception) { "" }
        Thread {
            while (true) {
                try {
                    pyModule("ping_bridge").callAttr("send_ping", getOrCreateClientId(), version, PING_URL, CHAT_KEY)
                } catch (_: Exception) {
                    // пульс необязателен
                }
                try { Thread.sleep(PING_INTERVAL_MS) } catch (_: InterruptedException) { return@Thread }
            }
        }.apply { isDaemon = true; name = "magicsqd-ping" }.start()
    }

    private val carsDir get() = java.io.File(context.filesDir, "cars").apply { mkdirs() }.absolutePath
    private val apkDir get() = java.io.File(context.filesDir, "apk").apply { mkdirs() }.absolutePath

    @JavascriptInterface
    fun call(method: String, argsJson: String): String {
        val args = JSONObject(argsJson)
        return try {
            when (method) {
                // versionName из PackageManager (см. build.gradle.kts) — само
                // приложение раньше нигде не показывало свою версию, только
                // Google Play/RuStore её знали (см. аудит проекта). client_id —
                // тот же id, что уходит в install-логи (getOrCreateClientId) —
                // чтобы диагностическая шапка лога установки (см. app.js:
                // openModel) могла показать и версию, и id одним вызовом, как
                // на десктопе (app/web/bridge.py: app_get_info).
                "device_models" -> deviceModelsJson()
                "client_config" -> clientConfigJson()
                "ui_ready" -> { onUiReady?.invoke(); "{}" }
                "app_version" -> JSONObject()
                    .put("version", context.packageManager.getPackageInfo(context.packageName, 0).versionName ?: "?")
                    .put("client_id", getOrCreateClientId())
                    // Выпуск интерфейса с сервера (UiBundleAssets); 0 — встроенный. В шапку журнала установки.
                    .put("ui_rev", uiRev)
                    // Для журнала сессии: какой телефон — по client_id не понять (он новый после каждой переустановки).
                    .put("device", "${android.os.Build.MANUFACTURER.replaceFirstChar { it.uppercase() }} ${android.os.Build.MODEL}")
                    .put("android", android.os.Build.VERSION.RELEASE ?: "?")
                    .put("sdk", android.os.Build.VERSION.SDK_INT)
                    // Окно программы умеет <input type="file"> — камеру и галерею (MainActivity.onShowFileChooser): по этому
                    // флагу интерфейс с сервера показывает кнопку «Фото» у ИИ-помощника.
                    .put("file_chooser", true)
                    // Язык интерфейса (с 1.1.4): настройка «Язык», «авто» — наш язык на телефоне или в клавиатуре →
                    // русский, иначе английский.
                    .put("ui_language", uiLanguage())
                    .toString()
                // Тот же язык — переводчику страницы (js/i18n.js) ещё до первого кадра: лёгкий вызов при загрузке.
                "ui_language" -> JSONObject().put("language", uiLanguage()).toString()
                // Идёт ли операция (runExclusive): кнопки «Доп. действий» через выбор приложения — «Работа в движении»,
                // удаление, запуск — идут мимо JS-флага labInstallBusy, а выход из модели отключает ADB (лог №5242).
                // motion_stop — программа умеет останавливать «Работу в движении» только на снятии APK (с 1.1.13): без
                // этого кнопка «Остановить» из более нового интерфейса оборвала бы переустановку (app.js: watchMotionOptimize).
                "operation_busy" -> JSONObject().put("busy", operationBusy.get()).put("motion_stop", true).toString()
                "settings_info" -> settingsInfo().toString()
                "settings_preferences" -> settingsPreferences().toString()
                "settings_clear_cache" -> clearCache().toString()
                "settings_set_preferences" -> setSettingsPreferences(args).toString()
                "settings_sync_now" -> { startSync(); "{}" }
                "start_sync" -> { startSync(); "{}" }
                "access_check" -> { accessCheckAsync(); "{}" }
                "app_update_check" -> { startUpdateCheck(); "{}" }
                // Обновление из самой программы (AppSelfUpdate.kt): разрешение на установку, скачивание и установка.
                "app_update_status" -> JSONObject().put("can", AppSelfUpdate.canInstall(context))
                    .put("silent", AppSelfUpdate.silentPossible()).toString()
                "app_update_allow" -> { openInstallPermission(); "{}" }
                "app_update_install" -> {
                    val url = args.getString("url")
                    val sha256 = args.optString("sha256", "")
                    // Android 13+: сначала разрешение на уведомления — по нему откроют обновлённую программу (сама она
                    // из фона не откроется, AppSelfUpdate.notifyUpdated); ответ любой — обновление идёт дальше.
                    val ask = requestNotifications
                    if (ask != null && AppSelfUpdate.needsNotificationPermission(context)) ask { startAppUpdate(url, sha256) }
                    else startAppUpdate(url, sha256)
                    "{}"
                }
                "supporters_load" -> { startSupportersLoad(); "{}" }
                "get_sync_progress" -> pyModule("mobile_bridge").callAttr("get_sync_progress").toString()
                "scanner_list_cars" -> pyModule("mobile_bridge").callAttr("list_cars", carsDir).toString()
                "scanner_select_model" -> pyModule("mobile_bridge").callAttr(
                    "select_model",
                    args.getString("key"),
                    args.getString("brand"),
                    args.getString("name"),
                    args.optString("modification", ""),
                ).toString()
                "sync_model_payload" -> { syncModelPayload(args.getString("model_key")); "{}" }
                // «Скачать заранее» (подписчики Boosty) — см. offlineDownload ниже и mobile_bridge.offline_*
                "offline_status" -> { offlineStatus(args.getString("model_key")); "{}" }
                "offline_download" -> { offlineDownload(args.getString("model_key")); "{}" }
                "offline_cancel" -> pyModule("mobile_bridge").callAttr("offline_cancel").toString()
                "offline_delete_info" -> pyModule("mobile_bridge").callAttr(
                    "offline_delete_info", carsDir, args.getString("model_key")).toString()
                "offline_delete" -> { offlineDelete(args.getString("model_key")); "{}" }
                // Каталог APK целиком — подписчикам (владелец 14.10.2026), см. apkCatalogDownload и mobile_bridge.apk_catalog_*
                "apk_catalog_status" -> { apkCatalogStatus(); "{}" }
                "apk_catalog_download" -> { apkCatalogDownload(); "{}" }
                "apk_catalog_cancel" -> pyModule("mobile_bridge").callAttr("apk_catalog_cancel").toString()
                "scanner_list_apks" -> { listApks(); "{}" }
                "lab_apk_icon" -> { loadLabApkIcon(args.optString("path")); "{}" }
                "install_load_stages" -> pyModule("mobile_bridge").callAttr(
                    "load_install_stages", args.getString("model_key"), context.filesDir.absolutePath, uiLanguage()
                ).toString()
                // Переводы текстов каталога (модели, библиотека APK) — только английскому интерфейсу (js/i18n.js).
                "catalog_i18n" -> if (uiLanguage() == "en") {
                    pyModule("mobile_bridge").callAttr("catalog_i18n_strings", carsDir, apkDir).toString()
                } else "{\"strings\":{}}"
                "adb_is_connected" -> JSONObject().put("connected", AdbSession.isConnected).toString()
                "adb_connect" -> { adbConnect(); "{}" }
                "adb_connect_wifi" -> { adbConnectWifi(args.getString("host"), args.optInt("port", 5555)); "{}" }
                "adb_disconnect" -> { AdbSession.disconnect(); "{}" }
                "adb_run_stage" -> { adbRunStage(args); "{}" }
                "adb_prefetch_files" -> { adbPrefetchFiles(args); "{}" }
                "adb_install_apks" -> { adbInstallApks(args); "{}" }
                "adb_download_apks" -> { adbDownloadApks(args); "{}" }
                "adb_cancel_install" -> {
                    // what=motion — кнопка «Остановить» у «Работы в движении» (MotionOptimize): останавливается только
                    // снятие APK, дальше приложение переустанавливается и обрывать это нельзя.
                    if (args.optString("what") != "motion") {
                        labCancelInstall = true; pushAdbLog("Остановка очереди после текущего приложения…")
                    } else if (MotionOptimize.pulling) {
                        labCancelInstall = true; pushAdbLog("Останавливаю снятие приложения…")
                    } else {
                        pushAdbLog("Приложение уже переустанавливается — остановить нельзя, дождитесь конца.")
                    }
                    "{}"
                }
                "telnet_run_stage" -> { telnetRunStage(args); "{}" }
                "adb_shell_command" -> { adbShellCommand(args.getString("command")); "{}" }
                "chat_send" -> {
                    chatSend(args.getString("history"), args.getString("recent_log"), args.optString("provider", ""))
                    "{}"
                }
                "chat_confirm_command" -> { chatConfirmCommand(args.getString("command")); "{}" }
                "ai_call" -> { aiCall(args.getString("id"), args.getString("path"), args.optString("payload", "")); "{}" }
                "ai_shell" -> {
                    aiShell(args.getString("id"), args.getString("cmd"), args.optString("mode", "auto"), args.optBoolean("busy", false))
                    "{}"
                }
                "report_send" -> {
                    reportSend(
                        args.optString("brand", ""), args.optString("model", ""),
                        args.getString("reason"), args.optString("description", ""),
                        args.optString("email", ""),
                    )
                    "{}"
                }
                "report_info" -> JSONObject()
                    .put("account_email", authEmail() ?: "")
                    .put("saved_email", settingsPrefs().getString("report_email", "") ?: "")
                    .toString()
                "install_log_send" -> {
                    installLogSend(
                        args.getString("brand"), args.getString("model"), args.optString("modification", ""),
                        args.getBoolean("success"), args.getString("log"),
                    )
                    "{}"
                }
                // Прочный журнал сессии на диске (см. InstallLogQueue.kt) —
                // переживает и обрыв сети (Wi-Fi ADB — телефон подключён к
                // магнитоле, без интернета), и вылет процесса. session_start
                // зовётся из app.js:openWizard() на каждое открытие модели;
                // append — на каждую строку, которую видит техник в панели.
                "install_log_session_start" -> {
                    InstallLogQueue.startSession(
                        context.filesDir, args.optString("brand", ""), args.optString("model", ""),
                        args.optString("modification", ""),
                    )
                    "{}"
                }
                "install_log_append" -> {
                    // Синхронно, прямо здесь — НЕ в фоновом потоке: порядок
                    // вызовов из JS гарантирован только пока это так (см.
                    // InstallLogQueue.kt докстринг про однопоточность JS и
                    // синхронность Bridge.call()).
                    InstallLogQueue.appendCurrent(
                        context.filesDir, args.optString("line", ""), args.optBoolean("activity", false),
                    )
                    "{}"
                }
                // Необработанные JS-ошибки (см. bridge.js: window.onerror/
                // unhandledrejection) — на Android такого перехвата не было
                // вообще, поэтому падение на чистом JS (не дошедшее до
                // нативного Kotlin-кода) сегодня не оставляет никакого следа,
                // даже локально.
                "client_log_error" -> {
                    clientLogError(args.optString("message", ""), args.optString("stack", ""))
                    "{}"
                }
                "auth_status" -> authStatus().toString()
                "auth_register" -> { authRegister(args.getString("email"), args.getString("password")); "{}" }
                "auth_login" -> { authLogin(args.getString("email"), args.getString("password")); "{}" }
                "auth_logout" -> { authLogout(); "{}" }
                "auth_refresh_subscriber" -> { authRefreshSubscriber(); "{}" }
                "auth_forgot_password" -> { authForgotPassword(args.getString("email")); "{}" }
                "scan_hosts" -> { scanHosts(args.optInt("port", 5555)); "{}" }
                // Окно подключения: подставлять ли адрес прошлой магнитолы (см. app.js: lastHostForThisNetwork).
                "wifi_host_in_subnet" -> JSONObject()
                    .put("inSubnet", NetworkScan.inWifiSubnet(context, args.optString("host", "")) ?: JSONObject.NULL)
                    .toString()
                "scan_adb_service" -> { scanAdbService(); "{}" }
                "adb_ask_input_response" -> {
                    AskInputBroker.resolve(args.getString("requestId"), args.getString("value"))
                    "{}"
                }
                "usb_is_mounted" -> JSONObject()
                    .put("mounted", UsbFlashSession.isMounted)
                    .put("needs_format", UsbFlashSession.needsFormat)
                    .put("disk_capacity", UsbFlashSession.diskBytes)
                    .toString()
                "usb_connect" -> { usbConnect(); "{}" }
                "usb_disconnect" -> { UsbFlashSession.disconnect(); "{}" }
                "usb_format" -> { usbFormat(args); "{}" }
                "usb_list_items" -> usbListItems(args)
                "usb_run_stage" -> { usbRunStage(args); "{}" }
                "qr_adb_write_prep_flag" -> { qrAdbWritePrepFlag(); "{}" }
                "qr_adb_write_flag" -> { qrAdbWriteFlag(); "{}" }
                "qr_adb_get_password" -> { qrAdbGetPassword(); "{}" }
                // "actions"-этап с kind=grant_permissions/mock_location (см.
                // app/car_generator.py: ActionSpec.kind) — техник выбирает
                // установленное приложение (ask_choice на desktop), дальше
                // AdbPermissions.kt (портовая копия cars/_shared/
                // adb_permissions.py). disable_app/enable_app пока не
                // портированы — там же в app.js остаётся "не поддерживается".
                "actions_list_packages" -> { actionsListPackages(args.optBoolean("thirdPartyOnly", true)); "{}" }
                "actions_grant_permissions" -> { actionsGrantPermissions(args.getString("pkg")); "{}" }
                "actions_mock_location" -> { actionsMockLocation(args.getString("pkg")); "{}" }
                "actions_launch_activity" -> { actionsLaunchActivity(args.getString("pkg")); "{}" }
                "actions_uninstall_app" -> { actionsUninstallApp(args.getString("pkg")); "{}" }
                "apps_rollback" -> { appsRollback(args); "{}" }
                "actions_disable_app" -> { actionsDisableApp(args.getString("pkg")); "{}" }
                "actions_enable_app" -> { actionsEnableApp(args.getString("pkg")); "{}" }
                "actions_motion_optimize" -> { actionsMotionOptimize(args.getString("pkg")); "{}" }
                "pick_personal_apks" -> { pickPersonalApks(); "{}" }
                // Видео-кнопка нав-бара мастера (см. app.js: playStageVideo) —
                // тот же общий "докачай, чего нет" хелпер, что и перед
                // adb_install_apks/usb_run_stage (см. ensureApksDownloaded),
                // но АСИНХРОННО (см. syncModelPayload выше) — файл до 150 МБ
                // (см. instruction_html.MAX_VIDEO_BYTES на desktop), Bridge.call
                // синхронный и заблокировал бы JS-поток на всё время скачивания.
                "ensure_video_downloaded" -> { ensureVideoDownloaded(args.getString("path")); "{}" }
                else -> JSONObject().put("error", "Неизвестный метод: $method").toString()
            }
        } catch (e: Exception) {
            JSONObject().put("error", (e.message ?: "неизвестная ошибка")).toString()
        }
    }

    private fun pyModule(name: String) = Python.getInstance().getModule(name)

    // -- Аккаунт техника (см. auth_bridge.py, server/backend.py: /auth/*) --
    // Отдельный SharedPreferences-файл (не "settings" — это про UI-настройки,
    // а не про сессию), только email + уже выданный сервером session-токен
    // (НЕ пароль — логаут на сервере/истечение делают его бесполезным).
    private fun authPrefs() = context.getSharedPreferences("auth", Context.MODE_PRIVATE)
    private fun authEmail(): String? = authPrefs().getString("email", null)
    private fun authUserCookie(): String? = authPrefs().getString("user_cookie", null)
    private fun saveAuthSession(email: String, userCookie: String) {
        authPrefs().edit().putString("email", email).putString("user_cookie", userCookie).apply()
    }
    private fun clearAuthSession() { authPrefs().edit().clear().apply() }

    /** /auth/me ответил 401 — вход истёк: сессии на сервере больше нет (сменили пароль, вышли на другом устройстве,
     * истёк срок). Раньше это выглядело как «Нет связи с сервером», и техник с подпиской не мог обновить каталог APK,
     * пока не перезашёл сам (планшет, Jolion до 2026, 04.11.2026). Теперь выходим из аккаунта и здесь — как ПК
     * (auth_api.refresh) — и говорим, что делать. */
    private fun sessionExpired(me: JSONObject?): Boolean {
        if (me == null || me.optInt("status") != 401) return false
        clearAuthSession()
        applyCatalogSession()
        pushEvent(JSONObject().put("kind", "auth_logout_result").put("result", JSONObject().put("ok", true)))
        return true
    }

    /** Сессия техника — и для каталога: вошедшему сервер отдаёт скрытые (тестовые) модели его групп
     * (server/user_groups.py, content_sync.set_auth_cookie). Зовётся при запуске, входе и выходе. */
    private fun applyCatalogSession() {
        try {
            pyModule("mobile_bridge").callAttr("set_auth_cookie", authUserCookie() ?: "", Uri.parse(AUTH_BASE_URL).host ?: "")
        } catch (_: Exception) { /* без сессии каталог просто общий */ }
    }

    /** Закрытый каталог: секрет официальной сборки (BuildConfig, вшит CI; из исходников пуст) + случайный
     * секрет этой установки → ключ шифрования файлов модели и токен доступа к /content (catalog_setup). */
    private fun configureCatalog() {
        try {
            pyModule("catalog_setup").callAttr(
                "configure", BuildConfig.MSQD_BUILD_SECRET, getOrCreateDeviceRandom(), BASE_URL, getOrCreateClientId(),
                ClientEnv.collect(context).toString())  // признаки системы — правило доступа по региону (с 1.1.4)
        } catch (_: Exception) { /* без секрета — каталог открыт, файлы плейнтекстом, как раньше */ }
        applyUiLanguage()
    }

    /** Язык интерфейса — в запросы к серверу (python/ui_lang.py): письма, ответы ИИ, ответ на обращение (с 1.1.4). */
    private fun applyUiLanguage() {
        try { pyModule("mobile_bridge").callAttr("set_ui_language", uiLanguage()) } catch (_: Exception) { /* русский */ }
    }

    /** Доступ по региону (python/access_gate.py, с 1.1.4): {allowed, access, boosty, offline}. Сбой — пускаем. */
    private fun accessState(invalidate: Boolean): JSONObject = try {
        JSONObject(pyModule("mobile_bridge").callAttr("access_check", context.filesDir.absolutePath, BASE_URL, invalidate).toString())
    } catch (_: Exception) {
        JSONObject().put("allowed", true).put("access", "unknown").put("offline", true)
    }

    /** «Проверить снова» в окне «Нужна подписка» — итог событием access_state. */
    private fun accessCheckAsync() {
        Thread { pushEvent(JSONObject().put("kind", "access_state").put("state", accessState(true)).put("source", "check")) }.start()
    }

    private fun invalidateAccess() {
        try { pyModule("mobile_bridge").callAttr("access_invalidate") } catch (_: Exception) { /* следующий раз проверим */ }
    }

    /** Случайный 32-байтовый секрет этой установки (hex) для ключа шифрования — у каждого устройства свой. */
    private fun getOrCreateDeviceRandom(): String {
        val prefs = context.getSharedPreferences("settings", Context.MODE_PRIVATE)
        prefs.getString("catalog_device_random", null)?.let { return it }
        val bytes = ByteArray(32).also { java.security.SecureRandom().nextBytes(it) }
        val hex = bytes.joinToString("") { "%02x".format(it) }
        prefs.edit().putString("catalog_device_random", hex).apply()
        return hex
    }

    private fun authStatus(): JSONObject =
        JSONObject().put("email", authEmail()).put("subscriber", authPrefs().getBoolean("subscriber", false))

    /** Свежий статус «подписчик Boosty» (владелец ставит его вручную и он может меняться) — для цвета
     * значка аккаунта. Результат — событием auth_subscriber_result; при сбое связи остаётся прежний. */
    private fun authRefreshSubscriber() {
        val cookie = authUserCookie() ?: return
        Thread {
            try {
                val obj = JSONObject(pyModule("auth_bridge").callAttr("me", AUTH_BASE_URL, cookie).toString())
                if (sessionExpired(obj)) return@Thread
                if (obj.optBoolean("ok")) {
                    val subscriber = obj.optBoolean("subscriber", false)
                    authPrefs().edit().putBoolean("subscriber", subscriber).apply()
                    pushEvent(JSONObject().put("kind", "auth_subscriber_result").put("subscriber", subscriber))
                }
            } catch (e: Exception) { /* нет связи — остаётся прежний цвет */ }
        }.start()
    }

    private fun authRegister(email: String, password: String) {
        Thread {
            val resultJson = try {
                pyModule("auth_bridge").callAttr("register", AUTH_BASE_URL, email, password).toString()
            } catch (e: Exception) {
                JSONObject().put("ok", false).put("error", (e.message ?: "неизвестная ошибка")).toString()
            }
            pushEvent(JSONObject().put("kind", "auth_register_result").put("result", JSONObject(resultJson)))
        }.start()
    }

    private fun authLogin(email: String, password: String) {
        Thread {
            val resultJson = try {
                pyModule("auth_bridge").callAttr("login", AUTH_BASE_URL, email, password).toString()
            } catch (e: Exception) {
                JSONObject().put("ok", false).put("error", (e.message ?: "неизвестная ошибка")).toString()
            }
            val result = JSONObject(resultJson)
            if (result.optBoolean("ok")) {
                saveAuthSession(result.getString("email"), result.getString("user_cookie"))
                authPrefs().edit().putBoolean("subscriber", result.optBoolean("subscriber", false)).apply()
                applyCatalogSession()
            }
            pushEvent(JSONObject().put("kind", "auth_login_result").put("result", result))
            if (result.optBoolean("ok")) {
                invalidateAccess()  // подписчику из «платного» региона каталог откроется после входа
                authSyncMyCars()
                startSync()  // каталог заново — с тестовыми моделями групп техника
            }
        }.start()
    }

    private fun authForgotPassword(email: String) {
        Thread {
            val resultJson = try {
                pyModule("auth_bridge").callAttr("forgot_password", AUTH_BASE_URL, email).toString()
            } catch (e: Exception) {
                JSONObject().put("ok", false).put("error", (e.message ?: "неизвестная ошибка")).toString()
            }
            pushEvent(JSONObject().put("kind", "auth_forgot_password_result").put("result", JSONObject(resultJson)))
        }.start()
    }

    private fun authLogout() {
        val cookie = authUserCookie()
        clearAuthSession()
        applyCatalogSession()
        Thread {
            if (cookie != null) {
                try { pyModule("auth_bridge").callAttr("logout", AUTH_BASE_URL, cookie) } catch (e: Exception) { /* локально уже вышли — не критично */ }
            }
            pushEvent(JSONObject().put("kind", "auth_logout_result").put("result", JSONObject().put("ok", true)))
            invalidateAccess()
            startSync()  // тестовые модели групп больше не видны — каталог уберёт их
        }.start()
    }

    /** Тянет+распаковывает свои заявки на модерации прямо в cars/<Марка>/
     * <Модель>/ (см. auth_bridge.py:sync_my_cars) — вызывается и при старте
     * (см. init выше, если сессия уже была), и сразу после успешного входа. */
    private fun authSyncMyCars() {
        val cookie = authUserCookie() ?: return
        Thread {
            val resultJson = try {
                pyModule("auth_bridge").callAttr("sync_my_cars", AUTH_BASE_URL, cookie, carsDir).toString()
            } catch (e: Exception) {
                JSONObject().put("ok", false).put("error", (e.message ?: "неизвестная ошибка")).toString()
            }
            pushEvent(JSONObject().put("kind", "auth_sync_finished").put("result", JSONObject(resultJson)))
        }.start()
    }

    private fun settingsInfo(): JSONObject {
        val preferences = settingsPreferences()
        val cacheBytes = cacheTargets().sumOf(::directorySize) + directorySize(context.cacheDir)
        val appBytes = File(context.applicationInfo.sourceDir).length() + directorySize(context.filesDir) + directorySize(context.cacheDir)
        return JSONObject()
            .put("app_bytes", appBytes)
            .put("cache_bytes", cacheBytes)
            .put("server_configured", true)
            .put("preferences", preferences)
    }

    private fun settingsPreferences(): JSONObject {
        val prefs = context.getSharedPreferences("settings", Context.MODE_PRIVATE)
        return JSONObject()
            .put("auto_sync", prefs.getBoolean("auto_sync", true))
            .put("reduced_motion", prefs.getBoolean("reduced_motion", false))
            .put("compact_log", prefs.getBoolean("compact_log", true))
            .put("keep_screen_on", prefs.getBoolean("keep_screen_on", true))
            .put("chat_enabled", prefs.getBoolean("chat_enabled", true))
            .put("ui_language", prefs.getString("ui_language", "auto") ?: "auto")
    }

    /** Язык интерфейса: выбор в настройках (ru/en), «авто» — по телефону (ClientEnv.uiLanguage). */
    private fun uiLanguage(): String {
        val chosen = context.getSharedPreferences("settings", Context.MODE_PRIVATE).getString("ui_language", "auto")
        return if (chosen == "ru" || chosen == "en") chosen else ClientEnv.uiLanguage(ClientEnv.collect(context))
    }

    private fun setSettingsPreferences(args: JSONObject): JSONObject {
        val prefs = context.getSharedPreferences("settings", Context.MODE_PRIVATE)
        val editor = prefs.edit()
        listOf("auto_sync", "reduced_motion", "compact_log", "keep_screen_on", "chat_enabled").forEach { key ->
            if (args.has(key)) editor.putBoolean(key, args.getBoolean(key))
        }
        val language = args.optString("ui_language")
        if (language in listOf("auto", "ru", "en")) editor.putString("ui_language", language)
        editor.commit()  // язык читается сразу ниже (uiLanguage) — без отложенной записи apply()
        if (language in listOf("auto", "ru", "en")) applyUiLanguage()
        if (args.has("keep_screen_on")) webView.keepScreenOn = args.getBoolean("keep_screen_on")
        // Язык меняется сразу (js/i18n.js): «авто» здесь же превращается в ru/en по телефону.
        return settingsInfo().getJSONObject("preferences").put("ui_language_effective", uiLanguage())
    }

    private fun clearCache(): JSONObject {
        val before = cacheTargets().sumOf(::directorySize) + directorySize(context.cacheDir)
        cacheTargets().forEach(::deleteRecursively)
        // Каталог APK стёрт — кнопка «Каталог APK» снова «скачать» (apk_catalog.json рядом с apk/)
        try { pyModule("mobile_bridge").callAttr("apk_catalog_forget", apkDir) } catch (_: Exception) {}
        context.cacheDir.listFiles()?.forEach(::deleteRecursively)
        val remaining = cacheTargets().sumOf(::directorySize) + directorySize(context.cacheDir)
        return JSONObject().put("freed_bytes", before - remaining).put("remaining_bytes", remaining)
    }

    private fun cacheTargets(): List<File> {
        val targets = mutableListOf(File(apkDir))
        val root = File(carsDir)
        if (root.isDirectory) root.walkTopDown().filter { it.isDirectory && (it.name == "files" || it.name == "usb_files") }.forEach(targets::add)
        return targets
    }

    private fun directorySize(file: File): Long = when {
        file.isFile -> file.length()
        file.isDirectory -> file.listFiles()?.sumOf(::directorySize) ?: 0L
        else -> 0L
    }

    private fun deleteRecursively(file: File) { if (file.exists()) file.deleteRecursively() }

    private fun startSync() {
        Thread {
            applyCatalogSession()  // первый sync может успеть раньше потока из init
            // Доступ по региону (с 1.1.4): нужна подписка — каталог не обновляем, его закрывает окно «Нужна подписка».
            val access = accessState(false)
            // source=sync: каталог и так сейчас синхронизируется — окну не нужно запускать его заново.
            pushEvent(JSONObject().put("kind", "access_state").put("state", access).put("source", "sync"))
            if (!access.optBoolean("allowed", true)) {
                pushEvent(JSONObject().put("kind", "sync_finished").put("result", JSONObject().put("access", access)))
                return@Thread
            }
            val resultJson = try {
                pyModule("mobile_bridge").callAttr("sync_cars", carsDir, BASE_URL).toString()
            } catch (e: Exception) {
                JSONObject().put("error", (e.message ?: "неизвестная ошибка")).toString()
            }
            val event = JSONObject().put("kind", "sync_finished").put("result", JSONObject(resultJson))
            pushEvent(event)
        }.start()
    }

    /** Проверка новой версии (mobile_bridge.check_update: зеркало magicsqd.ru и GitHub). Ставит её с 1.1.12 сама
     * программа — startAppUpdate (AppSelfUpdate.kt); ссылка на APK осталась запасным путём в окне обновления. */
    private fun startUpdateCheck() {
        val currentVersion = context.packageManager.getPackageInfo(context.packageName, 0).versionName ?: "0"
        Thread {
            val resultJson = try {
                pyModule("mobile_bridge").callAttr("check_update", currentVersion).toString()
            } catch (e: Exception) {
                "{\"available\":false}"
            }
            pushEvent(JSONObject().put("kind", "update_check_result").put("result", JSONObject(resultJson)))
        }.start()
    }

    private val appUpdateBusy = java.util.concurrent.atomic.AtomicBoolean(false)

    /** Окно настроек «Установка неизвестных приложений» для нашей программы; вернувшись, окно обновления само
     * проверит разрешение (app.js: __onAppShown). */
    private fun openInstallPermission() {
        val intent = AppSelfUpdate.permissionIntent(context)
        if (context !is android.app.Activity) intent.addFlags(android.content.Intent.FLAG_ACTIVITY_NEW_TASK)
        try {
            context.startActivity(intent)
        } catch (e: Exception) {
            pushAppUpdate("error", "не открылись настройки разрешения (${e.message ?: e.javaClass.simpleName})")
        }
    }

    /** Скачать обновление со сверкой sha256, проверить и поставить (AppSelfUpdate). Ход и итог — событием app_update;
     * успех обычно не приходит: Android закрывает программу, пока ставит новую версию. */
    private fun startAppUpdate(url: String, sha256: String) {
        if (!appUpdateBusy.compareAndSet(false, true)) return
        Thread {
            try {
                var lastPush = 0L
                val apk = AppSelfUpdate.download(context, url, sha256) { done, total ->
                    val now = System.currentTimeMillis()
                    if (now - lastPush >= 300 || done == total) {
                        lastPush = now
                        pushEvent(JSONObject().put("kind", "app_update").put("stage", "download")
                            .put("done", done).put("total", total))
                    }
                }
                AppSelfUpdate.verify(context, apk)?.let { reason ->
                    apk.delete()
                    throw java.io.IOException(reason)
                }
                // Пока идёт операция с магнитолой (заливка, установка) — ждём её конца: Android закрывает программу на время
                // установки новой версии, и заливка обрывалась посреди файла (1.1.20, Haval H3, №13592: «stop
                // ru.magicsqd.mobile due to installPackageLI» на 4 МБ из 19). Окно обновления с бандла 1.1.22 r2 и так
                // не начинает обновление во время операции — это на случай, если операция началась, пока шло скачивание.
                if (operationBusy.get()) {
                    pushAppUpdate("wait", "")
                    while (operationBusy.get()) Thread.sleep(1000)
                }
                pushAppUpdate("install", "")
                AppSelfUpdate.install(context, apk)
            } catch (e: Exception) {
                pushAppUpdate("error", e.message?.takeIf { it.isNotBlank() } ?: e.javaClass.simpleName)
            } finally {
                appUpdateBusy.set(false)
            }
        }.apply { isDaemon = true; name = "magicsqd-app-update" }.start()
    }

    private fun pushAppUpdate(stage: String, message: String) {
        pushEvent(JSONObject().put("kind", "app_update").put("stage", stage).put("message", message)
            .put("silent", AppSelfUpdate.silentPossible()))
    }

    /** Таблица «магнитола → модель» (mobile_bridge.device_models_refresh) — в фоне при запуске; для подсказки
     * «Похоже, это другая машина» (app.js: suggestModel, device_hint.js). */
    private val deviceModelsFile get() = File(context.filesDir, "device_models.json")

    private fun startDeviceModelsRefresh() {
        Thread {
            try {
                pyModule("mobile_bridge").callAttr("device_models_refresh", BASE_URL, deviceModelsFile.absolutePath)
            } catch (_: Exception) {
                // нет сети — остаётся прежняя копия
            }
        }.apply { isDaemon = true; name = "magicsqd-device-models" }.start()
    }

    private fun deviceModelsJson(): String = try {
        deviceModelsFile.readText().let { JSONObject(it).toString() }
    } catch (_: Exception) {
        "{}"
    }

    /** Настройки и правила с сервера (client_config.py: content/config/client.json — отказы «файл не годится»,
     * окна «что сделать», тексты, флажки) — копия в файлах приложения, свежая скачивается в фоне при запуске;
     * поменялась — интерфейс получает её событием client_config_updated (js/client_config.js). Python-часть
     * (apk_check) берёт правила из той же копии: configure() внутри client_config_refresh. */
    private val clientConfigFile get() = File(context.filesDir, "client_config.json")

    private fun startClientConfigRefresh() {
        val version = try {
            context.packageManager.getPackageInfo(context.packageName, 0).versionName ?: ""
        } catch (_: Exception) { "" }
        Thread {
            try {
                val changed = pyModule("mobile_bridge")
                    .callAttr("client_config_refresh", BASE_URL, clientConfigFile.absolutePath, version).toBoolean()
                if (changed) pushEvent(JSONObject().put("kind", "client_config_updated")
                    .put("config", JSONObject(clientConfigJson())))
            } catch (_: Exception) {
                // нет сети — остаётся прежняя копия
            }
        }.apply { isDaemon = true; name = "magicsqd-client-config" }.start()
    }

    private fun clientConfigJson(): String = try {
        clientConfigFile.readText().let { JSONObject(it).toString() }
    } catch (_: Exception) {
        "{}"
    }

    /** Интерфейс с сервера (UiBundleAssets, ui_bundle.py): MainActivity выставляет выпуск, с которым открыт
     * интерфейс, и ждёт ui_ready от app.js — иначе откат на встроенный. */
    @Volatile var uiRev: Int = 0
    @Volatile var onUiReady: (() -> Unit)? = null

    /** Свежий бандл интерфейса — в фоне при запуске; скачанный применится со следующего запуска. */
    private fun startUiBundleRefresh() {
        val version = try {
            context.packageManager.getPackageInfo(context.packageName, 0).versionName ?: ""
        } catch (_: Exception) { "" }
        Thread {
            try {
                val result = pyModule("mobile_bridge").callAttr("ui_bundle_refresh", BASE_URL,
                    UiBundleAssets.root(context).absolutePath, version).toString()
                android.util.Log.i("WebBridge", "интерфейс с сервера: $result")
            } catch (_: Exception) {
                // нет сети — остаётся как было
            }
        }.apply { isDaemon = true; name = "magicsqd-ui-bundle" }.start()
    }

    /** Список «Спасибо вам» для окна «Всё готово» (см. mobile_bridge.supporters_fetch) — в фоне,
     * сбой сети молча даёт пустой ответ (приложение покажет ранее сохранённый список). */
    private fun startSupportersLoad() {
        Thread {
            val resultJson = try {
                pyModule("mobile_bridge").callAttr("supporters_fetch", BASE_URL).toString()
            } catch (e: Exception) {
                "{}"
            }
            pushEvent(JSONObject().put("kind", "supporters_result").put("result", JSONObject(resultJson)))
        }.start()
    }

    private fun pushEvent(event: JSONObject) {
        val js = "window.__onBridgeEvent(${JSONObject.quote(event.toString())})"
        webView.post { webView.evaluateJavascript(js, null) }
    }

    private fun pushAdbLog(line: String) {
        pushEvent(JSONObject().put("kind", "adb_log").put("line", line))
    }

    /** Точечно скачивает files/usb_files выбранной модели (см.
     * content_sync.sync_model_payload) — вызывается перед открытием мастера
     * установки, до install_load_stages. */
    private fun syncModelPayload(modelKey: String) {
        Thread {
            val resultJson = try {
                pyModule("mobile_bridge").callAttr("sync_payload", carsDir, BASE_URL, modelKey).toString()
            } catch (e: Exception) {
                JSONObject().put("error", (e.message ?: "неизвестная ошибка")).toString()
            }
            pushEvent(JSONObject().put("kind", "model_sync_finished").put("result", JSONObject(resultJson)))
        }.start()
    }

    /** «Скачать заранее» (владелец, 2026-10-05): весь пакет модели на телефон, чтобы у машины работать без
     * интернета. Состав и отметка — offline_pack.py (общий с ПК). Состояние кнопки — событием offline_status
     * (манифест с сервера — не в потоке интерфейса), ход — offline_progress (байты), итог — offline_finished. */
    @Volatile private var offlineRunningKey: String? = null

    private fun offlineStatus(modelKey: String) {
        Thread {
            val result = try {
                if (offlineRunningKey == modelKey) JSONObject().put("key", modelKey).put("state", "progress").put("available", true)
                else JSONObject(pyModule("mobile_bridge").callAttr("offline_status", carsDir, BASE_URL, modelKey).toString())
            } catch (e: Exception) {
                JSONObject().put("key", modelKey).put("state", "none").put("available", false)
            }
            pushEvent(result.put("kind", "offline_status"))
        }.start()
    }

    private fun offlineDownload(modelKey: String) {
        synchronized(this) {
            if (offlineRunningKey != null) {
                pushEvent(JSONObject().put("kind", "offline_finished").put("key", modelKey).put("ok", false)
                    .put("error", "Уже скачивается другая модель — дождитесь окончания."))
                return
            }
            offlineRunningKey = modelKey
        }
        Thread {
            val result = try {
                // Платная функция: подписку проверяем по серверу — отметку ставят и снимают в админке
                val cookie = authUserCookie()
                val me = if (cookie == null) null
                    else JSONObject(pyModule("auth_bridge").callAttr("me", AUTH_BASE_URL, cookie).toString())
                if (me != null && me.optBoolean("ok")) {
                    authPrefs().edit().putBoolean("subscriber", me.optBoolean("subscriber", false)).apply()
                }
                if (sessionExpired(me)) {
                    JSONObject().put("ok", false).put("locked", true).put("error", SESSION_EXPIRED_OFFLINE)
                } else if (me == null || !me.optBoolean("ok")) {
                    JSONObject().put("ok", false).put("locked", true)
                        .put("error", if (cookie == null) "" else "Нет связи с сервером — скачать заранее можно, пока есть интернет.")
                } else if (!me.optBoolean("subscriber", false)) {
                    JSONObject().put("ok", false).put("locked", true)
                } else {
                    val sink = DownloadSink(
                        log = { line -> android.util.Log.i("MagicSQD", "offline: $line") },
                        onBytes = { done, total ->
                            pushEvent(JSONObject().put("kind", "offline_progress").put("key", modelKey)
                                .put("done", done).put("total", total))
                        },
                    )
                    JSONObject(pyModule("mobile_bridge").callAttr("offline_download", carsDir, BASE_URL, modelKey, sink).toString())
                }
            } catch (e: Exception) {
                JSONObject().put("ok", false).put("error", e.message ?: "неизвестная ошибка")
            } finally {
                offlineRunningKey = null
            }
            pushEvent(result.put("kind", "offline_finished").put("key", modelKey))
        }.start()
    }

    @Volatile private var catalogRunning = false

    private fun apkCatalogStatus() {
        Thread {
            val result = try {
                if (catalogRunning) JSONObject().put("state", "progress").put("available", true)
                else JSONObject(pyModule("mobile_bridge").callAttr("apk_catalog_status", apkDir, BASE_URL).toString())
            } catch (e: Exception) {
                JSONObject().put("state", "none").put("available", false)
            }
            pushEvent(result.put("kind", "apk_catalog_status"))
        }.start()
    }

    /** Подписка по серверу (её ставят и снимают в админке): null — подписчик, иначе ответ «нельзя» для окна. */
    private fun subscriptionRefusal(offlineError: String, expiredError: String): JSONObject? {
        val cookie = authUserCookie()
        val me = if (cookie == null) null
            else JSONObject(pyModule("auth_bridge").callAttr("me", AUTH_BASE_URL, cookie).toString())
        if (me != null && me.optBoolean("ok")) {
            authPrefs().edit().putBoolean("subscriber", me.optBoolean("subscriber", false)).apply()
        }
        return when {
            sessionExpired(me) -> JSONObject().put("ok", false).put("locked", true).put("error", expiredError)
            me == null || !me.optBoolean("ok") ->
                JSONObject().put("ok", false).put("locked", true).put("error", if (cookie == null) "" else offlineError)
            !me.optBoolean("subscriber", false) -> JSONObject().put("ok", false).put("locked", true)
            else -> null
        }
    }

    private fun apkCatalogDownload() {
        synchronized(this) {
            if (catalogRunning) {
                pushEvent(JSONObject().put("kind", "apk_catalog_finished").put("ok", false)
                    .put("error", "Каталог уже скачивается."))
                return
            }
            catalogRunning = true
        }
        Thread {
            val result = try {
                subscriptionRefusal("Нет связи с сервером — каталог можно скачать, пока есть интернет.",
                    SESSION_EXPIRED_CATALOG) ?: run {
                    val sink = DownloadSink(
                        log = { line -> android.util.Log.i("MagicSQD", "apk catalog: $line") },
                        onBytes = { done, total ->
                            pushEvent(JSONObject().put("kind", "apk_catalog_progress").put("done", done).put("total", total))
                        },
                    )
                    JSONObject(pyModule("mobile_bridge").callAttr("apk_catalog_download", apkDir, BASE_URL, sink).toString())
                }
            } catch (e: Exception) {
                JSONObject().put("ok", false).put("error", e.message ?: "неизвестная ошибка")
            } finally {
                catalogRunning = false
            }
            pushEvent(result.put("kind", "apk_catalog_finished"))
        }.start()
    }

    private fun offlineDelete(modelKey: String) {
        Thread {
            val result = try {
                if (offlineRunningKey == modelKey) JSONObject().put("ok", false).put("error", "Модель ещё скачивается.")
                else JSONObject(pyModule("mobile_bridge").callAttr("offline_delete", carsDir, modelKey).toString())
            } catch (e: Exception) {
                JSONObject().put("ok", false).put("error", e.message ?: "неизвестная ошибка")
            }
            pushEvent(result.put("kind", "offline_deleted").put("key", modelKey))
        }.start()
    }

    /** Общая библиотека приложений (apk/, см. apk_library.py) — список
     * приходит сразу (локальные + известные с сервера, но ещё не скачанные),
     * сами .apk байты качаются только для отмеченных техником (см.
     * ensureApksDownloaded ниже, перед adb_install_apks/usb_run_stage). */
    private val labIconExecutor = java.util.concurrent.Executors.newSingleThreadExecutor()
    private val labIconCache = android.util.LruCache<String, String>(160)
    private var labServerIcons = JSONObject()
    private var labServerIconsUntil = 0L

    private fun serverApkIcon(path: String): String? {
        return try {
            // Строками, а не File.toPath(): его нет до Android 8, а NoSuchMethodError — не Exception, catch ниже его не
            // ловит. Магнитола с Android 7.1.2 падала на каждом значке (лог №13602, 05.11.2026).
            val root = context.filesDir.canonicalPath.trimEnd('/') + "/"
            val file = File(path).canonicalPath
            if (!file.startsWith(root)) return null
            val relative = file.removePrefix(root).replace('\\', '/')
            if (!relative.startsWith("apk/") && !relative.startsWith("cars/")) return null
            if (System.currentTimeMillis() > labServerIconsUntil) {
                // Через Python (content_sync.open_url): с токеном официальной сборки и cookie вошедшего (значки скрытых
                // моделей). Свой запрос отсюда шёл без токена — с закрытым каталогом 403 и заглушки (08.10.2026).
                val icons = pyModule("mobile_bridge").callAttr("apk_icons", BASE_URL).toString()
                if (icons.isEmpty()) throw IllegalStateException("manifest.json недоступен")
                labServerIcons = JSONObject(icons)
                labServerIconsUntil = System.currentTimeMillis() + 300000
            }
            val icon = labServerIcons.optString(relative)
            if (Regex("icons/[0-9a-f]{64}\\.png").matches(icon)) "$BASE_URL/$icon" else null
        } catch (_: Exception) {
            labServerIconsUntil = System.currentTimeMillis() + 20000
            null
        }
    }

    private fun loadLabApkIcon(path: String) {
        labIconExecutor.execute {
            val file = File(path)
            val key = "$path:${file.length()}:${file.lastModified()}"
            val icon = try {
                serverApkIcon(path) ?: labIconCache.get(key) ?: run {
                    if (!file.isFile || file.extension.lowercase() != "apk") return@run null
                    val manager = context.packageManager
                    val info = manager.getPackageArchiveInfo(path, 0)?.applicationInfo ?: return@run null
                    info.sourceDir = path
                    info.publicSourceDir = path
                    val drawable = info.loadIcon(manager)
                    val bitmap = android.graphics.Bitmap.createBitmap(96, 96, android.graphics.Bitmap.Config.ARGB_8888)
                    val canvas = android.graphics.Canvas(bitmap)
                    drawable.setBounds(0, 0, 96, 96)
                    drawable.draw(canvas)
                    val output = java.io.ByteArrayOutputStream()
                    bitmap.compress(android.graphics.Bitmap.CompressFormat.PNG, 100, output)
                    bitmap.recycle()
                    val value = "data:image/png;base64," + android.util.Base64.encodeToString(output.toByteArray(), android.util.Base64.NO_WRAP)
                    labIconCache.put(key, value)
                    value
                }
            } catch (_: Exception) { null }
            pushEvent(JSONObject().put("kind", "apk_icon").put("path", path).put("icon", icon ?: JSONObject.NULL))
        }
    }

    private fun listApks() {
        Thread {
            val resultJson = try {
                pyModule("mobile_bridge").callAttr("list_apks", apkDir, BASE_URL).toString()
            } catch (e: Exception) {
                "[]"
            }
            pushEvent(JSONObject().put("kind", "apk_library_result").put("apks", org.json.JSONArray(resultJson)))
        }.start()
    }

    /** Докачивает те файлы из paths, которых ещё нет на диске — общую
     * библиотеку (apk/) И "свои" файлы конкретной модели (APK apps-этапа,
     * файлы usb-этапа, прикреплённые к adb/actions команды) одинаково, см.
     * apk_library.ensure_apks_downloaded — вызывается перед реальным
     * использованием отмеченных техником/прикреплённых в этапе путей
     * (модель больше не докачивается целиком при открытии, см.
     * mobile_bridge.sync_payload). */
    /** Возвращает имена файлов, которых нет в каталоге сервера (см. apk_library.ensure_apks_downloaded) — тогда
     *  техник видит «нет на сервере», а не «нет интернета» (notOnServerMessage). */
    private fun ensureApksDownloaded(paths: List<String>, progress: ApkDownloadProgress? = null,
                                     sink: DownloadSink? = null): List<String> {
        if (paths.isEmpty()) return emptyList()
        val pathsArr = JSONArray(paths)
        val resultJson = try {
            pyModule("mobile_bridge").callAttr(
                "ensure_apks_downloaded", apkDir, carsDir, BASE_URL, pathsArr.toString(), progress, sink
            ).toString()
        } catch (e: Exception) {
            if (progress == null) return emptyList()
            // Отмена приходит из Python (check_cancelled → progress.checkCancelled()) завёрнутой
            // Chaquopy в PyException, и в лог этапа попадало «java.lang.IllegalStateException:
            // Очередь остановлена…» (лог #584) — отдаём тот же текст без имени Java-класса.
            if (progress.isCancelled()) throw IllegalStateException(ApkDownloadProgress.CANCELLED_MESSAGE)
            throw e
        }
        val result = JSONObject(resultJson)
        val logLines = result.optJSONArray("log") ?: JSONArray()
        for (i in 0 until logLines.length()) pushAdbLog(logLines.getString(i))
        val gone = result.optJSONArray("not_on_server") ?: JSONArray()
        return (0 until gone.length()).map { gone.getString(it) }
    }

    /** Файлов из списка модели нет на сервере — список у программы устарел (модель изменили, пока программа была
     *  открыта; логи №8650–8660: HTTP 404 и окно «Нет интернета»). Текст — для окна user_errors.js «file_not_on_server». */
    private fun notOnServerMessage(names: List<String>): String =
        "Этих файлов нет на сервере: ${names.joinToString(", ")}. Модель изменили — выйдите из неё и откройте " +
            "заново (или перезапустите программу), список приложений обновится."

    /** Докачивает один файл видео-кнопки нав-бара (см. wizard_spec.py:
     * video_file/video_url), если его ещё нет на диске, в фоновом потоке —
     * "video_ready" сообщает JS, что можно переходить на video_url (см.
     * ensureApksDownloaded/apk_library.ensure_apks_downloaded, тот же общий
     * резолвер путей apk_dir/cars_dir, что и для APK). */
    private fun ensureVideoDownloaded(path: String) {
        Thread {
            ensureApksDownloaded(listOf(path))
            pushEvent(JSONObject().put("kind", "video_ready").put("path", path))
        }.start()
    }

    /** cars/_shared/<folderName>/ целиком (см. mobile_bridge.sync_shared_folder_for)
     * — вызывается прямо перед записью usb-этапа с usb_shared_folder, а не
     * при открытии модели (см. usbRunStage). */
    /** Скачивает cars/_shared/<folderName>/ (mobile_bridge.sync_shared_folder_for). Возвращает, скачался ли комплект
     * весь: true — весь; false — нет (сервер не ответил или часть файлов не пришла); null — не знаем (ошибка самого
     * скачивания). По нему usbRunStage не пишет флешку без комплекта (логи №12893, №12896). */
    private fun syncSharedFolder(folderName: String, sink: DownloadSink? = null): KitSync? {
        if (folderName.isBlank()) return null
        val resultJson = try {
            pyModule("mobile_bridge").callAttr("sync_shared_folder_for", carsDir, BASE_URL, folderName, sink).toString()
        } catch (e: Exception) {
            pushAdbLog("Комплект «$folderName» не скачался: ${e.message ?: e.javaClass.simpleName}")
            return KitSync(serverAnswered = false, missing = null)
        }
        val result = JSONObject(resultJson)
        val logLines = result.optJSONArray("log") ?: JSONArray()
        for (i in 0 until logLines.length()) pushAdbLog(logLines.getString(i))
        val missingNames = result.optJSONArray("missing_names")?.let { arr ->
            (0 until arr.length()).mapNotNull { arr.optString(it).takeIf { s -> s.isNotBlank() } }
        } ?: emptyList()
        return KitSync(
            serverAnswered = result.optBoolean("manifest", true),
            missing = if (result.isNull("missing")) null else result.optInt("missing"),
            missingNames = missingNames,
        )
    }

    /** Итог скачивания комплекта для флешки: ответил ли сервер (что в комплекте должно быть) и сколько файлов не пришло. */
    private data class KitSync(val serverAnswered: Boolean, val missing: Int?, val missingNames: List<String> = emptyList())

    /** Почему флешку с комплектом писать нельзя, или null. Без интернета запись «по-старому» шла без комплекта и
     * кончалась «Этап выполнен успешно» с 0 файлов (Android 1.1.20, Coolray L/G/G2, логи №12893, №12896). Сервер не
     * ответил, но комплект уже лежит на телефоне ЦЕЛИКОМ (без метки .msqd_incomplete) — пишем его, как и раньше. */
    private fun kitNotReady(folderName: String, folder: File?, kit: KitSync?): String? {
        if (folder == null || kit == null) return null
        val internet = "Подключите телефон к интернету (не к Wi-Fi магнитолы) и запустите этап ещё раз."
        val missing = kit.missing ?: 0
        if (missing > 0) {
            val sample = kit.missingNames.take(2).joinToString(", ").let { if (it.isNotBlank()) " ($it)" else "" }
            return "Комплект «$folderName» скачался не весь — не хватает файлов: $missing$sample. $internet"
        }
        if (File(folder, ".msqd_incomplete").exists()) {
            return "Комплект «$folderName» был скачан не полностью, а связи с сервером нет. $internet"
        }
        val hasFiles = folder.isDirectory && folder.walkTopDown().any { it.isFile }
        if (!hasFiles) return "Комплект «$folderName» не скачан — нет связи с сервером. $internet"
        return null
    }

    private fun onBusy() = pushAdbLog("Уже выполняется другая операция — дождись её завершения.")

    /** Ищет ADB-устройство среди подключённых по USB и устанавливает
     * соединение (CNXN+AUTH) — держится в AdbSession между этапами мастера. */
    private fun adbConnect() = runExclusive(::onBusy) {
        val result = AdbSession.connectBlocking(context, ::pushAdbLog, waitForDeviceMs = ADB_USB_WAIT_MS)
        val event = when (result) {
            is AdbHandshakeResult.Connected ->
                JSONObject().put("connected", true).put("banner", result.bannerFromDevice)
            is AdbHandshakeResult.Failed ->
                JSONObject().put("connected", false).put("reason", result.reason)
                    .put("no_device", result.noDevice).put("usb_cause", result.usbCause ?: JSONObject.NULL)
        }
        pushEvent(JSONObject().put("kind", "adb_connect_result").put("result", event))
    }

    /** `adb connect host:port`-аналог (Wi-Fi ADB, см. AdbSession.
     * connectWifiBlocking) — для моделей с `wifi: true` в _wizard_spec.json
     * (см. cars/_shared/wifi_adb.py на desktop). Автопоиск IP (шлюз/скан
     * подсети) НЕ портирован (Windows-специфичный PowerShell) — техник
     * вводит адрес вручную (см. app.js: запрашивает перед подключением). */
    private fun adbConnectWifi(host: String, port: Int) = runExclusive(::onBusy) {
        val result = AdbSession.connectWifiBlocking(host, port, context, ::pushAdbLog)
        val event = when (result) {
            is AdbHandshakeResult.Connected ->
                JSONObject().put("connected", true).put("banner", result.bannerFromDevice)
            is AdbHandshakeResult.Failed ->
                JSONObject().put("connected", false).put("reason", result.reason)
        }
        pushEvent(JSONObject().put("kind", "adb_connect_result").put("result", event))
    }

    /** "telnet"-этап: включает ADB-отладку на магнитоле по telnet (см.
     * TelnetAdb.kt) — НЕ требует предварительного AdbSession.connect,
     * отдельное TCP-соединение на каждую команду. */
    private fun telnetRunStage(args: JSONObject) {
        val stageIndex = args.optInt("index", -1)
        val host = withIpv6Zone(args.getString("host"))
        val commandsArr = args.getJSONArray("commands")
        val commands = (0 until commandsArr.length()).map { commandsArr.getString(it) }
        runExclusive(::onBusy) {
            val result = try {
                installEngine().runTelnetCommands(host, commands)
            } catch (e: Exception) {
                StageRunResult.Failed((e.message ?: "неизвестная ошибка"))
            }
            pushStageResult(stageIndex, result)
        }
    }

    /** Ход переписки с ИИ-чатом (см. assets/js/app.js — рендерится прямо в
     * логе, как и мини-консоль) — сервер (Gemini/Groq) отвечает текстом или
     * предлагает ОДНУ shell-команду; техник подтверждает её перед выполнением
     * (см. chatConfirmCommand). historyJson/recentLogJson уже сериализованы
     * JS-стороной — Chaquopy строкам доверяет проще, чем вложенным объектам. */
    /** Персистентный случайный id (тот же смысл, что и get_or_create_client_id
     * на десктопе, см. app/ping_client.py) — в отличие от desktop, на Android
     * ничего подобного раньше не было вовсе (chat_bridge.py всегда слал
     * client_id="" — см. историю), заводим здесь то же самое хранилище, где
     * уже лежит keep_screen_on. */
    private fun getOrCreateClientId(): String {
        val prefs = context.getSharedPreferences("settings", Context.MODE_PRIVATE)
        prefs.getString("client_id", null)?.let { return it }
        val id = java.util.UUID.randomUUID().toString()
        prefs.edit().putString("client_id", id).apply()
        return id
    }

    /** Лог одной попытки установки (см. server/backend.py: POST
     * /install_log) — вызывается из app.js по завершении/уходу из мастера,
     * только если лог не пустой (была реальная активность). Best-effort,
     * фоновым потоком — ошибка сети тут не должна ничего показывать
     * технику, поэтому результат никуда не пробрасывается событием.
     *
     * Запечатываем в прочную очередь на диске (см. InstallLogQueue.kt)
     * ДО попытки отправки — сбой сети (Wi-Fi ADB — телефон подключён к
     * магнитоле, без интернета) или вылет процесса после этого момента
     * больше не теряет лог целиком, только откладывает его до следующего
     * запуска (см. init{}/startInstallLogRecovery). drainQueue, а не
     * попытка отправить только эту одну запись — заодно опустошает и то,
     * что накопилось раньше, даром: этот поток и так фоновый. */
    private fun installLogSend(brand: String, model: String, modification: String,
                                success: Boolean, logText: String) {
        InstallLogQueue.finalizeToQueue(context.filesDir, "android", brand, model, modification, success, logText)
        Thread {
            InstallLogQueue.drainQueue(context.filesDir, ::sendInstallLogViaChaquopy)
        }.start()
    }

    /** Сама отправка одной записи (см. InstallLogQueue.kt — принимает эту
     * функцию как параметр, чтобы не знать про Chaquopy вообще) — тонкая
     * обёртка над install_log_bridge.send_install_log, платформа внутри него
     * жёстко "android" (первый параметр здесь просто для единообразия сигнатуры
     * с desktop-версией, install_log_bridge его не принимает — не нужен). */
    private fun sendInstallLogViaChaquopy(platform: String, brand: String, model: String, modification: String,
                                           success: Boolean, logText: String): String {
        return try {
            pyModule("install_log_bridge").callAttr(
                "send_install_log", brand, model, modification, success, logText,
                getOrCreateClientId(), INSTALL_LOG_URL, CHAT_KEY,
            ).toString()
        } catch (_: Exception) {
            "{\"ok\":false}"
        }
    }

    /** Необработанные JS-ошибки (см. bridge.js) — пишем в локальный
     * js_errors.log ВСЕГДА (не только при активной сессии установки — как и
     * на desktop, см. app/web/bridge.py:client_log_error), и ДОПОЛНИТЕЛЬНО, с
     * явным маркером, в прочный журнал ТЕКУЩЕЙ сессии, если она сейчас есть
     * (см. InstallLogQueue.appendCurrent) — иначе падение на чистом JS прямо
     * во время установки осталось бы только в локальном файле, недоступном
     * обычному технику, вместо того чтобы уйти на сервер вместе с остальным
     * логом сессии. Если сессии сейчас нет — appendCurrent создаст файл без
     * meta, который просто тихо уберётся следующим startSession/recoverStaleCurrent
     * (см. их докстринги) — ничего не отправится, но и не сломается. */
    private fun clientLogError(message: String, stack: String) {
        try {
            val file = java.io.File(context.filesDir, "js_errors.log")
            val timestamp = java.text.SimpleDateFormat("yyyy-MM-dd HH:mm:ss", java.util.Locale.US).format(java.util.Date())
            file.appendText("$timestamp $message\n")
            if (stack.isNotEmpty()) file.appendText("$stack\n")
            file.appendText("---\n")
        } catch (_: Exception) {
        }
        // Тот же маркер, что на ПК (events.js): ошибка в JS — не вылет, программа работает дальше.
        // CRASH_MARKER («ПРИЛОЖЕНИЕ ЗАВЕРШИЛОСЬ…») — только настоящему падению процесса (MainActivity).
        InstallLogQueue.appendCurrent(
            context.filesDir,
            "=== НЕОБРАБОТАННАЯ ОШИБКА JS: $message ===" + (if (stack.isNotEmpty()) "\n$stack" else ""),
            true,
        )
    }

    /** Вызывается ОДИН раз при старте (см. init{}) — если прошлый запуск не
     * дошёл до штатного installLogSend (вылет процесса/принудительное
     * закрытие) или не смог отправить лог (офлайн), досылаем/дозапоминаем его
     * именно сейчас. Фоновым daemon-потоком — не должно задерживать запуск. */
    private fun startInstallLogRecovery() {
        Thread {
            InstallLogQueue.recoverAndDrainAtStartup(context.filesDir, "android", ::sendInstallLogViaChaquopy) { lastLineAt ->
                ProcessExitNote.describe(context, lastLineAt)
            }
        }.apply { isDaemon = true; name = "magicsqd-install-log-recovery" }.start()
    }

    private fun settingsPrefs() = context.getSharedPreferences("settings", Context.MODE_PRIVATE)

    /** Обращение («Сообщить о проблеме»): brand/model пустые — к работе приложения в целом. Результат уходит
     * событием report_result — в отличие от install_log_send, техник ждёт ответа в окне. Ответ на обращение
     * приходит письмом: вошедшему — на почту аккаунта (сервер берёт её из сессии), остальным — на email из
     * окна (запоминается для следующего обращения). */
    private fun reportSend(brand: String, model: String, reason: String, description: String, email: String) {
        val appVersion = try {
            context.packageManager.getPackageInfo(context.packageName, 0).versionName ?: ""
        } catch (_: Exception) { "" }
        val cookie = authUserCookie()
        val replyEmail = if (cookie != null) "" else email.trim()
        Thread {
            val resultJson = try {
                pyModule("report_bridge").callAttr(
                    "send_report", brand, model, reason, description, appVersion,
                    getOrCreateClientId(), REPORT_URL, CHAT_KEY, replyEmail, cookie ?: "",
                ).toString()
            } catch (e: Exception) {
                JSONObject().put("ok", false).put("error", (e.message ?: "неизвестная ошибка")).toString()
            }
            val result = JSONObject(resultJson)
            if (result.optBoolean("ok") && replyEmail.isNotEmpty()) {
                settingsPrefs().edit().putString("report_email", replyEmail).apply()
            }
            pushEvent(JSONObject().put("kind", "report_result").put("result", result))
        }.start()
    }

    private fun chatSend(historyJson: String, recentLogJson: String, provider: String = "") {
        // Сессия вошедшего — лимит чата по аккаунту, подписчику Boosty без лимита (как на ПК и в reportSend)
        val cookie = authUserCookie() ?: ""
        Thread {
            val resultJson = try {
                pyModule("chat_bridge").callAttr(
                    "send_chat_turn", historyJson, recentLogJson, CHAT_URL, CHAT_KEY, provider, cookie
                ).toString()
            } catch (e: Exception) {
                JSONObject().put("ok", false).put("error", (e.message ?: "неизвестная ошибка")).toString()
            }
            pushEvent(JSONObject().put("kind", "chat_reply").put("reply", JSONObject(resultJson)))
        }.start()
    }

    /** Техник подтвердил команду, предложенную ИИ-чатом — выполняется тем же
     * путём, что и свободный ввод в мини-консоли (adbShellCommand), результат
     * же идёт отдельным событием "chat_command_result" в ленту чата, а не
     * только в общий лог. */
    private fun chatConfirmCommand(command: String) {
        val trimmed = AdbConsoleFormat.stripRedundantPrefix(command)
        if (trimmed.isEmpty()) return
        if (!AdbSession.isConnected) {
            pushAdbLog("ADB не подключён — команда не выполнена: $trimmed")
            pushEvent(JSONObject().put("kind", "chat_command_result")
                .put("command", trimmed).put("output", "ADB не подключён").put("ok", false))
            return
        }
        Thread {
            val (text, ok) = when (val r = AdbSession.shell(trimmed, ::pushAdbLog)) {
                is AdbShellResult.Output -> {
                    val out = r.text.trim()
                    // Перевод ошибки — над самим ответом, а не вместо него (как на ПК: install_api._log_console_result).
                    (AdbConsoleFormat.translateError(out)?.let { "$it\n$out" }
                        ?: AdbConsoleFormat.formatOutput(trimmed, out) ?: out) to true
                }
                is AdbShellResult.Rejected ->
                    (AdbConsoleFormat.translateError(r.reason) ?: "Команда отклонена устройством: ${r.reason}") to false
                is AdbShellResult.Failed ->
                    (AdbConsoleFormat.translateError(r.reason) ?: "Ошибка: ${r.reason}") to false
            }
            pushEvent(JSONObject().put("kind", "chat_command_result")
                .put("command", trimmed).put("output", text).put("ok", ok))
        }.start()
    }

    /** ИИ-мастер («Установка с ИИ», js/ai_phone.js): запрос к серверу (/chat/ai/status|start|turn, python/ai_bridge.py)
     * в фоне — ход сервера бывает до ~35 с, синхронный мост держал бы интерфейс. Ответ — событием ai_reply с тем же id;
     * нет связи — {"network_error": …}: чат копит ввод и повторяет, когда связь вернётся. */
    private fun aiCall(id: String, path: String, payload: String) {
        val cookie = authUserCookie() ?: ""
        Thread {
            val body = try {
                val json = if (path == "start") {
                    // чья это программа — для админки и истории магнитолы (как app/web/api/ai_api.py на ПК)
                    JSONObject(payload.ifEmpty { "{}" })
                        .put("client_id", getOrCreateClientId()).put("platform", "android")
                        .put("app_version", context.packageManager.getPackageInfo(context.packageName, 0).versionName ?: "")
                        .toString()
                } else payload
                JSONObject(pyModule("ai_bridge").callAttr("call", CHAT_URL, path, CHAT_KEY, cookie, json).toString())
            } catch (e: Exception) {
                JSONObject().put("network_error", e.message ?: "неизвестная ошибка")
            }
            pushEvent(JSONObject().put("kind", "ai_reply").put("id", id).put("body", body))
        }.start()
    }

    /** Команда ИИ в shell магнитолы: сначала та же политика, что на ПК и сервере (ai_policy.py: сама — только читающие,
     * во время установки — ничего), потом под общим замком ADB-операций (runExclusive — не вклинится в установку).
     * Итог — событием ai_shell_result. */
    private fun aiShell(id: String, cmd: String, mode: String, busy: Boolean) {
        fun reply(ok: Boolean, output: String) =
            pushEvent(JSONObject().put("kind", "ai_shell_result").put("id", id).put("ok", ok).put("output", output))
        val check = try {
            JSONObject(pyModule("ai_bridge").callAttr("check_shell", cmd, mode, busy).toString())
        } catch (e: Exception) {
            reply(false, "Не выполнено: ${e.message}")
            return
        }
        if (!check.optBoolean("ok")) {
            reply(false, "Не выполнено: ${check.optString("reason")}.")
            return
        }
        val command = check.optString("cmd")
        runExclusive({ reply(false, "Не выполнено: идёт другая операция с магнитолой.") }) {
            if (!AdbSession.isConnected) {
                reply(false, "Магнитола не подключена по ADB.")
                return@runExclusive
            }
            try {
                when (val r = AdbSession.shell(command, {}, AI_SHELL_TIMEOUT_MS)) {
                    is AdbShellResult.Output -> {
                        val text = r.text.trim().ifEmpty { "(пустой вывод)" }
                        reply(true, if (text.length > AI_OUTPUT_LIMIT) text.take(AI_OUTPUT_LIMIT) + "\n…[обрезано, всего ${text.length} символов]" else text)
                    }
                    is AdbShellResult.Rejected -> reply(false, "Команда отклонена устройством: ${r.reason}")
                    is AdbShellResult.Failed -> reply(false, "Ошибка: ${r.reason}")
                }
            } catch (e: AdbLinkLostException) {  // ответ чату — всегда, иначе он ждал бы до таймаута
                AdbSession.markLinkLost()
                reply(false, "Связь с магнитолой оборвалась — переподключитесь.")
            } catch (e: Exception) {
                reply(false, "Ошибка: ${e.javaClass.simpleName}: ${e.message}")
            }
        }
    }

    /** Ручной ввод произвольной shell-команды из развёрнутой карточки лога
     * (см. app.js log-overlay) — не часть DSL-этапа, просто удобство для
     * техника при диагностике на месте. Требует уже установленного
     * ADB-соединения (USB или Wi-Fi — без разницы, AdbSession сам решает). */
    private fun adbShellCommand(command: String) {
        // Эхо введённой команды теперь красиво показывает сама JS-сторона
        // ДО вызова этого моста (см. app.js: onLogCmdRun/logConsoleCommand,
        // тот же приём, что и в desktop-версии) — раньше здесь же дублировался
        // сырой "$ команда", это привело бы к двойному эху.
        val trimmed = AdbConsoleFormat.stripRedundantPrefix(command)
        if (trimmed.isEmpty()) return
        runExclusive(::onBusy) {
            if (!AdbSession.isConnected) {
                pushAdbLog("ADB не подключён — команда не выполнена: $trimmed")
                return@runExclusive
            }
            when (val r = AdbSession.shell(trimmed, ::pushAdbLog)) {
                is AdbShellResult.Output -> if (r.text.isNotBlank()) {
                    val text = r.text.trim()
                    // Перевод ошибки — над самим ответом, а не вместо него: раньше вывод пропадал целиком (лог №1773).
                    pushAdbLog(AdbConsoleFormat.translateError(text)?.let { "$it\n$text" }
                        ?: AdbConsoleFormat.formatOutput(trimmed, text)
                        ?: text)
                }
                is AdbShellResult.Rejected -> pushAdbLog(
                    AdbConsoleFormat.translateError(r.reason) ?: "Команда отклонена устройством: ${r.reason}")
                is AdbShellResult.Failed -> pushAdbLog(
                    AdbConsoleFormat.translateError(r.reason) ?: "Ошибка: ${r.reason}")
            }
        }
    }

    /** Список устройств в сети — НЕ фильтр по шаблону (открытый порт), а
     * реальный список того, что откликнулось (см. NetworkScan.pingSweep /
     * MdnsResolve.scanIpv6Neighbors); mDNS-резолв "android.local" (см.
     * MdnsResolve — реально используемое имя, подтвердил техник: "telnet
     * android.local" из Termux) даёт только РЕКОМЕНДОВАННЫЙ кандидат внутри
     * этого списка, промптHostPicker в app.js сам его подсвечивает. port==23
     * (telnet) — IPv6-соседи по mDNS (там же и zone id "%wlan0", если нужен,
     * см. MdnsResolve), иначе (Wi-Fi ADB) — IPv4 ping-скан + кто держит порт
     * открытым (объединение, а не пересечение — некоторые хосты фильтруют
     * ICMP, но отвечают на TCP, и наоборот). Не через runExclusive — не
     * трогает AdbSession/UsbFlashSession, можно спокойно гонять параллельно
     * с чем угодно ещё. */
    private fun scanHosts(port: Int) {
        Thread {
            val event = JSONObject().put("kind", "network_scan_result").put("port", port)
            if (NetworkScan.wifiNetwork(context) == null) {
                pushAdbLog("Скан сети: не нашёл активное Wi-Fi подключение (телефон подключён к сети магнитолы?).")
            }
            if (port == 23) {
                val ipv6 = try {
                    MdnsResolve.resolveAndroidLocal(context).ipv6
                } catch (e: Exception) {
                    pushAdbLog("Скан сети (android.local, IPv6): ${e.message ?: "неизвестная ошибка"}"); null
                }
                val neighbors = try {
                    MdnsResolve.scanIpv6Neighbors(context)
                } catch (e: Exception) {
                    pushAdbLog("Скан сети (IPv6-соседи): ${e.message ?: "неизвестная ошибка"}"); emptyList()
                }
                val own = NetworkScan.ownAddresses()
                val recommended = ipv6?.takeIf { NetworkScan.withoutZone(it) !in own }
                val hosts = (listOfNotNull(recommended) + neighbors).distinct()
                    .filter { NetworkScan.withoutZone(it) !in own }
                pushAdbLog("Скан сети (telnet, IPv6): найдено ${hosts.size}.")
                event.put("hosts", JSONArray(hosts))
                if (recommended != null) event.put("recommended", recommended)
            } else {
                val mdns = try {
                    MdnsResolve.resolveAndroidLocal(context)
                } catch (e: Exception) {
                    pushAdbLog("Скан сети (android.local, IPv4): ${e.message ?: "неизвестная ошибка"}"); MdnsResolve.Result(null, null)
                }
                val ping = try {
                    NetworkScan.pingSweep(context)
                } catch (e: Exception) {
                    pushAdbLog("Скан сети (ping): ${e.message ?: "неизвестная ошибка"}"); emptyList()
                }
                val portOpen = try {
                    NetworkScan.scanSubnetForPort(context, port)
                } catch (e: Exception) {
                    pushAdbLog("Скан сети (порт $port): ${e.message ?: "неизвестная ошибка"}"); emptyList()
                }
                val own = NetworkScan.ownAddresses()
                val recommended = mdns.ipv4?.takeIf { NetworkScan.withoutZone(it) !in own }
                // Признаки «это магнитола» для окна (LabUI.rankHosts, владелец 02.11.2026: «не подписывает что вот этот
                // самый наиболее вероятный»): у кого открыт порт ADB и кто раздаёт сеть — телефон у точки доступа магнитолы.
                val open = portOpen.filter { NetworkScan.withoutZone(it) !in own }
                val gateway = NetworkScan.wifiGateway(context)?.takeIf { NetworkScan.withoutZone(it) !in own }
                val hosts = (listOfNotNull(recommended) + open + listOfNotNull(gateway) + ping).distinct()
                    .filter { NetworkScan.withoutZone(it) !in own }
                pushAdbLog("Скан сети (Wi-Fi ADB, IPv4): найдено ${hosts.size}" +
                    (if (open.isNotEmpty()) ", порт $port открыт: ${open.joinToString()}" else "") +
                    (if (gateway != null) ", шлюз Wi-Fi: $gateway" else "") + ".")
                event.put("hosts", JSONArray(hosts))
                event.put("open", JSONArray(open))
                if (gateway != null) event.put("gateway", gateway)
                if (recommended != null) event.put("recommended", recommended)
            }
            pushEvent(event)
        }.start()
    }

    /**
     * Ищет актуальный порт "Беспроводной отладки" по mDNS (см.
     * MdnsResolve.resolveAdbTlsConnectEndpoints) — отдельно от scanHosts
     * выше, т.к. не привязан к конкретному "предполагаемому" порту вообще
     * (в отличие от scanSubnetForPort, который проверяет ОДИН заданный
     * порт на всех хостах). Найденные тут host:port подсвечиваются в
     * promptHostPicker отдельно от обычного списка хостов — с уже готовым
     * своим портом, ничего вводить руками не нужно (тот самый "bugjaeger
     * умеет сам перебирать динамические порты" — только не перебором, а
     * через официальный mDNS-анонс этой службы). Не через runExclusive —
     * та же причина, что и у scanHosts.
     */
    private fun scanAdbService() {
        Thread {
            val event = JSONObject().put("kind", "adb_service_scan_result")
            val endpoints = try {
                MdnsResolve.resolveAdbTlsConnectEndpoints(context)
            } catch (e: Exception) {
                pushAdbLog("Скан сети (Беспроводная отладка, mDNS): ${e.message ?: "неизвестная ошибка"}")
                emptyList()
            }
            pushAdbLog("Скан сети (Беспроводная отладка, mDNS): найдено ${endpoints.size}.")
            event.put("endpoints", JSONArray(endpoints.map {
                JSONObject().put("host", it.host).put("port", it.port)
            }))
            pushEvent(event)
        }.start()
    }

    /** Link-local IPv6 (fe80::...) без zone id ("%wlan0") сокет не
     * подключить — техник может вставить голый адрес прямо из вывода
     * "ping6 android.local" в Termux, не зная про зону (см.
     * MdnsResolve.kt — там она уже подставлена автоматически, это же —
     * подстраховка на случай ручного ввода). */
    private fun withIpv6Zone(host: String): String {
        val trimmed = host.trim()
        if (!trimmed.startsWith("fe80", ignoreCase = true) || "%" in trimmed) return trimmed
        val cm = context.getSystemService(Context.CONNECTIVITY_SERVICE) as? android.net.ConnectivityManager
        val wifiNetwork = NetworkScan.wifiNetwork(context) ?: return trimmed
        val ifaceName = cm?.getLinkProperties(wifiNetwork)?.interfaceName ?: return trimmed
        return "$trimmed%$ifaceName"
    }

    private fun installEngine(): InstallEngine = InstallEngine(context, ::pushAdbLog, { requestId, prompt ->
        pushEvent(JSONObject().put("kind", "adb_ask_input").put("requestId", requestId).put("prompt", prompt))
    }, pyBridge())

    /** Kotlin-примитивы для общего Python-кода каталога (PyCtxBridge, py_runner.py): журнал, «Стоп», окна вопросов
     * (со списком вариантов, как ask_choice на ПК), «работа в движении». */
    private fun pyBridge(): PyCtxBridge = PyCtxBridge(
        context, ::pushAdbLog, { labCancelInstall },
        requestAsk = { requestId, prompt, title, choices, allowManual ->
            pushEvent(JSONObject().put("kind", "adb_ask_input").put("requestId", requestId).put("prompt", prompt)
                .put("title", title).put("choices", choices).put("allowManual", allowManual).put("cancellable", true))
        },
        motion = { pkg ->
            if (!MotionOptimize.certReady(context)) syncSharedFolder(MotionOptimize.CERT_FOLDER)
            MotionOptimize.run(context, pkg, installEngine(), { labCancelInstall }, ::pushAdbLog)
        },
        resyncShared = { pyModule("mobile_bridge").callAttr("sync_cars", carsDir, BASE_URL) },
    )

    /** Какие «Доп. действия» исполнять общим Python-кодом каталога (cars/_shared/adb_permissions.py — тот же, что на
     * ПК), а не встроенным Kotlin-портом, решает сервер: content/config/client.json, settings.android_py_actions —
     * список kind. Так действия переводятся по одному после проверки на живой магнитоле и так же откатываются — без
     * выпуска приложения. */
    private fun pyActionEnabled(kind: String): Boolean = try {
        val config = JSONObject(clientConfigFile.readText())
        val kinds = config.optJSONObject("settings")?.optJSONArray("android_py_actions")
        config.optInt("schema") == 1 && kinds != null && (0 until kinds.length()).any { kinds.optString(it) == kind }
    } catch (_: Exception) {
        false
    }

    /** true — действие выполнил общий Python-код; false — делать встроенным способом (не включено сервером или
     * код каталога недоступен: нет модуля, подписи или функции). */
    private fun runPyAction(kind: String, pkg: String): Boolean {
        val function = PY_ACTIONS[kind] ?: return false
        if (!pyActionEnabled(kind)) return false
        labCancelInstall = false
        val r = pyBridge().call("adb_permissions", function, JSONArray().put(pkg))
        if (r.unavailable) {
            pushAdbLog("Общий код каталога недоступен (${r.error}) — делаю встроенным способом.")
            return false
        }
        if (!r.ok) pushAdbLog(if (r.cancelled) r.error else "Не удалось: ${r.error}")
        return true
    }

    /** Исполняет команды одного "adb"-этапа (args.commands — как вернул
     * wizard_spec.parse_commands, args.filesByName — basename -> локальный
     * путь) на фоновом потоке, стримит лог через adb_log, в конце шлёт
     * adb_stage_result. */
    private fun adbRunStage(args: JSONObject) {
        val stageIndex = args.optInt("index", -1)
        val commands = args.getJSONArray("commands")
        val filesByNameObj = args.optJSONObject("filesByName") ?: JSONObject()
        val filesByName = filesByNameObj.keys().asSequence().associateWith { filesByNameObj.getString(it) }
        // Wi-Fi: файлы уже скачаны заранее (adbPrefetchFiles) — в сети магнитолы интернета нет, сверка с
        // сервером только ждала бы таймауты.
        val skipDownload = args.optBoolean("skipDownload", false)
        runExclusive(::onBusy) {
            val result = try {
                if (!AdbSession.isConnected) {
                    StageRunResult.Failed("ADB не подключён — сначала подключись к устройству")
                } else {
                    // Прикреплённые к команде файлы (files/adb_N/... или
                    // files/actions_i_j/..., см. #push/#install) качаются
                    // точечно прямо здесь — модель больше не докачивается
                    // целиком при открытии (см. mobile_bridge.sync_payload).
                    if (!skipDownload) ensureApksDownloaded(filesByName.values.toList())
                    // «Стоп» прошлой операции не должен остановить «#py» этого этапа (PyCtxBridge.isCancelled).
                    labCancelInstall = false
                    installEngine().runAdbCommands(commands, filesByName)
                }
            } catch (e: Exception) {
                StageRunResult.Failed((e.message ?: "неизвестная ошибка"))
            }
            pushStageResult(stageIndex, result)
        }
    }

    /** Wi-Fi: заранее (при показе этапа adb/actions) докачать прикреплённые к нему файлы — при запуске телефон
     * уже в сети магнитолы без интернета. Результат — событие files_prefetched; ошибки не показываются
     * (при запуске обычный путь докачает, что сможет). */
    private fun adbPrefetchFiles(args: JSONObject) {
        val stageIndex = args.optInt("index", -1)
        val arr = args.optJSONArray("paths") ?: JSONArray()
        val paths = (0 until arr.length()).map { arr.getString(it) }
        if (paths.isEmpty()) return
        Thread {
            val ok = try {
                ensureApksDownloaded(paths)
                paths.all { File(it).exists() }
            } catch (_: Exception) { false }
            pushEvent(JSONObject().put("kind", "files_prefetched").put("index", stageIndex).put("ok", ok).put("paths", JSONArray(paths)))
        }.apply { isDaemon = true }.start()
    }

    /** Устанавливает список APK ("apps"-этап — обязательные + отмеченные
     * техником необязательные, JS сам считает итоговый список путей). */
    @Volatile private var labCancelInstall = false
    private fun adbInstallApks(args: JSONObject) {
        val stageIndex = args.optInt("index", -1)
        val pathsArr = args.getJSONArray("apkPaths")
        val paths = (0 until pathsArr.length()).map { pathsArr.getString(it) }
        val preferredMethod = args.optString("appsInstallMethod", "")
        val modelDir = File(args.getString("modelKey"))
        // Путь единственного выбранного GPS-приложения с пометкой «выдавать
        // фиктивное местоположение» (JS передаёт только когда такое ровно одно).
        val mockLocationPath = args.optString("mockLocationPath", "").ifEmpty { null }
        // Wi-Fi ADB: файлы уже скачаны отдельно (adbDownloadApks) — у телефона в сети магнитолы интернета
        // обычно нет, повторная сверка с сервером только ждала бы таймаут.
        val skipDownload = args.optBoolean("skipDownload", false)
        labCancelInstall = false
        AdbEchoStats.reset()
        runExclusive({ pushStageResult(stageIndex, StageRunResult.Failed("Другая операция ещё выполняется")) }) {
            // Что поставлено в этом запуске — в итог этапа для «Откатить в сток» (и при ошибке посреди очереди).
            val engine = installEngine()
            val result = try {
                if (!AdbSession.isConnected) {
                    StageRunResult.Failed("ADB не подключён — сначала подключись к устройству")
                } else {
                    val gone = if (skipDownload) emptyList() else ensureApksDownloaded(paths, ApkDownloadProgress({ path, done, total ->
                        pushApkProgress(stageIndex, path, 0, paths.size, "running", ApkOperationProgress("download", done, total))
                    }, { labCancelInstall }))
                    if (gone.isNotEmpty()) StageRunResult.Failed(notOnServerMessage(gone))
                    else engine.installApksWithProgress(paths, preferredMethod, modelDir, { labCancelInstall },
                        onProgress = { path, completed, total, state ->
                            pushApkProgress(stageIndex, path, completed, total, state)
                        },
                        onDetail = { path, completed, total, detail ->
                            pushApkProgress(stageIndex, path, completed, total, "running", detail)
                        },
                        mockLocationPath = mockLocationPath)
                }
            } catch (e: Exception) {
                StageRunResult.Failed((e.message ?: "неизвестная ошибка"))
            }
            // Штатные «эхо» закрытия каналов от магнитолы (см. readMessageForStream) — одной строкой вместо
            // десятков нечитаемых («Пропускаю чужое сообщение…», лог #374).
            val echoes = AdbEchoStats.take()
            if (echoes > 0) pushAdbLog("Магнитола $echoes раз подтвердила закрытие служебных каналов ADB (CLSE) — это штатно, не ошибка.")
            pushStageResult(stageIndex, result, engine.lastInstalled)
        }
    }

    /** «Откатить в сток» (владелец, 2026-09-25): удалить с магнитолы то, что поставил последний запуск этапа
     *  «Приложения» (args.apps — из его итога, {package, name, path}), в обратном порядке. Ход — теми же
     *  apk_progress с фазой remove (кольцо и очередь окна), итог — событие apps_rollback_result со списками
     *  имён пакетов removed/manual/failed (как desktop app/rollback.py). */
    private fun appsRollback(args: JSONObject) {
        val stageIndex = args.optInt("index", -1)
        val arr = args.optJSONArray("apps") ?: JSONArray()
        val apps = (0 until arr.length()).map { arr.getJSONObject(it) }.reversed()
        // Занято другой операцией — окно отката не должно висеть без итога: сразу «не удалось, повторите».
        val busy = {
            onBusy()
            pushEvent(JSONObject().put("kind", "apps_rollback_result").put("index", stageIndex).put("busy", true)
                .put("removed", JSONArray()).put("manual", JSONArray())
                .put("failed", JSONArray(apps.map { it.optString("package") })).put("not_connected", false))
        }
        runExclusive(busy) {
            val removed = JSONArray()
            val manual = JSONArray()
            val failed = JSONArray()
            if (!AdbSession.isConnected) {
                pushAdbLog("ADB не подключён — откат не выполнен.")
                apps.forEach { failed.put(it.optString("package")) }
                pushEvent(JSONObject().put("kind", "apps_rollback_result").put("index", stageIndex)
                    .put("removed", removed).put("manual", manual).put("failed", failed).put("not_connected", true))
                return@runExclusive
            }
            pushAdbLog("Откат в сток: удаляю приложения, поставленные сейчас (${apps.size}).")
            labCancelInstall = false
            for ((i, app) in apps.withIndex()) {
                val pkg = app.optString("package")
                val name = app.optString("name").ifEmpty { pkg }
                val path = app.optString("path")
                pushApkProgress(stageIndex, path, i, apps.size, "running", ApkOperationProgress("remove"))
                pushAdbLog("Удаляю приложение: $pkg")
                when (val r = rollbackRemove(pkg)) {
                    AdbPermissions.Removal.Removed -> {
                        pushAdbLog("Удалено: $name")
                        removed.put(pkg)
                        pushApkProgress(stageIndex, path, i + 1, apps.size, "done", ApkOperationProgress("remove"))
                    }
                    AdbPermissions.Removal.Blocked -> {
                        pushAdbLog("Не удалось удалить $name: ${AdbPermissions.MANUAL_REMOVAL}")
                        manual.put(pkg)
                        pushApkProgress(stageIndex, path, i + 1, apps.size, "error", ApkOperationProgress("remove"))
                    }
                    is AdbPermissions.Removal.Failed -> {
                        pushAdbLog("Не удалось удалить $name: ${r.reason}")
                        failed.put(pkg)
                        pushApkProgress(stageIndex, path, i + 1, apps.size, "error", ApkOperationProgress("remove"))
                    }
                }
            }
            pushEvent(JSONObject().put("kind", "apps_rollback_result").put("index", stageIndex)
                .put("removed", removed).put("manual", manual).put("failed", failed)
                .put("not_connected", !AdbSession.isConnected))
        }
    }

    /** Удалить один пакет для «Откатить в сток» (с 1.1.2): общим кодом каталога — adb_permissions.remove_for_rollback,
     *  тот же, что на ПК (app/rollback.py), — если сервер перевёл удаление на него (android_py_actions: uninstall_app);
     *  так правки удаления приходят с каталогом. Не включено или кода нет — встроенным способом (AdbPermissions). */
    private fun rollbackRemove(pkg: String): AdbPermissions.Removal {
        if (pyActionEnabled("uninstall_app")) {
            val r = pyBridge().call("adb_permissions", "remove_for_rollback", JSONArray().put(pkg))
            val answer = r.result as? String
            when {
                r.ok && answer == "removed" -> return AdbPermissions.Removal.Removed
                r.ok && answer == "blocked" -> return AdbPermissions.Removal.Blocked
                r.ok && answer != null && answer.startsWith("failed") ->
                    return AdbPermissions.Removal.Failed(answer.substringAfter(":").trim().ifEmpty { "устройство не ответило" })
                !r.ok && !r.unavailable -> return AdbPermissions.Removal.Failed(r.error.ifBlank { "общий код не ответил" })
                else -> pushAdbLog("Общий код каталога недоступен (${r.error.ifBlank { "непонятный ответ" }}) — удаляю встроенным способом.")
            }
        }
        return AdbPermissions.removePackage(pkg, ::pushAdbLog, AdbPermissions.uninstallHelper(context))
    }

    /** Wi-Fi ADB на этапе приложений: сначала СКАЧАТЬ выбранное (пока у телефона есть интернет), и только
     * потом подключаться к магнитоле — в её сети интернета обычно нет. Успех — событие apk_download_done,
     * сбой/остановка — обычный adb_stage_result (тот же путь, что у неудачной установки). */
    private fun adbDownloadApks(args: JSONObject) {
        val stageIndex = args.optInt("index", -1)
        val pathsArr = args.getJSONArray("apkPaths")
        val paths = (0 until pathsArr.length()).map { pathsArr.getString(it) }
        labCancelInstall = false
        runExclusive({ pushStageResult(stageIndex, StageRunResult.Failed("Другая операция ещё выполняется")) }) {
            try {
                pushAdbLog("Wi-Fi ADB: сначала скачиваю приложения — пока есть интернет, потом подключимся к магнитоле.")
                val gone = ensureApksDownloaded(paths, ApkDownloadProgress({ path, done, total ->
                    pushApkProgress(stageIndex, path, 0, paths.size, "running", ApkOperationProgress("download", done, total))
                }, { labCancelInstall }))
                // ensure_apks_downloaded при сбое скачивания только пишет строку в лог — проверяем сами.
                val missing = paths.filter { !File(it).exists() }.map { File(it).name }
                if (gone.isNotEmpty()) {
                    pushStageResult(stageIndex, StageRunResult.Failed(notOnServerMessage(gone)))
                } else if (missing.isNotEmpty()) {
                    pushStageResult(stageIndex, StageRunResult.Failed(
                        "Не удалось скачать: ${missing.joinToString(", ")}. Проверьте интернет (телефон не должен " +
                            "быть в Wi-Fi магнитолы без интернета) и повторите."))
                } else {
                    pushAdbLog("Приложения скачаны. Теперь подключитесь к Wi-Fi магнитолы.")
                    pushEvent(JSONObject().put("kind", "apk_download_done").put("index", stageIndex))
                }
            } catch (e: Exception) {
                pushStageResult(stageIndex, StageRunResult.Failed(e.message ?: "неизвестная ошибка"))
            }
        }
    }

    private fun pushApkProgress(stageIndex: Int, path: String, completed: Int, total: Int,
                                state: String, detail: ApkOperationProgress? = null) {
        val event = JSONObject().put("kind", "apk_progress").put("stage_index", stageIndex)
            .put("path", path).put("completed", completed).put("total", total).put("state", state)
        if (detail != null) {
            event.put("phase", detail.phase).put("determinate", detail.determinate)
            detail.bytesDone?.let { event.put("bytes_done", it) }
            detail.bytesTotal?.let { event.put("bytes_total", it) }
            detail.stepsDone?.let { event.put("steps_done", it) }
            detail.stepsTotal?.let { event.put("steps_total", it) }
        }
        pushEvent(event)
    }

    /** Ищет USB mass storage устройство, запрашивает разрешение и монтирует
     * (БЕЗ форматирования — см. UsbFlashSession) — держится живым между
     * этапами мастера, как AdbSession для ADB. */
    private fun usbConnect() = runExclusive(::onBusy) { connectFlashAndReport() }

    private fun connectFlashAndReport(): UsbConnectOutcome {
        val outcome = UsbFlashSession.connectDetailed(context, ::pushAdbLog)
        val event = when (outcome) {
            is UsbConnectOutcome.Mounted -> JSONObject()
                .put("mounted", true)
                .put("needs_format", false)
                .put("label", outcome.fs.volumeLabel ?: "")
                .put("capacity", outcome.fs.capacity)
            is UsbConnectOutcome.NeedsFormat -> JSONObject()
                .put("mounted", false)
                .put("needs_format", true)
                .put("disk_capacity", outcome.diskBytes)
                .put("reason", outcome.reason)
            is UsbConnectOutcome.Failed -> JSONObject()
                .put("mounted", false)
                .put("needs_format", false)
                .put("reason", outcome.reason)
        }
        pushEvent(JSONObject().put("kind", "usb_connect_result").put("result", event))
        return outcome
    }

    /** Перед каждой операцией с флешкой: если её вынимали (носили в магнитолу) и вставили снова, сессия держит
     * подключение к уже отключённому устройству — запись и чтение на нём падали MAX_RECOVERY_ATTEMPTS, и техник
     * видел «Флешка перестала отвечать», хотя с флешкой всё в порядке (25–26.09: 16 из 19 таких сбоев — на
     * подключении, которое до этого уже поработало, логи #1052, #1106, #1154, #1205). Подключаемся к той, что
     * вставлена сейчас. То же — если в прошлый раз флешка перестала отвечать (UsbFlashSession.broken): на старом
     * подключении запись падала сразу, «0 из 25 файлов за 0 с» (лог №1779). null — флешка готова (или не была
     * подключена — это проверит сама операция). */
    private fun remountIfReplugged(allowNeedsFormat: Boolean = false): String? {
        if (!UsbFlashSession.isAttached) return null
        pushAdbLog(when {
            !UsbFlashSession.isStillAttached(context) -> "Флешку вынимали — подключаюсь к ней заново..."
            UsbFlashSession.broken -> "Флешка перестала отвечать в прошлый раз — подключаюсь к ней заново..."
            else -> return null
        })
        return when (val outcome = connectFlashAndReport()) {
            is UsbConnectOutcome.Mounted -> null
            is UsbConnectOutcome.NeedsFormat -> if (allowNeedsFormat) null else outcome.reason
            is UsbConnectOutcome.Failed -> outcome.reason
        }
    }

    /** Полное переразбиение и форматирование всего накопителя в MBR + FAT32 (см. UsbFlashFormat.kt) — ЗАТИРАЕТ
     * всё содержимое и старые разделы (GPT/EFI/exFAT/NTFS), отдельное явное действие техника. */
    private fun usbFormat(args: JSONObject) {
        val label = args.optString("label", "MAGICSQD")
        runExclusive(::onBusy) {
            val event = try {
                remountIfReplugged(allowNeedsFormat = true)?.let { throw IllegalStateException(it) }
                if (!UsbFlashSession.isAttached) {
                    when (val outcome = connectFlashAndReport()) {
                        is UsbConnectOutcome.Failed -> throw IllegalStateException(outcome.reason)
                        else -> Unit
                    }
                }
                UsbFlashSession.formatDisk(label, ::pushAdbLog).fold(
                    onSuccess = { fs ->
                        JSONObject()
                            .put("success", true)
                            .put("mounted", true)
                            .put("label", fs.volumeLabel ?: "")
                            .put("capacity", fs.capacity)
                    },
                    onFailure = { e -> JSONObject().put("success", false).put("reason", e.message) },
                )
            } catch (e: Exception) {
                JSONObject().put("success", false).put("reason", e.message)
            }
            pushEvent(JSONObject().put("kind", "usb_format_result").put("result", event))
        }
    }

    /** Список файлов, которые запишутся на флешку — вызывается ДО
     * usb_run_stage, чтобы app.js успел показать очередь в кольце прогресса
     * (openStageRun/LabUI.busy) раньше, чем начнётся сама запись. Быстрый,
     * синхронный (только File.length() уже докачанных файлов — см.
     * ensureApksDownloaded в usbRunStage ниже), ничего не запускает —
     * аналог desktop UsbApi.list_items (app/web/api/usb_api.py). Разбор
     * аргументов сознательно продублирован с usbRunStage — общей функции
     * сборки sharedFolderDir/apksDest не заводили ради одной короткой пары
     * строк, а не большого куска логики. */
    private fun usbListItems(args: JSONObject): String {
        val filesArr = args.getJSONArray("files")
        val files = (0 until filesArr.length()).map { filesArr.getString(it) }
        val sharedFolder = args.optString("sharedFolder", "")
        val sharedFolderDir = if (sharedFolder.isNotBlank()) File(carsDir, "_shared/$sharedFolder") else null
        val selectedArr = args.optJSONArray("selectedApks") ?: JSONArray()
        val selectedApks = (0 until selectedArr.length()).map { selectedArr.getString(it) }
        val items = JSONArray()
        val plan = usbPlan(files, sharedFolderDir, selectedApks, args.optString("apksDest", ""), withManifest = false)
        if (plan != null) {
            plan.files.forEach { file ->
                val local = File(file.local)
                items.put(JSONObject().put("name", local.name).put("path", file.local)
                    .put("size", if (local.isFile) local.length() else file.size))
            }
        } else {
            scanUsbStageItems(files, sharedFolderDir, selectedApks).forEach { item ->
                items.put(JSONObject().put("name", item.name).put("path", item.path).put("size", item.size))
            }
        }
        return JSONObject().put("ok", true).put("items", items).toString()
    }

    /** План записи на флешку общим кодом каталога (mobile_bridge.usb_plan → flash_writer.make_plan: серверный
     * cars/_shared/flash_plan.py с подписью или встроенный, владелец 12.10.2026: «делай вынос»). null — не сложился:
     * пишем по-старому (writeUsbStage). withManifest — сверить с сервером (папки комплекта, недокачанное); для
     * usbListItems — нет: вызов синхронный, сеть не трогаем. */
    private fun usbPlan(files: List<String>, sharedFolderDir: File?, selectedApks: List<String>, apksDest: String,
                        withManifest: Boolean): UsbPlan? {
        return try {
            val args = JSONObject().put("files", JSONArray(files)).put("selected_apks", JSONArray(selectedApks))
                .put("apks_dest", apksDest).put("shared", sharedFolderDir?.path ?: JSONObject.NULL)
            val result = JSONObject(pyModule("mobile_bridge").callAttr(
                "usb_plan", context.filesDir.absolutePath, BASE_URL, args.toString(), withManifest).toString())
            val logLines = result.optJSONArray("log") ?: JSONArray()
            for (i in 0 until logLines.length()) pushAdbLog(logLines.getString(i))
            if (!result.optBoolean("ok")) {
                pushAdbLog("Список файлов для флешки не составлен (${result.optString("error")}) — пишу по-старому.")
                return null
            }
            val plan = result.getJSONObject("plan")
            val filesArr = plan.getJSONArray("files")
            fun strings(name: String): List<String> =
                plan.optJSONArray(name)?.let { arr -> (0 until arr.length()).map { arr.getString(it) } } ?: emptyList()
            UsbPlan(
                files = (0 until filesArr.length()).map { i ->
                    val item = filesArr.getJSONObject(i)
                    UsbPlanFile(item.getString("local"), item.getString("dest"), item.optLong("size", 0L))
                },
                localCleanup = strings("local_cleanup"),
                removeOnFlash = strings("remove_on_flash"),
                source = plan.optString("source"),
            )
        } catch (e: Exception) {
            pushAdbLog("Список файлов для флешки не составлен (${e.message ?: e.javaClass.simpleName}) — пишу по-старому.")
            null
        }
    }

    /** Исполняет "usb"-этап: файлы модели (в корень флешки), опционально
     * общая папка cars/_shared/<sharedFolder>/ и выбранные техником
     * необязательные APK (в apksDest) — см. writeUsbStage. */
    private fun usbRunStage(args: JSONObject) {
        val stageIndex = args.optInt("index", -1)
        val filesArr = args.getJSONArray("files")
        val files = (0 until filesArr.length()).map { filesArr.getString(it) }
        val sharedFolder = args.optString("sharedFolder", "")
        val sharedFolderDir = if (sharedFolder.isNotBlank()) File(carsDir, "_shared/$sharedFolder") else null
        val selectedArr = args.optJSONArray("selectedApks") ?: JSONArray()
        val selectedApks = (0 until selectedArr.length()).map { selectedArr.getString(it) }
        val apksDest = args.optString("apksDest", "")
        runExclusive(::onBusy) {
            val result = try {
                val remountError = remountIfReplugged()
                if (remountError != null) {
                    StageRunResult.Failed(remountError)
                } else if (!UsbFlashSession.isMounted) {
                    StageRunResult.Failed("Флешка не подключена — сначала подключись к ней")
                } else {
                    // Файлы этапа (files/usb_files/step_N/...) и отмеченные
                    // техником APK качаются точечно прямо здесь — модель
                    // больше не докачивается целиком при открытии (см.
                    // mobile_bridge.sync_payload). Ход скачивания — сразу в журнал и в кольцо окна записи (см.
                    // DownloadSink): раньше тут было тихо до конца скачивания.
                    val sink = DownloadSink(::pushAdbLog) { done, total ->
                        pushApkProgress(stageIndex, "", 0, 0, "running", ApkOperationProgress("download", done, total))
                    }
                    // План записи общим кодом каталога: папки комплекта — по манифесту сервера (раньше уходили на
                    // флешку файлом со списком папки, логи №529, №5420), файлы — по путям плана. Не сложился —
                    // по-старому.
                    val kit = if (sharedFolder.isNotBlank()) syncSharedFolder(sharedFolder, sink) else null
                    val usbPlan = usbPlan(files, sharedFolderDir, selectedApks, apksDest, withManifest = true)
                    val kitProblem = kitNotReady(sharedFolder, sharedFolderDir, kit)
                    if (kitProblem != null) {
                        sink.finish()
                        pushStageResult(stageIndex, StageRunResult.Failed(kitProblem))
                        return@runExclusive
                    }
                    if (usbPlan != null) {
                        if (usbPlan.source == "server") pushAdbLog("Список файлов для флешки — общим кодом каталога.")
                        usbPlan.localCleanup.forEach { path -> File(path).takeIf { it.isFile }?.delete() }
                        ensureApksDownloaded(usbPlan.files.map { it.local }, sink = sink)
                    } else {
                        ensureApksDownloaded(files + selectedApks, sink = sink)
                    }
                    sink.finish()
                    val planned: List<Long> = usbPlan?.files?.map { File(it.local).length() }
                        ?: scanUsbStageItems(files, sharedFolderDir, selectedApks).map { it.size }
                    // Этапу есть что писать, а записывать нечего — значит, ничего не скачалось: не «успешно» с 0 файлов.
                    if (planned.isEmpty() && (files.isNotEmpty() || sharedFolder.isNotBlank() || selectedApks.isNotEmpty())) {
                        pushStageResult(stageIndex, StageRunResult.Failed("Нечего записывать на флешку — файлы этапа не " +
                            "скачаны. Подключите телефон к интернету (не к Wi-Fi магнитолы) и запустите этап ещё раз."))
                        return@runExclusive
                    }
                    val writeStartedAt = System.currentTimeMillis()
                    var filesWritten = 0
                    // "write" — своя фаза записи на флешку в кольце (progress08.js: «Запись на флешку», под кольцом —
                    // файл и «файл N из M»); раньше шла фазой установки "transfer", и над записью стояло «Передача
                    // приложения».
                    val onWritten = { path: String, bytesDone: Long, bytesTotal: Long, filesDone: Int, filesTotal: Int, state: String ->
                        filesWritten = filesDone
                        pushApkProgress(stageIndex, path, filesDone, filesTotal, state,
                            ApkOperationProgress("write", bytesDone, bytesTotal))
                    }
                    val written = if (usbPlan != null) writeUsbPlan(usbPlan, ::pushAdbLog, onWritten)
                        else writeUsbStage(files, sharedFolderDir, selectedApks, apksDest, ::pushAdbLog, onWritten)
                    val took = DownloadSink.durationText(System.currentTimeMillis() - writeStartedAt)
                    // Способ связи с флешкой в итоге — разбор логов сравнивает по нему libusb и прежний (UsbFlashTransport.kt).
                    val via = UsbFlashSession.transportTitle()
                    pushAdbLog(
                        if (written is StageRunResult.Success) {
                            "Запись на флешку закончена: ${DownloadSink.files(planned.size)}, " +
                                "${DownloadSink.megabytes(planned.sum())} за $took ($via)."
                        } else {
                            "Запись на флешку прервалась: записано $filesWritten из ${DownloadSink.ofFiles(planned.size)} за $took ($via)."
                        }
                    )
                    written
                }
            } catch (e: Exception) {
                StageRunResult.Failed((e.message ?: "неизвестная ошибка"))
            }
            pushStageResult(stageIndex, result)
        }
    }

    /** Доп. шаг ПЕРЕД qrAdbWriteFlag — только для этапов с qr_adb_engineering_menu=true
     * (см. car_generator.py: StepSpec.qr_adb_engineering_menu, сейчас только Haval Jolion
     * 2026/Desay x9h): пишет svengmode.flag, который открывает инженерное меню магнитолы
     * — техник вручную доходит в нём до раздела с QR-кодом, и только тогда обычный
     * svlog.flag (см. qrAdbWriteFlag ниже) срабатывает. */
    private fun qrAdbWritePrepFlag() = runExclusive(::onBusy) {
        val event = try {
            val remountError = remountIfReplugged()
            if (remountError != null) {
                JSONObject().put("ok", false).put("error", remountError)
            } else if (!UsbFlashSession.isMounted) {
                JSONObject().put("ok", false).put("error", "Флешка не подключена — сначала подключите её сверху.")
            } else {
                val flagFile = File(carsDir, "_shared/svengmode.flag")
                if (!flagFile.exists()) {
                    JSONObject().put("ok", false).put(
                        "error", "svengmode.flag не найден — обновите каталог (Настройки → Проверить обновления) и попробуйте снова."
                    )
                } else {
                    writeQrAdbPrepFlag(flagFile, ::pushAdbLog).fold(
                        onSuccess = { JSONObject().put("ok", true) },
                        onFailure = { e -> JSONObject().put("ok", false).put("error", e.message) },
                    )
                }
            }
        } catch (e: Exception) {
            JSONObject().put("ok", false).put("error", e.message ?: "неизвестная ошибка")
        }
        pushEvent(JSONObject().put("kind", "qr_adb_prep_write_result").put("result", event))
    }

    /** Портовая версия "Пароль ADB по QR-коду" (desktop: app/qr_adb_password.py,
     * app/web/api/qr_adb_api.py) — та же флешка/сессия, что и у "usb"-этапа
     * (см. USB_STAGE_TYPES в app.js — qr_adb добавлен туда же, чтобы техник
     * подключал флешку тем же самым баром сверху). Шаг 1 процедуры (или шаг 2 —
     * после qrAdbWritePrepFlag, для qr_adb_engineering_menu=true): */
    private fun qrAdbWriteFlag() = runExclusive(::onBusy) {
        val event = try {
            val remountError = remountIfReplugged()
            if (remountError != null) {
                JSONObject().put("ok", false).put("error", remountError)
            } else if (!UsbFlashSession.isMounted) {
                JSONObject().put("ok", false).put("error", "Флешка не подключена — сначала подключите её сверху.")
            } else {
                val flagFile = File(carsDir, "_shared/svlog.flag")
                if (!flagFile.exists()) {
                    JSONObject().put("ok", false).put(
                        "error", "svlog.flag не найден — обновите каталог (Настройки → Проверить обновления) и попробуйте снова."
                    )
                } else {
                    writeQrAdbFlag(flagFile, ::pushAdbLog).fold(
                        onSuccess = { JSONObject().put("ok", true) },
                        onFailure = { e -> JSONObject().put("ok", false).put("error", e.message) },
                    )
                }
            }
        } catch (e: Exception) {
            JSONObject().put("ok", false).put("error", e.message ?: "неизвестная ошибка")
        }
        pushEvent(JSONObject().put("kind", "qr_adb_write_result").put("result", event))
    }

    /** Шаг 4 процедуры: та же флешка (уже вставленная обратно после «QNX
     * OK» на магнитоле) читается напрямую через libaums (см.
     * readQrAdbBugreportZip), сам расчёт кода — в Python (см.
     * android/.../python/qr_adb_password.py — порт desktop-алгоритма). */
    private fun qrAdbGetPassword() = runExclusive(::onBusy) {
        val event = try {
            val remountError = remountIfReplugged()
            if (remountError != null) {
                JSONObject().put("ok", false).put("error", remountError)
            } else if (!UsbFlashSession.isMounted) {
                JSONObject().put("ok", false).put("error", "Флешка не подключена — сначала подключите её сверху.")
            } else {
                readQrAdbBugreportZip(::pushAdbLog).fold(
                    onSuccess = { bytes ->
                        val zipB64 = android.util.Base64.encodeToString(bytes, android.util.Base64.NO_WRAP)
                        val resultJson = pyModule("qr_adb_password")
                            .callAttr("get_password_from_zip_b64", zipB64).toString()
                        JSONObject(resultJson)
                    },
                    onFailure = { e ->
                        UsbFlashSession.noteFailure(e.message)
                        JSONObject().put("ok", false).put("error", (e.message ?: "неизвестная ошибка"))
                    },
                )
            }
        } catch (e: Exception) {
            UsbFlashSession.noteFailure(e.message)
            JSONObject().put("ok", false).put("error", e.message ?: "неизвестная ошибка")
        }
        // В журнал — только сам факт (тем же каналом, что и остальные ADB-действия, см. pushAdbLog/app.js:
        // onAdbLog). Код и SN больше не пишем: неверные коды объяснились шрифтом и двумя флагами на флешке
        // у Jolion (владелец, 2026-09-24: «можно полностью убрать логирование»).
        if (event.optBoolean("ok", false)) {
            pushAdbLog("QR ADB: пароль получен.")
        } else {
            pushAdbLog("QR ADB: не удалось получить пароль — ${event.optString("error", "неизвестная ошибка")}")
        }
        pushEvent(JSONObject().put("kind", "qr_adb_password_result").put("result", event))
    }

    /** Список установленных пакетов — для модалки выбора приложения перед
     * actionsGrantPermissions/actionsMockLocation ниже (см. app.js:
     * renderActionsStage). Отдельным событием, а не синхронным возвратом из
     * call() — pm list packages идёт через тот же единственный ADB-транспорт,
     * что и всё остальное (runExclusive), не должен блокировать JS-поток. */
    private fun actionsListPackages(thirdPartyOnly: Boolean) = runExclusive({
        onBusy()
        // Ответить и экрану: иначе карточка действия так и висела «Получаем список приложений…» (логи №9428–9955).
        pushEvent(JSONObject().put("kind", "actions_packages_result").put("packages", JSONArray()).put("busy", true))
    }) {
        val packages = if (!AdbSession.isConnected) {
            pushAdbLog("ADB не подключён — команда не выполнена.")
            emptyList()
        } else {
            pyListPackages(thirdPartyOnly) ?: AdbPermissions.listInstalledPackages(thirdPartyOnly, ::pushAdbLog)
        }
        pushEvent(JSONObject().put("kind", "actions_packages_result").put("packages", JSONArray(packages)))
    }

    /** Список пакетов общим Python-кодом (adb_permissions.list_installed_packages), если сервер включил его для
     * "list_packages" (см. pyActionEnabled); null — встроенным способом. */
    private fun pyListPackages(thirdPartyOnly: Boolean): List<String>? {
        if (!pyActionEnabled("list_packages")) return null
        // «Стоп» прошлого этапа здесь ни при чём (как runPyAction): иначе список отвечал «Остановлено пользователем»
        // и шёл встроенным способом (№16826, №17319, №17540 — с 1.1.21).
        labCancelInstall = false
        val r = pyBridge().call("adb_permissions", "list_installed_packages", JSONArray().put(thirdPartyOnly))
        val list = r.result as? JSONArray
        if (!r.ok || list == null) {
            if (r.unavailable) pushAdbLog("Общий код каталога недоступен (${r.error}) — делаю встроенным способом.")
            else pushAdbLog("Не удалось получить список общим кодом каталога: ${r.error} — делаю встроенным способом.")
            return null
        }
        return (0 until list.length()).map { list.optString(it) }.filter { it.isNotBlank() }
    }

    private fun actionsGrantPermissions(pkg: String) = runExclusive(::onBusy) {
        if (!AdbSession.isConnected) { pushAdbLog("ADB не подключён — команда не выполнена."); return@runExclusive }
        if (runPyAction("grant_permissions", pkg)) return@runExclusive
        AdbPermissions.grantAllPermissions(pkg, ::pushAdbLog)
    }

    private fun actionsMockLocation(pkg: String) = runExclusive(::onBusy) {
        if (!AdbSession.isConnected) { pushAdbLog("ADB не подключён — команда не выполнена."); return@runExclusive }
        if (runPyAction("mock_location", pkg)) return@runExclusive
        AdbPermissions.setMockLocationApp(pkg, ::pushAdbLog)
    }

    private fun actionsLaunchActivity(pkg: String) = runExclusive(::onBusy) {
        if (!AdbSession.isConnected) { pushAdbLog("ADB не подключён — команда не выполнена."); return@runExclusive }
        if (runPyAction("launch_activity", pkg)) return@runExclusive
        AdbPermissions.launchMainActivity(pkg, ::pushAdbLog)
    }

    private fun actionsUninstallApp(pkg: String) = runExclusive(::onBusy) {
        if (!AdbSession.isConnected) { pushAdbLog("ADB не подключён — команда не выполнена."); return@runExclusive }
        if (runPyAction("uninstall_app", pkg)) return@runExclusive
        AdbPermissions.uninstallApp(context, pkg, ::pushAdbLog)
    }

    private fun actionsDisableApp(pkg: String) = runExclusive(::onBusy) {
        if (!AdbSession.isConnected) { pushAdbLog("ADB не подключён — команда не выполнена."); return@runExclusive }
        if (runPyAction("disable_app", pkg)) return@runExclusive
        AdbPermissions.disableApp(pkg, ::pushAdbLog)
    }

    private fun actionsEnableApp(pkg: String) = runExclusive(::onBusy) {
        if (!AdbSession.isConnected) { pushAdbLog("ADB не подключён — команда не выполнена."); return@runExclusive }
        if (runPyAction("enable_app", pkg)) return@runExclusive
        AdbPermissions.enableApp(pkg, ::pushAdbLog)
    }

    // «Разрешить работу в движении» — снять APK, пометить distractionOptimized, переподписать, поставить заново
    // (MotionOptimize.kt, порт InstallContext.optimize_for_motion). labCancelInstall — та же «Стоп», что у установки.
    private fun actionsMotionOptimize(pkg: String) = runExclusive(::onBusy) {
        if (!AdbSession.isConnected) { pushAdbLog("ADB не подключён — команда не выполнена."); return@runExclusive }
        labCancelInstall = false
        if (!MotionOptimize.certReady(context)) syncSharedFolder(MotionOptimize.CERT_FOLDER)
        try {
            MotionOptimize.run(context, pkg, installEngine(), { labCancelInstall }, ::pushAdbLog)
        } finally {
            // «Остановить» относится только к этому снятию: иначе следующий список приложений общим кодом тоже
            // получал «Остановлено пользователем» (лог №9308, 24.10.2026).
            labCancelInstall = false
        }
    }

    /** "Добавить свой APK..." на apps/usb-этапах (см. app.js: renderApkTree) —
     * портовый эквивалент desktop stage_wizard.js:pickPersonalApks, но через
     * системный выбор документов (SAF) вместо нативного диалога pywebview:
     * у Android-приложения нет прямого доступа к произвольному пути на
     * диске без разрешения на конкретный файл, поэтому сам выбор идёт через
     * MainActivity (см. pickApksLauncher), а результат (список content://
     * Uri) возвращается сюда через onApksPicked. */
    private fun pickPersonalApks() {
        val launcher = pickApksLauncher
        if (launcher == null) {
            pushEvent(JSONObject().put("kind", "personal_apks_picked").put("apks", JSONArray()))
            return
        }
        launcher(arrayOf("application/vnd.android.package-archive", "application/octet-stream"))
    }

    /** Копирует выбранные через SAF файлы в приватное хранилище приложения
     * (content:// Uri нельзя напрямую передать в File.readBytes(), которым
     * пользуется InstallEngine.installApks) и сообщает JS готовые локальные
     * пути — та же роль, что и у {path, name} из car_pick_files на desktop. */
    fun onApksPicked(uris: List<Uri>) {
        Thread {
            val destDir = File(context.filesDir, "personal_apks").apply { mkdirs() }
            val apks = JSONArray()
            for (uri in uris) {
                val name = queryDisplayName(uri) ?: continue
                val dest = File(destDir, name)
                try {
                    context.contentResolver.openInputStream(uri)?.use { input ->
                        dest.outputStream().use { output -> input.copyTo(output) }
                    } ?: continue
                } catch (e: Exception) {
                    pushAdbLog("Не удалось прочитать $name: ${e.message}")
                    continue
                }
                apks.put(JSONObject().put("path", dest.absolutePath).put("name", name))
            }
            pushEvent(JSONObject().put("kind", "personal_apks_picked").put("apks", apks))
        }.start()
    }

    private fun queryDisplayName(uri: Uri): String? {
        context.contentResolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)?.use { cursor ->
            val col = cursor.getColumnIndex(OpenableColumns.DISPLAY_NAME)
            if (col >= 0 && cursor.moveToFirst()) return cursor.getString(col)
        }
        return uri.lastPathSegment
    }

    private fun pushStageResult(stageIndex: Int, result: StageRunResult, installed: List<InstalledApp> = emptyList()) {
        val resultJson = when (result) {
            StageRunResult.Success -> JSONObject().put("success", true)
            is StageRunResult.Failed -> JSONObject().put("success", false).put("reason", result.reason)
            // Этап пройден, но часть приложений пропущена — успех с честным итогом (окно «Установлено не всё»).
            is StageRunResult.Partial -> JSONObject().put("success", true).put("partial", true).put("message", result.message)
        }
        // Жива ли связь с магнитолой после этапа (AdbSession.isConnected учитывает неудачную запись): app.js
        // показывает «не подключено», и следующий запуск сразу даёт окно «Магнитола не подключена».
        resultJson.put("adb_connected", AdbSession.isConnected)
        // Поставлено в этом запуске — окно итога предлагает «Откатить в сток» (удалить ровно это).
        resultJson.put("installed", JSONArray(installed.map {
            JSONObject().put("package", it.packageName).put("name", it.name).put("path", it.path)
        }))
        pushEvent(JSONObject().put("kind", "adb_stage_result").put("index", stageIndex).put("result", resultJson))
    }
}
