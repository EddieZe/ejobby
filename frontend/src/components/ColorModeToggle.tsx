"use client";

import { IconButton, useColorMode } from "@chakra-ui/react";

/* Inline icons rather than @chakra-ui/icons — one less dependency for two glyphs. */

function MoonIcon() {
  return (
    <svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor">
      <path d="M21.53 15.93c-.16-.27-.61-.69-1.73-.49a8.46 8.46 0 0 1-1.88.13 8.4 8.4 0 0 1-5.91-2.82 8.5 8.5 0 0 1-.4-10.39c.68-.9.28-1.36.1-1.55-.19-.2-.66-.61-1.61-.22a10.2 10.2 0 0 0-6.1 9.36 10.15 10.15 0 0 0 17.4 7.1c.66-.71.36-1.16.13-1.42Z" />
    </svg>
  );
}

function SunIcon() {
  return (
    <svg
      width="16"
      height="16"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      strokeLinecap="round"
    >
      <circle cx="12" cy="12" r="4" />
      <path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41" />
    </svg>
  );
}

export function ColorModeToggle() {
  const { colorMode, toggleColorMode } = useColorMode();
  const goingDark = colorMode === "light";

  return (
    <IconButton
      size="sm"
      variant="ghost"
      onClick={toggleColorMode}
      aria-label={goingDark ? "Switch to dark mode" : "Switch to light mode"}
      title={goingDark ? "Switch to dark mode" : "Switch to light mode"}
      icon={goingDark ? <MoonIcon /> : <SunIcon />}
    />
  );
}
