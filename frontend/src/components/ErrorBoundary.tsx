import { Component, ErrorInfo, ReactNode } from "react";

interface ErrorBoundaryProps {
  children: ReactNode;
  /** 降级提示的标题，用来告诉用户是哪一块出的问题。 */
  title?: string;
}

interface ErrorBoundaryState {
  failed: boolean;
}

/**
 * 渲染错误边界。
 *
 * React 在渲染期间抛出的异常若无人接管，会卸载整棵树 —— 用户看到的就是一片白屏，
 * 而且没有任何线索（刷新之后往往又正常，于是变成"偶发白屏"）。实测踩过一次：
 * 附件引用没有采集时间，`Intl.DateTimeFormat` 对 Invalid Date 抛 RangeError，
 * 整个问答界面直接白掉。
 *
 * 有了边界，这类问题降级成"这一块没显示出来"，其余功能仍可用。
 */
export class ErrorBoundary extends Component<ErrorBoundaryProps, ErrorBoundaryState> {
  state: ErrorBoundaryState = { failed: false };

  static getDerivedStateFromError(): ErrorBoundaryState {
    return { failed: true };
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    // 降级 UI 之外仍要留下堆栈，否则只剩"白过一次"这种无法排查的线索。
    console.error("[LZU ASK] 界面渲染异常", error, info.componentStack);
  }

  private handleRetry = () => {
    this.setState({ failed: false });
  };

  render() {
    if (!this.state.failed) return this.props.children;
    return (
      <div className="render-fallback" role="alert">
        <strong>{this.props.title ?? "界面出错了"}</strong>
        <p>这部分内容没能正常显示，其余功能仍可使用。</p>
        <div className="render-fallback-actions">
          <button type="button" onClick={this.handleRetry}>重试</button>
          <button type="button" onClick={() => window.location.reload()}>刷新页面</button>
        </div>
      </div>
    );
  }
}
