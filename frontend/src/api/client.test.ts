import { afterEach, vi } from "vitest";
import { ApiError, apiClient } from "./client";

afterEach(() => {
  vi.unstubAllGlobals();
});

function sseResponse(chunks: string[]): Response {
  const encoder = new TextEncoder();
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) {
        controller.enqueue(encoder.encode(chunk));
      }
      controller.close();
    },
  });
  return new Response(stream, {
    status: 200,
    headers: { "Content-Type": "text/event-stream; charset=utf-8" },
  });
}

const ANSWERED = JSON.stringify({
  status: "answered",
  route: "rag",
  answer: "公开资料显示，李老师的研究方向与该问题相关。[c1]",
  teacher_ids: ["teacher_1"],
  citations: [
    {
      citation_id: "c1",
      teacher_id: "teacher_1",
      source_url: "https://example.test/teacher_1",
      title: "李老师主页",
      excerpt: "研究方向包括机器学习。",
      fetched_at: "2026-01-01T00:00:00Z",
    },
  ],
});

async function captureError(promise: Promise<unknown>): Promise<{
  message: string;
  status: number;
  code: string;
  requestId?: string;
}> {
  try {
    await promise;
  } catch (error) {
    if (error instanceof ApiError) {
      return {
        message: error.message,
        status: error.status,
        code: error.code,
        requestId: error.requestId,
      };
    }
    throw error;
  }
  throw new Error("expected the request to fail");
}

describe("HTTP API client", () => {
  it("sends authenticated requests and unwraps the response envelope", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({ request_id: "req_test", data: { user_id: "u1", display_name: "同学" } }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      ),
    );
    vi.stubGlobal("fetch", fetchMock);

    await expect(apiClient.currentUser()).resolves.toEqual({ user_id: "u1", display_name: "同学" });
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/v1/auth/me",
      expect.objectContaining({ credentials: "include" }),
    );
    const request = fetchMock.mock.calls[0][1] as RequestInit;
    expect((request.headers as Record<string, string>)["X-Request-ID"]).toMatch(/^web_/);
  });

  it("serializes question filters as JSON", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({
          request_id: "req_ask",
          data: { status: "insufficient_evidence", answer: "资料不足", teacher_ids: [], citations: [] },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      ),
    );
    vi.stubGlobal("fetch", fetchMock);

    await apiClient.ask({ question: "测试问题", filters: { college: "信息科学与工程学院" } });
    const [url, request] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/api/v1/ask");
    expect(request.credentials).toBe("include");
    expect(JSON.parse(request.body as string)).toEqual({
      question: "测试问题",
      filters: { college: "信息科学与工程学院" },
    });
  });

  it("parses the SSE stream returned by /api/v1/ask", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        sseResponse([
          'event: start\ndata: {"request_id":"req_sse"}\n\n',
          'event: delta\ndata: {"text":"公开"}\n\n',
          `event: done\ndata: ${ANSWERED}\n\n`,
        ]),
      ),
    );

    const answer = await apiClient.ask({ question: "谁研究机器学习？" });
    expect(answer.status).toBe("answered");
    expect(answer.answer).toContain("[c1]");
    expect(answer.teacher_ids).toEqual(["teacher_1"]);
    expect(answer.citations).toHaveLength(1);
  });

  it("forwards start and delta callbacks without changing the final answer", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        sseResponse([
          'event: start\ndata: {"request_id":"req_sse"}\n\n',
          'event: delta\ndata: {"text":"公开"}\n\n',
          'event: delta\ndata: {"text":"资料"}\n\n',
          `event: done\ndata: ${ANSWERED}\n\n`,
        ]),
      ),
    );

    const onStart = vi.fn();
    const deltas: string[] = [];
    const answer = await apiClient.ask(
      { question: "谁研究机器学习？" },
      { onStart, onDelta: (text) => deltas.push(text) },
    );

    expect(onStart).toHaveBeenCalledTimes(1);
    expect(deltas).toEqual(["公开", "资料"]);
    expect(answer.answer).toContain("[c1]");
    expect(answer.teacher_ids).toEqual(["teacher_1"]);
  });

  it("passes the executed route and stored turn id from start to onStart", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        sseResponse([
          'event: start\ndata: {"request_id":"req_sse","route":"general","turn_id":77}\n\n',
          `event: done\ndata: ${JSON.stringify({
            status: "answered",
            route: "general",
            answer: "晚上吃清淡一些。",
            teacher_ids: [],
            citations: [],
          })}\n\n`,
        ]),
      ),
    );

    const onStart = vi.fn();
    const answer = await apiClient.ask({ question: "晚上吃什么？", mode: "general" }, { onStart });

    // 界面文案要按实际执行的链路选：mixed 会被按 rag 执行，不能按请求里的 mode 猜。
    expect(onStart).toHaveBeenCalledWith("general", 77);
    expect(answer.route).toBe("general");
    expect(answer.citations).toEqual([]);
  });

  it("rejects a done payload without route", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        sseResponse([
          'event: start\ndata: {"request_id":"req_sse","route":"rag"}\n\n',
          'event: done\ndata: {"status":"answered","answer":"缺少 route。","teacher_ids":[],"citations":[]}\n\n',
        ]),
      ),
    );

    // route 是契约里的必填字段：缺失说明上游不符合契约，不能当正常答案渲染。
    const failure = await captureError(apiClient.ask({ question: "谁研究机器学习？" }));
    expect(failure.code).toBe("INVALID_RESPONSE");
  });

  it("skips malformed delta payloads instead of failing the stream", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        sseResponse([
          'event: start\ndata: {"request_id":"req_sse"}\n\n',
          "event: delta\ndata: not-json\n\n",
          'event: delta\ndata: {"text":123}\n\n',
          'event: delta\ndata: {"text":""}\n\n',
          `event: done\ndata: ${ANSWERED}\n\n`,
        ]),
      ),
    );

    const deltas: string[] = [];
    const answer = await apiClient.ask({ question: "x" }, { onDelta: (text) => deltas.push(text) });

    expect(deltas).toEqual([]);
    expect(answer.status).toBe("answered");
  });

  it("reassembles an SSE frame split across chunk boundaries", async () => {
    const frame = `event: done\ndata: ${ANSWERED}\n\n`;
    const cut = 24;
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(sseResponse([frame.slice(0, cut), frame.slice(cut)])),
    );

    const answer = await apiClient.ask({ question: "x" });
    expect(answer.status).toBe("answered");
    expect(answer.citations[0].citation_id).toBe("c1");
  });

  it("surfaces a stream-level error event with its code and request id", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        sseResponse([
          'event: start\ndata: {"request_id":"req_err"}\n\n',
          'event: error\ndata: {"code":"UPSTREAM_TIMEOUT","message":"上游超时"}\n\n',
        ]),
      ),
    );

    const failure = await captureError(apiClient.ask({ question: "x" }));
    expect(failure.code).toBe("UPSTREAM_TIMEOUT");
    expect(failure.message).toBe("上游超时");
    expect(failure.requestId).toBe("req_err");
  });

  it("carries the optional output_incomplete flag and rejects a non-boolean", async () => {
    const truncated = JSON.stringify({ ...JSON.parse(ANSWERED), output_incomplete: true });
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        sseResponse([
          'event: start\ndata: {"request_id":"req_cut","route":"rag"}\n\n',
          `event: done\ndata: ${truncated}\n\n`,
        ]),
      ),
    );
    const answer = await apiClient.ask({ question: "x" });
    expect(answer.output_incomplete).toBe(true);

    const malformed = JSON.stringify({ ...JSON.parse(ANSWERED), output_incomplete: "yes" });
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        sseResponse([
          'event: start\ndata: {"request_id":"req_bad","route":"rag"}\n\n',
          `event: done\ndata: ${malformed}\n\n`,
        ]),
      ),
    );
    const failure = await captureError(apiClient.ask({ question: "x" }));
    expect(failure.code).toBe("INVALID_RESPONSE");
  });

  it("rejects a stream that ends without done or error", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        sseResponse([
          'event: start\ndata: {"request_id":"req_cut"}\n\n',
          'event: delta\ndata: {"text":"半句"}\n\n',
        ]),
      ),
    );

    const failure = await captureError(apiClient.ask({ question: "x" }));
    expect(failure.code).toBe("INVALID_RESPONSE");
  });

  it("keeps the HTTP status when the failure happens before the stream starts", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(
          JSON.stringify({ request_id: "req_401", error: { code: "UNAUTHENTICATED", message: "未登录" } }),
          { status: 401, headers: { "Content-Type": "application/json" } },
        ),
      ),
    );

    const failure = await captureError(apiClient.ask({ question: "x" }));
    expect(failure.status).toBe(401);
    expect(failure.code).toBe("UNAUTHENTICATED");
  });
});

/** 可控的 SSE 流：调用方自己决定什么时候推下一块，用来验空闲超时。 */
function openSseResponse() {
  const encoder = new TextEncoder();
  let controller: ReadableStreamDefaultController<Uint8Array> | null = null;
  const stream = new ReadableStream<Uint8Array>({
    start(inner) {
      controller = inner;
    },
  });
  return {
    response: new Response(stream, {
      status: 200,
      headers: { "Content-Type": "text/event-stream; charset=utf-8" },
    }),
    push(text: string) {
      controller?.enqueue(encoder.encode(text));
    },
    close() {
      controller?.close();
    },
    // 真实 fetch 在 signal abort 时会让 body 报错，桩也得照做 ——
    // 否则超时用例永远不会结束（read() 一直挂着）。
    attach(signal?: AbortSignal | null) {
      signal?.addEventListener("abort", () => {
        controller?.error(new DOMException("Aborted", "AbortError"));
      });
    },
  };
}

const PING_FRAME = ": ping" + String.fromCharCode(10) + String.fromCharCode(10);

describe("ask 的等待上限", () => {
  // 契约要求前端不设"整体等待上限"：服务端总预算 75 秒，
  // 客户端若也设一个更短的整体上限，会先掐断连接 —— 用户看到超时，服务端却还在生成。
  it("只要服务端还在发字节（含 : ping 保活）就不掐断", async () => {
    vi.useFakeTimers();
    try {
      const stream = openSseResponse();
      vi.stubGlobal("fetch", vi.fn((_url: string, init?: RequestInit) => {
        stream.attach(init?.signal);
        return Promise.resolve(stream.response);
      }));

      const pending = apiClient.ask({ question: "有哪些老师在研究机器人" });

      // 累计 80 秒，已超过旧的 65 秒整体上限；但每段间隔都在空闲上限内，所以不该被掐断。
      for (let index = 0; index < 4; index += 1) {
        stream.push(PING_FRAME);
        await vi.advanceTimersByTimeAsync(0);
        await vi.advanceTimersByTimeAsync(20_000);
      }

      stream.push(`event: done\ndata: ${ANSWERED}\n\n`);
      stream.close();

      const answer = await pending;
      expect(answer.status).toBe("answered");
    } finally {
      vi.useRealTimers();
    }
  });

  it("长时间收不到任何字节时按超时失败，并提示连接没有响应", async () => {
    vi.useFakeTimers();
    try {
      const stream = openSseResponse();
      vi.stubGlobal("fetch", vi.fn((_url: string, init?: RequestInit) => {
        stream.attach(init?.signal);
        return Promise.resolve(stream.response);
      }));

      const settled = captureError(apiClient.ask({ question: "有哪些老师在研究机器人" }));
      await vi.advanceTimersByTimeAsync(60_000);

      const failure = await settled;
      expect(failure.code).toBe("TIMEOUT");
      expect(failure.message).toContain("连接长时间没有响应");
    } finally {
      vi.useRealTimers();
    }
  });
});


it("streams proposal sections across frame boundaries and resets only the revised section", async () => {
  const onStage = vi.fn(), onDelta = vi.fn();
  const fetchMock = vi.fn().mockResolvedValue(sseResponse([
    'event: progress\ndata: {"stage":"generate"}\n\n: ping\n\n',
    'event: delta\ndata: {"section_id":"background","text":"储',
    '能","reset":true}\n\nevent: delta\ndata: {"section_id":"background","text":"测试"}\n\n',
    'event: progress\ndata: {"stage":"revise"}\n\n',
    'event: delta\ndata: {"section_id":"background","text":"修订稿","reset":true}\n\n',
    'event: done\ndata: {"conversation_id":"p1","draft":{"revision":2},"versions":[]}\n\n',
  ]));
  vi.stubGlobal("fetch", fetchMock);
  const result = await apiClient.generateProposal!("p1", {
    outline_token: "plan", sections: [{title:"自选章节",point:""}], client_turn_id: "id",
  }, { onStage, onDelta, signal: new AbortController().signal });
  expect(onStage.mock.calls).toEqual([["generate"], ["revise"]]);
  expect(onDelta.mock.calls).toEqual([["background", "储能", true], ["background", "测试", false], ["background", "修订稿", true]]);
  expect(result.draft?.revision).toBe(2);
});
