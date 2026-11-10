import type { Metadata, Viewport } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "StepKit",
  description: "Step-by-step assembly guides, one step per screen.",
};

export const viewport: Viewport = {
  width: "device-width",
  initialScale: 1,
  // The page does not zoom; the image does (AC3). A page that pinch-zooms would also
  // produce horizontal scroll at 390px the moment anyone touched it, which is the one
  // thing AC4 forbids.
  maximumScale: 1,
  userScalable: false,
  themeColor: [
    { media: "(prefers-color-scheme: light)", color: "#f6f6f7" },
    { media: "(prefers-color-scheme: dark)", color: "#121212" },
  ],
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  );
}
