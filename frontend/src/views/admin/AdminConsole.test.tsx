import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { adminApi, probeEndpoint, type AdminUser } from "../../api/admin";
import { AdminConsole } from "./AdminConsole";
import { AdminUsersView } from "./AdminUsersView";

const account: AdminUser = {
  user_id: "user_1",
  display_name: "示例账号甲",
  username: "alpha",
  role: "user",
  status: "active",
  created_at: "2026-12-01T10:00:00+08:00",
  updated_at: "2026-12-01T10:00:00+08:00",
  deleted_at: null,
};
const audit = { items: [], limit: 20, offset: 0 };
const reportError = (error: unknown) => String(error);

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
  window.history.replaceState(null, "", "/");
});

it("restores keyboard focus and ignores an older account detail after switching", async () => {
  const other = { ...account, user_id: "user_2", username: "beta", display_name: "示例账号乙" };
  let finishOld!: (account: AdminUser) => void;
  const oldResult = new Promise<AdminUser>((resolve) => { finishOld = resolve; });
  vi.spyOn(adminApi, "listUsers").mockResolvedValue({ items: [account, other], total: 2, limit: 25, offset: 0 });
  vi.spyOn(adminApi, "listAudit").mockResolvedValue(audit);
  const loadDetail = vi.spyOn(adminApi, "getUser").mockImplementation(
    (id) => id === account.user_id ? oldResult : Promise.resolve(other),
  );

  const user = userEvent.setup();
  render(<AdminUsersView currentUserId="admin" onApiError={reportError} onUnauthorized={vi.fn()} />);
  const first = await screen.findByRole("button", { name: account.display_name });
  await user.click(first);

  const drawer = screen.getByRole("dialog", { name: "账号详情" });
  expect(document.activeElement).toBe(within(drawer).getByRole("button", { name: "关闭账号详情" }));
  fireEvent(drawer, new Event("cancel", { cancelable: true }));
  expect(document.activeElement).toBe(first);

  await user.click(screen.getByRole("button", { name: other.display_name }));
  expect(await screen.findByRole("heading", { name: "示例账号乙（beta）" })).toBeTruthy();
  expect(loadDetail.mock.calls[0][1]?.aborted).toBe(true);
  await act(async () => { finishOld(account); });
  expect(screen.queryByRole("heading", { name: "示例账号甲（alpha）" })).toBeNull();
  expect(within(screen.getByRole("dialog")).getByDisplayValue("beta")).toBeTruthy();
});

it("creates an account and changes its password using the administrator's input", async () => {
  vi.spyOn(adminApi, "listUsers").mockResolvedValue({ items: [account], total: 1, limit: 25, offset: 0 });
  vi.spyOn(adminApi, "listAudit").mockResolvedValue(audit);
  vi.spyOn(adminApi, "getUser").mockResolvedValue(account);
  const create = vi.spyOn(adminApi, "createUser").mockResolvedValue(account);
  const reset = vi.spyOn(adminApi, "resetUserPassword").mockResolvedValue(account);
  const user = userEvent.setup();
  render(<AdminUsersView currentUserId="admin" onApiError={(error) => (error as Error).message} onUnauthorized={vi.fn()} />);

  await user.click(screen.getByRole("button", { name: "新增账号" }));
  const form = within(screen.getByRole("dialog", { name: "新增账号" }));
  await user.type(form.getByLabelText("用户名"), account.username);
  await user.type(form.getByLabelText("显示名"), account.display_name);
  await user.click(form.getByRole("button", { name: "确认创建" }));
  expect(form.getByRole("alert").textContent).toBe("密码至少 6 位。");
  expect(create).not.toHaveBeenCalled();
  await user.type(form.getByLabelText(/^密码/), "chosen-password");
  await user.type(form.getByLabelText("确认密码"), "chosen-password");
  await user.click(form.getByRole("button", { name: "确认创建" }));
  expect(create).toHaveBeenCalledWith({
    username: account.username, display_name: account.display_name, role: "user", password: "chosen-password",
  });

  const drawer = within(await screen.findByRole("dialog", { name: "账号详情" }));
  await user.click(await drawer.findByRole("button", { name: "修改密码" }));
  const dialog = within(screen.getByRole("dialog", { name: "修改账号密码" }));
  await user.type(dialog.getByLabelText(/^新密码/), "changed-password");
  const confirmation = dialog.getByLabelText("确认密码");
  await user.type(confirmation, "different-password");
  await user.click(dialog.getByRole("button", { name: "确认修改密码" }));
  expect(dialog.getByRole("alert").textContent).toBe("两次输入的密码不一致。");
  expect(reset).not.toHaveBeenCalled();
  await user.clear(confirmation);
  await user.type(confirmation, "changed-password");
  await user.click(dialog.getByRole("button", { name: "确认修改密码" }));
  expect(reset).toHaveBeenCalledWith(account.user_id, "changed-password");
  expect(await drawer.findByText("密码已修改，旧登录会话已失效。")).toBeTruthy();
  expect(screen.queryByRole("dialog", { name: "修改账号密码" })).toBeNull();
});

it("shows totals while probes are pending and drills down to the combined attachment filter", async () => {
  window.history.replaceState(null, "", "/admin/");
  const administrator = { ...account, role: "admin" as const };
  vi.spyOn(adminApi, "getOverview").mockResolvedValue({
    admin: administrator, active_users: 2, attachment_counts: { queued: 1, indexing: 2 },
    links: { health: "/healthz", readiness: "/readyz", logs: "/ops/logs", performance: "/ops/performance" },
  });
  vi.spyOn(adminApi, "listAudit").mockResolvedValue(audit);
  const list = vi.spyOn(adminApi, "listAttachments").mockResolvedValue({ items: [], total: 0, limit: 25, offset: 0 });
  vi.stubGlobal("fetch", vi.fn((_url, options: RequestInit) => new Promise((_resolve, reject) => {
    options.signal?.addEventListener("abort", () => reject(new DOMException("Cancelled", "AbortError")), { once: true });
  })));

  const user = userEvent.setup();
  render(<AdminConsole user={administrator} onOpenChangePassword={vi.fn()} onLogout={vi.fn()}
    onUnauthorized={vi.fn()} />);
  const activeCard = await screen.findByRole("button", { name: /待处理 \/ 进行中.*3/ });
  expect(screen.getAllByText("检测中")).toHaveLength(2);
  await user.click(activeCard);
  await waitFor(() => expect(list.mock.calls[0][0].phase).toBe("in_progress"));
  expect(window.location.search).toBe("?phase=in_progress");
});

it("reports a health timeout and rejects a successful HTML response", async () => {
  vi.useFakeTimers();
  vi.stubGlobal("fetch", vi.fn((_url, options: RequestInit) => new Promise((_resolve, reject) => {
    options.signal?.addEventListener("abort", () => reject(new DOMException("Cancelled", "AbortError")), { once: true });
  })));
  const result = probeEndpoint("/healthz");
  await vi.advanceTimersByTimeAsync(4_000);
  expect(await result).toMatchObject({ ok: false, status: "检测超时" });

  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("<html>fallback</html>", { status: 200 })));
  expect(await probeEndpoint("/readyz")).toMatchObject({ ok: false, status: "响应无效" });
});
