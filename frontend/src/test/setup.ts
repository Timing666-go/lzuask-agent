import { cleanup } from "@testing-library/react";
import { afterEach } from "vitest";

afterEach(() => {
  cleanup();
  // 历史对话会写 localStorage；不清理的话用例之间会互相污染。
  localStorage.clear();
});
