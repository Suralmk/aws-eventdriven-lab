import { createRoot } from "react-dom/client";
import "@fontsource-variable/geist";
import "@fontsource-variable/geist-mono";
import "./styles.css";
import App from "./App";

createRoot(document.getElementById("root")!).render(
  // No StrictMode: its double-run effects would log every request twice in the trail.
  <App />,
);
