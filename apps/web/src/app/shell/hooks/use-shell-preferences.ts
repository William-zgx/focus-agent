import { type CSSProperties, useEffect, useState } from "react";

import {
	COLOR_OPTIONS,
	COLOR_KEY,
	DEFAULT_COLOR_PREFERENCE,
	DEFAULT_LANGUAGE_PREFERENCE,
	DEFAULT_THEME_PREFERENCE,
	LANGUAGE_KEY,
	LANGUAGE_OPTIONS,
	THEME_KEY,
	THEME_OPTIONS,
	SIDEBAR_COLLAPSED_KEY,
	SIDEBAR_WIDTH_KEY,
	clampSidebarWidth,
	getSidebarDefaultWidth,
	getSidebarViewportMax,
	cycleOptionValue,
} from "@/app/shell/app-shell-config";
import type {
	ColorPreference,
	LanguagePreference,
	ThemePreference,
} from "@/app/shell/shell-ui-context";

const MOBILE_SHELL_QUERY = "(max-width: 900px)";

function isMobileShellViewport() {
	return globalThis.window?.matchMedia(MOBILE_SHELL_QUERY).matches ?? false;
}

function readStorage(read: () => string | null): string | null {
	try {
		if (typeof window === "undefined") return null;
		return read();
	} catch {
		return null;
	}
}

function writeStorage(key: string, value: string) {
	try {
		if (typeof window === "undefined") return;
		window.localStorage.setItem(key, value);
	} catch {
		// Preferences remain active in memory when localStorage is unavailable.
	}
}

function readStoredLanguagePreference(): LanguagePreference {
	if (typeof window === "undefined") return DEFAULT_LANGUAGE_PREFERENCE;
	const urlLanguage = new URLSearchParams(window.location.search).get("lang");
	const savedLanguage =
		urlLanguage === "en" || urlLanguage === "zh"
			? urlLanguage
			: readStorage(() => window.localStorage.getItem(LANGUAGE_KEY));
	return savedLanguage === "en" || savedLanguage === "zh"
		? savedLanguage
		: DEFAULT_LANGUAGE_PREFERENCE;
}

function readStoredThemePreference(): ThemePreference {
	const savedTheme = readStorage(() => window.localStorage.getItem(THEME_KEY));
	return savedTheme === "system" ||
		savedTheme === "light" ||
		savedTheme === "dark"
		? savedTheme
		: DEFAULT_THEME_PREFERENCE;
}

function readStoredColorPreference(): ColorPreference {
	const savedColor = readStorage(() => window.localStorage.getItem(COLOR_KEY));
	return savedColor === "white" ||
		savedColor === "blue" ||
		savedColor === "mint" ||
		savedColor === "sunset" ||
		savedColor === "graphite"
		? savedColor
		: DEFAULT_COLOR_PREFERENCE;
}

function readStoredSidebarCollapsed(): boolean {
	const stored = readStorage(() =>
		window.localStorage.getItem(SIDEBAR_COLLAPSED_KEY),
	);
	return isMobileShellViewport() || stored === "1";
}

function readStoredSidebarWidth(): number {
	const rawWidth = Number.parseInt(
		readStorage(() => window.localStorage.getItem(SIDEBAR_WIDTH_KEY)) ?? "",
		10,
	);
	return Number.isFinite(rawWidth)
		? clampSidebarWidth(rawWidth)
		: getSidebarDefaultWidth();
}

export function useShellPreferences() {
	const [languagePreference, setLanguagePreference] =
		useState<LanguagePreference>(readStoredLanguagePreference);
	const [themePreference, setThemePreference] = useState<ThemePreference>(
		readStoredThemePreference,
	);
	const [colorPreference, setColorPreference] = useState<ColorPreference>(
		readStoredColorPreference,
	);
	const [sidebarCollapsed, setSidebarCollapsed] = useState(
		readStoredSidebarCollapsed,
	);
	const [sidebarWidth, setSidebarWidth] = useState(readStoredSidebarWidth);
	const isChineseUi = languagePreference === "zh";
	const shellStyle = {
		"--fa-sidebar-width": `${sidebarWidth}px`,
	} as CSSProperties;

	useEffect(() => {
		if (!isMobileShellViewport()) {
			writeStorage(SIDEBAR_COLLAPSED_KEY, sidebarCollapsed ? "1" : "0");
		}
	}, [sidebarCollapsed]);

	useEffect(() => {
		writeStorage(SIDEBAR_WIDTH_KEY, String(sidebarWidth));
	}, [sidebarWidth]);

	useEffect(() => {
		const media = window.matchMedia(MOBILE_SHELL_QUERY);

		function syncSidebarForViewport() {
			const stored = readStorage(() =>
				window.localStorage.getItem(SIDEBAR_COLLAPSED_KEY),
			);
			setSidebarCollapsed(isMobileShellViewport() || stored === "1");
		}

		function handleResize() {
			setSidebarWidth((value) => clampSidebarWidth(value));
		}

		window.addEventListener("resize", handleResize);
		media.addEventListener("change", syncSidebarForViewport);
		return () => {
			window.removeEventListener("resize", handleResize);
			media.removeEventListener("change", syncSidebarForViewport);
		};
	}, []);

	useEffect(() => {
		writeStorage(LANGUAGE_KEY, languagePreference);
	}, [languagePreference]);

	useEffect(() => {
		writeStorage(THEME_KEY, themePreference);
	}, [themePreference]);

	useEffect(() => {
		writeStorage(COLOR_KEY, colorPreference);
	}, [colorPreference]);

	useEffect(() => {
		const root = document.documentElement;
		const media = window.matchMedia("(prefers-color-scheme: light)");
		const resolvedTheme =
			themePreference === "system"
				? media.matches
					? "light"
					: "dark"
				: themePreference;
		root.dataset.theme = resolvedTheme;
		root.dataset.accent = colorPreference;
		root.lang = languagePreference === "zh" ? "zh-CN" : "en";
		document.body.dataset.uiLanguage = languagePreference;

		function handleMediaChange() {
			if (themePreference !== "system") return;
			root.dataset.theme = media.matches ? "light" : "dark";
		}

		media.addEventListener("change", handleMediaChange);
		return () => {
			media.removeEventListener("change", handleMediaChange);
		};
	}, [themePreference, colorPreference, languagePreference]);

	const selectedLanguage =
		LANGUAGE_OPTIONS.find((option) => option.value === languagePreference) ??
		LANGUAGE_OPTIONS[0];
	const selectedTheme =
		THEME_OPTIONS.find((option) => option.value === themePreference) ??
		THEME_OPTIONS[0];
	const selectedColor =
		COLOR_OPTIONS.find((option) => option.value === colorPreference) ??
		COLOR_OPTIONS[0];

	return {
		languagePreference,
		setLanguagePreference,
		themePreference,
		setThemePreference,
		colorPreference,
		setColorPreference,
		sidebarCollapsed,
		setSidebarCollapsed,
		sidebarWidth,
		setSidebarWidth,
		isChineseUi,
		shellStyle,
		selectedLanguage,
		selectedTheme,
		selectedColor,
		getSidebarViewportMax,
		cycleLanguage: () => {
			setLanguagePreference((value) =>
				cycleOptionValue(value, LANGUAGE_OPTIONS),
			);
		},
		cycleTheme: () => {
			setThemePreference((value) => cycleOptionValue(value, THEME_OPTIONS));
		},
		cycleColor: () => {
			setColorPreference((value) => cycleOptionValue(value, COLOR_OPTIONS));
		},
	};
}
