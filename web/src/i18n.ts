// Texts of the UI in Russian and English (ADR-0022 п. 5): own code, no
// library. The English dictionary has the type of the Russian one, so a key
// missing in one language does not compile; i18n.test.ts checks it again.
import { createContext, useContext } from "react";

export type Lang = "ru" | "en";

const ru = {
  "app.title": "Mimas",
  "app.loading": "Загрузка…",
  "settings.language": "Язык",
  "settings.theme": "Тема",
  "theme.system": "Как в системе",
  "theme.light": "Светлая",
  "theme.dark": "Тёмная",
  "login.title": "Вход в Mimas",
  "login.username": "Имя",
  "login.password": "Пароль",
  "login.submit": "Войти",
  "login.toSetup": "Первый запуск: создать администратора",
  "login.reloaded": "Страница была перезагружена. Войдите снова, чтобы продолжить.",
  "login.recovered": "Пароль заменён. Войдите с новым паролем.",
  "second.title": "Второй шаг входа",
  "second.code": "Код из приложения-аутентификатора (6 цифр)",
  "second.recoveryCode": "Код восстановления",
  "second.submit": "Подтвердить",
  "second.useRecovery": "Нет доступа к приложению: ввести код восстановления",
  "second.useCode": "Ввести код из приложения",
  "second.cancel": "Отменить вход",
  "setup.title": "Первый запуск",
  "setup.intro": "Создайте первого администратора. Токен установки выпускает команда setup-token на сервере панели; он действует один раз.",
  "setup.token": "Токен установки",
  "setup.username": "Имя администратора",
  "setup.password": "Пароль (не короче 15 символов)",
  "setup.submit": "Создать администратора",
  "setup.done": "Администратор создан. Теперь войдите и включите TOTP.",
  "setup.back": "Вернуться ко входу",
  "enroll.title": "Включите вход с кодом TOTP",
  "enroll.intro": "Без TOTP войти нельзя. Отсканируйте QR-код приложением-аутентификатором или введите ключ вручную, затем введите код из приложения.",
  "enroll.qrAlt": "QR-код для приложения-аутентификатора",
  "enroll.secret": "Ключ для ручного ввода",
  "enroll.code": "Код из приложения (6 цифр)",
  "enroll.confirm": "Включить TOTP",
  "codes.title": "Коды восстановления",
  "codes.intro": "Сохраните эти коды в надёжном месте. Каждый код работает один раз, если нет доступа к приложению. Больше они не покажутся.",
  "codes.done": "Я сохранил коды",
  "shell.signedIn": "Вы вошли как",
  "shell.role": "Роль",
  "shell.logout": "Выйти",
  "role.administrator": "Администратор",
  "role.operator": "Оператор",
  "role.read_only": "Только чтение",
  "error.network": "Нет связи с панелью. Проверьте SSH-туннель и повторите.",
  "error.unexpected": "Панель ответила непонятно. Повторите позже.",
  "error.retryAfter": "Повторите через {n} с.",
} as const;

type Key = keyof typeof ru;

const en: Record<Key, string> = {
  "app.title": "Mimas",
  "app.loading": "Loading…",
  "settings.language": "Language",
  "settings.theme": "Theme",
  "theme.system": "As in the system",
  "theme.light": "Light",
  "theme.dark": "Dark",
  "login.title": "Sign in to Mimas",
  "login.username": "Username",
  "login.password": "Password",
  "login.submit": "Sign in",
  "login.toSetup": "First start: create the administrator",
  "login.reloaded": "The page was reloaded. Sign in again to continue.",
  "login.recovered": "The password was replaced. Sign in with the new password.",
  "second.title": "Second step",
  "second.code": "Code from the authenticator app (6 digits)",
  "second.recoveryCode": "Recovery code",
  "second.submit": "Confirm",
  "second.useRecovery": "No access to the app: enter a recovery code",
  "second.useCode": "Enter a code from the app",
  "second.cancel": "Cancel sign-in",
  "setup.title": "First start",
  "setup.intro": "Create the first administrator. The setup token comes from the setup-token command on the panel's server; it works once.",
  "setup.token": "Setup token",
  "setup.username": "Administrator's username",
  "setup.password": "Password (at least 15 characters)",
  "setup.submit": "Create the administrator",
  "setup.done": "The administrator is created. Now sign in and turn on TOTP.",
  "setup.back": "Back to sign-in",
  "enroll.title": "Turn on sign-in with a TOTP code",
  "enroll.intro": "Signing in needs TOTP. Scan the QR code with an authenticator app or type the key in, then enter the code from the app.",
  "enroll.qrAlt": "QR code for the authenticator app",
  "enroll.secret": "Key to type in",
  "enroll.code": "Code from the app (6 digits)",
  "enroll.confirm": "Turn on TOTP",
  "codes.title": "Recovery codes",
  "codes.intro": "Keep these codes somewhere safe. Each works once when the app is not at hand. They are not shown again.",
  "codes.done": "I saved the codes",
  "shell.signedIn": "Signed in as",
  "shell.role": "Role",
  "shell.logout": "Sign out",
  "role.administrator": "Administrator",
  "role.operator": "Operator",
  "role.read_only": "Read-only",
  "error.network": "No connection to the panel. Check the SSH tunnel and try again.",
  "error.unexpected": "The panel gave an unexpected answer. Try again later.",
  "error.retryAfter": "Try again in {n} s.",
};

export const dictionaries: Record<Lang, Record<Key, string>> = { ru, en };

export type TextKey = Key;

export function translate(lang: Lang, key: Key, values?: Record<string, string | number>): string {
  let text = dictionaries[lang][key];
  for (const [name, value] of Object.entries(values ?? {})) {
    text = text.replace(`{${name}}`, String(value));
  }
  return text;
}

export function initialLang(stored: string | null, browser: string | undefined): Lang {
  if (stored === "ru" || stored === "en") {
    return stored;
  }
  return browser?.toLowerCase().startsWith("en") ? "en" : "ru";
}

export const LangContext = createContext<Lang>("ru");

export function useT() {
  const lang = useContext(LangContext);
  return (key: Key, values?: Record<string, string | number>) => translate(lang, key, values);
}

export function useLang(): Lang {
  return useContext(LangContext);
}
