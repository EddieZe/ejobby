"use client";

import { CacheProvider } from "@chakra-ui/next-js";
import { ChakraProvider, ColorModeScript } from "@chakra-ui/react";
import type { ReactNode } from "react";

import { theme } from "@/theme";

export function Providers({ children }: { children: ReactNode }) {
  return (
    <CacheProvider>
      {/* Emitted at the top of <body> and run before the app paints, so a
          dark-mode user does not see a flash of the light theme on load. */}
      <ColorModeScript initialColorMode={theme.config.initialColorMode} />
      <ChakraProvider theme={theme}>{children}</ChakraProvider>
    </CacheProvider>
  );
}
