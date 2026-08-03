import { type ThemeConfig, extendTheme } from "@chakra-ui/react";

const config: ThemeConfig = {
  // First visit follows the OS preference; once the user hits the toggle their
  // choice is stored in localStorage and takes over from then on.
  initialColorMode: "system",
  useSystemColorMode: false,
};

export const theme = extendTheme({ config });
