import type { Metadata } from "next";
import type { ReactNode } from "react";

import { Providers } from "./providers";

export const metadata: Metadata = {
  title: "ejobby",
  description: "Distributed background job processing",
};

export default function RootLayout({ children }: { children: ReactNode }) {
  // Chakra v2 cannot be imported from a server component (extendTheme is absent
  // under the react-server condition), so everything Chakra lives in Providers.
  return (
    <html lang="en" suppressHydrationWarning>
      {/* ColorModeScript stamps a chakra-ui-light/dark class on the body before
          React hydrates, so the server markup legitimately differs here. */}
      <body suppressHydrationWarning>
        <Providers>{children}</Providers>
      </body>
    </html>
  );
}
