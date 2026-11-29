import type { TFunction } from "i18next";
import { currentLanguage } from "./i18n";
import type { CatalogTranslation } from "./locales/catalog-zh";
import { enumLabel } from "./presentation";
import type { SettingsCatalogEntry } from "./types";

/**
 * Use the Chinese override only in Chinese sessions; i18next's Chinese fallback
 * would otherwise replace the API's English copy in English sessions.
 */
export function catalogText(t: TFunction, entry: SettingsCatalogEntry, field: keyof CatalogTranslation): string {
  if (currentLanguage() !== "zh-CN") {
    return entry[field] ?? "";
  }
  return t(catalogResourceKey(entry.key, field), { defaultValue: entry[field] ?? "" });
}

function catalogResourceKey(entryKey: string, field: keyof CatalogTranslation): string {
  return `catalog.${entryKey}.${field}`;
}

/**
 * Format shared catalog values consistently across Settings and Policy.
 */
export function formatSettingValue(t: TFunction, value: unknown): string {
  if (value === true) {
    return t("common.yes");
  }
  if (value === false) {
    return t("common.no");
  }
  if (value === null || value === undefined || value === "") {
    return t("common.notSet");
  }
  if (Array.isArray(value)) {
    return value.length ? value.join(", ") : t("common.none");
  }
  if (typeof value === "object") {
    // Prefer the localized status over the serialized object when available.
    const status = (value as { status?: unknown }).status;
    if (typeof status === "string") {
      return enumLabel(t, "status", status);
    }
    return JSON.stringify(value);
  }
  return String(value);
}
