import type { Config } from "@netlify/edge-functions";

const CATALOG_URL =
  "https://raw.githubusercontent.com/ameerhajaj36-ui/catalog/main/catalog.json";
const ALLOWED_PREFIX =
  "https://github.com/ameerhajaj36-ui/catalog/releases/download/";
const FALLBACK_APK_URL =
  "https://github.com/ameerhajaj36-ui/catalog/releases/download/tigereasy-v1.4.11/TigerEasy-v1.4.11.apk";

interface CatalogApp {
  id?: string;
  packageName?: string;
  apkUrl?: string;
}

interface CatalogPayload {
  apps?: CatalogApp[];
}

export default async () => {
  let targetUrl = FALLBACK_APK_URL;

  try {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 4000);
    const res = await fetch(`${CATALOG_URL}?t=${Math.floor(Date.now() / 60000)}`, {
      signal: controller.signal,
      headers: { Accept: "application/json" },
    });
    clearTimeout(timer);

    if (res.ok) {
      const data = (await res.json()) as CatalogPayload;
      const app = data.apps?.find(
        (item) =>
          item.id === "tigereasy-app" || item.packageName === "com.tigereasy.app",
      );
      if (app?.apkUrl && app.apkUrl.startsWith(ALLOWED_PREFIX)) {
        targetUrl = app.apkUrl;
      }
    }
  } catch {
    // Keep verified fallback URL so Downloader never fails.
  }

  return new Response(null, {
    status: 302,
    headers: {
      Location: targetUrl,
      "Cache-Control": "public, max-age=60",
    },
  });
};

export const config: Config = {
  path: ["/TigerEasy.apk", "/apk", "/download", "/latest.apk"],
};
