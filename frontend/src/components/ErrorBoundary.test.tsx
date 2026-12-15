import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactElement } from "react";
import { ErrorBoundary } from "./ErrorBoundary";

/** 声明成 ReactElement 但从不返回：模拟渲染期抛错。 */
function Boom(): ReactElement {
  throw new Error("渲染期间炸了");
}

describe("ErrorBoundary", () => {
  it("把渲染异常降级成局部提示，而不是留下白屏", () => {
    // React 对渲染期异常会打 console.error，测试里静音，免得污染输出。
    const logged = vi.spyOn(console, "error").mockImplementation(() => undefined);

    render(
      <ErrorBoundary title="问答区出错了">
        <Boom />
      </ErrorBoundary>,
    );

    expect(screen.getByRole("alert")).toBeTruthy();
    expect(screen.getByText("问答区出错了")).toBeTruthy();
    expect(screen.getByRole("button", { name: "刷新页面" })).toBeTruthy();
    // 降级 UI 之外还得留下堆栈，否则只剩"白过一次"这种没法排查的线索。
    expect(logged).toHaveBeenCalled();

    logged.mockRestore();
  });

  it("重试后重新渲染子树", async () => {
    const logged = vi.spyOn(console, "error").mockImplementation(() => undefined);
    let shouldThrow = true;

    function Flaky(): ReactElement {
      if (shouldThrow) throw new Error("第一次失败");
      return <p>恢复后的内容</p>;
    }

    const interaction = userEvent.setup();
    render(
      <ErrorBoundary title="出错了">
        <Flaky />
      </ErrorBoundary>,
    );

    expect(screen.getByRole("button", { name: "重试" })).toBeTruthy();
    shouldThrow = false;
    await interaction.click(screen.getByRole("button", { name: "重试" }));

    expect(await screen.findByText("恢复后的内容")).toBeTruthy();

    logged.mockRestore();
  });
});
