import type { MetadataRoute } from "next";

// iPhones deliver web push only to a site added to the Home Screen as an app, which needs this manifest.
export default function manifest(): MetadataRoute.Manifest {
  return {
    name: "Forkcast",
    short_name: "Forkcast",
    start_url: "/",
    display: "standalone",
    background_color: "#FFFFFF",
    theme_color: "#FF5200",
    icons: [{ src: "/brand/forkcast.png", sizes: "256x256", type: "image/png" }],
  };
}
