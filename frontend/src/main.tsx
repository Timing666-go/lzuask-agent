import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { App } from "./App";
import { ErrorBoundary } from "./components/ErrorBoundary";
import "./styles.css";

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    {/* 最外层兜底：任何渲染异常都不该让用户看到一片空白。 */}
    <ErrorBoundary title="页面加载出错">
      <App />
    </ErrorBoundary>
  </StrictMode>,
);
