import { describe, expect, it } from "vitest";
import { dictionaries, initialLang, translate } from "./i18n";

describe("texts", () => {
  it("every key exists in both languages and is not empty", () => {
    const ru = Object.keys(dictionaries.ru).sort();
    const en = Object.keys(dictionaries.en).sort();
    expect(en).toEqual(ru);
    for (const lang of ["ru", "en"] as const) {
      for (const [key, text] of Object.entries(dictionaries[lang])) {
        expect(text.trim(), `${lang} ${key}`).not.toBe("");
      }
    }
  });

  it("the Russian and English texts differ where they are words", () => {
    const same = Object.keys(dictionaries.ru).filter(
      (k) => dictionaries.ru[k as keyof typeof dictionaries.ru] === dictionaries.en[k as keyof typeof dictionaries.en],
    );
    // "Access State" is the term of ADR-0011 in both languages.
    expect(same.sort()).toEqual(["access.title", "app.title"]);
  });

  it("fills values and picks the language", () => {
    expect(translate("ru", "error.retryAfter", { n: 7 })).toBe("Повторите через 7 с.");
    expect(initialLang(null, "en-US")).toBe("en");
    expect(initialLang(null, "de-DE")).toBe("ru");
    expect(initialLang("en", "ru-RU")).toBe("en");
    expect(initialLang("fr", "ru-RU")).toBe("ru");
  });
});
