// The UI's frame: which screen is open, the language and the theme. Routing
// is own code (ADR-0022 п. 3): the sign-in steps follow the session's stage.
import { useCallback, useEffect, useState } from "react";
import { api, ApiError, hasCsrf, type SessionReply, type WhoAmI } from "./api";
import { initialLang, LangContext, translate, type Lang } from "./i18n";
import { CodesScreen, EnrollScreen, LoginScreen, SecondFactorScreen, SetupScreen } from "./screens";
import { Shell } from "./shell";
import { applyTheme, initialTheme, type Theme } from "./theme";
import { ErrorNote } from "./ui";

type Screen =
  | { kind: "loading" }
  | { kind: "failed"; error: unknown }
  | { kind: "login"; notice: "reloaded" | "ended" | null }
  | { kind: "setup" }
  | { kind: "second" }
  | { kind: "enroll" }
  | { kind: "codes"; codes: string[] }
  | { kind: "shell"; me: WhoAmI };

function stored(key: string): string | null {
  try {
    return window.localStorage.getItem(key);
  } catch {
    return null;
  }
}

function store(key: string, value: string) {
  try {
    window.localStorage.setItem(key, value);
  } catch {
    // Private mode: the choice lasts for this page only.
  }
}

export function App() {
  const [lang, setLang] = useState<Lang>(() => initialLang(stored("mimas.lang"), navigator.language));
  const [theme, setTheme] = useState<Theme>(() => initialTheme(stored("mimas.theme")));
  const [screen, setScreen] = useState<Screen>({ kind: "loading" });

  useEffect(() => {
    document.documentElement.lang = lang;
    document.title = translate(lang, "app.title");
    store("mimas.lang", lang);
  }, [lang]);
  useEffect(() => {
    applyTheme(theme);
    store("mimas.theme", theme);
  }, [theme]);

  const toShell = useCallback(async () => {
    try {
      setScreen({ kind: "shell", me: await api.whoami() });
    } catch (error) {
      setScreen({ kind: "failed", error });
    }
  }, []);

  // A page opened with a live cookie has no CSRF token: the token lives
  // only in the page's memory (ADR-0023 п. 15), so the user signs in again.
  useEffect(() => {
    api.whoami().then(
      () => setScreen({ kind: "login", notice: hasCsrf() ? null : "reloaded" }),
      (error) => {
        if (error instanceof ApiError && error.status === 401) {
          setScreen({ kind: "login", notice: null });
        } else {
          setScreen({ kind: "failed", error });
        }
      },
    );
  }, []);

  const afterSession = (s: SessionReply) => {
    switch (s.stage) {
      case "second_factor":
        setScreen({ kind: "second" });
        break;
      case "enrollment":
      case "recovery":
        setScreen({ kind: "enroll" });
        break;
      case "full":
        void toShell();
        break;
    }
  };

  const logout = async (notice: "ended" | null = null) => {
    try {
      await api.logout();
    } catch {
      // The session ends on the server or expires; the page forgets it.
    }
    setScreen({ kind: "login", notice });
  };

  const t = (key: Parameters<typeof translate>[1]) => translate(lang, key);
  return (
    <LangContext.Provider value={lang}>
      <header className="top">
        <span className="brand">{t("app.title")}</span>
        <div className="prefs">
          <label htmlFor="pref-lang">{t("settings.language")}</label>
          <select id="pref-lang" value={lang} onChange={(e) => setLang(e.target.value as Lang)}>
            <option value="ru">Русский</option>
            <option value="en">English</option>
          </select>
          <label htmlFor="pref-theme">{t("settings.theme")}</label>
          <select id="pref-theme" value={theme} onChange={(e) => setTheme(e.target.value as Theme)}>
            <option value="system">{t("theme.system")}</option>
            <option value="light">{t("theme.light")}</option>
            <option value="dark">{t("theme.dark")}</option>
          </select>
        </div>
      </header>
      <main className={screen.kind === "shell" ? "wide" : undefined}>
        {screen.kind === "loading" && <p role="status">{t("app.loading")}</p>}
        {screen.kind === "failed" && <ErrorNote error={screen.error} />}
        {screen.kind === "login" && (
          <LoginScreen
            notice={screen.notice === null ? null : t(screen.notice === "reloaded" ? "login.reloaded" : "login.ended")}
            onSession={afterSession}
            onSetup={() => setScreen({ kind: "setup" })}
          />
        )}
        {screen.kind === "setup" && <SetupScreen onBack={() => setScreen({ kind: "login", notice: null })} />}
        {screen.kind === "second" && <SecondFactorScreen onSession={afterSession} onCancel={() => logout()} />}
        {screen.kind === "enroll" && <EnrollScreen onCodes={(codes) => setScreen({ kind: "codes", codes })} onCancel={() => logout()} />}
        {screen.kind === "codes" && <CodesScreen codes={screen.codes} onDone={toShell} />}
        {screen.kind === "shell" && <Shell me={screen.me} onLogout={() => logout()} onEnded={() => logout("ended")} />}
      </main>
    </LangContext.Provider>
  );
}
