import { lazy, Suspense, useCallback, useEffect, useState, type FormEvent } from "react";
import { apiClient, ApiError } from "./api/client";
import type { ApiClient, AuthMethods, ProjectCard, User } from "./api/types";
import { PRODUCT_NAME, WORKBENCH_NAMES } from "./branding";
import { ErrorBoundary } from "./components/ErrorBoundary";
import { ModalDialog } from "./components/ModalDialog";
import { AskView } from "./views/AskView";
import { DocumentTeachers } from "./views/DocumentTeachers";
import { TeacherDirectory } from "./views/TeacherDirectory";

const TeamView = lazy(() =>
  import("./views/TeamView").then(({ TeamView }) => ({ default: TeamView }))
);
const ChannelView = lazy(() =>
  import("./views/ChannelView").then(({ ChannelView }) => ({ default: ChannelView }))
);
const ProjectView = lazy(() =>
  import("./views/ProjectView").then(({ ProjectView }) => ({ default: ProjectView }))
);
const ProposalView = lazy(() =>
  import("./views/ProposalView").then(({ ProposalView }) => ({ default: ProposalView }))
);
const AdminConsole = lazy(() =>
  import("./views/admin/AdminConsole").then((module) => ({ default: module.AdminConsole }))
);
const AdminLoginScreen = lazy(() =>
  import("./views/admin/AdminConsole").then((module) => ({ default: module.AdminLoginScreen }))
);

function isAdminPath(path: string): boolean {
  return path === "/admin" || path.startsWith("/admin/");
}

type View = keyof typeof WORKBENCH_NAMES;
const workbenches = [
  { id: "ask", example: "哪些老师研究医学影像分割？" },
  { id: "team", example: "已有影像数据，想找算法和临床验证伙伴。" },
  { id: "projects", example: "有哪些还在申报期的智能储能项目？" },
  { id: "proposal", example: "根据项目指南拟大纲，确认后生成方案。" },
  { id: "channel", example: "寻找甘肃能做储能系统中试的企业。" },
] as const;

const navIcons: Record<View, string> = {
  ask: "M3 10a7 7 0 1 0 14 0 7 7 0 1 0-14 0 M15 15l6 6 M8 9a2 2 0 1 0 4 0 2 2 0 1 0-4 0 M6 15q4-6 8 0",
  team: "M5 8a3 3 0 1 0 6 0 3 3 0 1 0-6 0 M2 19a6 5 0 0 1 12 0 M15 5a3 3 0 0 1 0 6 M17 14q5 1 5 5",
  projects: "M3 6a2 2 0 0 1 2-2h5l2.5 3H19a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2Z M3 10h18",
  proposal: "M12 4H5a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2h13a2 2 0 0 0 2-2v-7 M18 3l3 3-10 10-4 1 1-4Z M15 6l3 3",
  channel: "M3 12a3 3 0 1 0 6 0 3 3 0 1 0-6 0 M15 5a3 3 0 1 0 6 0 3 3 0 1 0-6 0 M15 19a3 3 0 1 0 6 0 3 3 0 1 0-6 0 M9 10.5l6-4 M9 13.5l6 4",
  teachers: "M5 5a2 2 0 0 1 2-2h13v18H7a2 2 0 0 1-2-2Z M3 8h4 M3 16h4 M11 9a2 2 0 1 0 4 0 2 2 0 1 0-4 0 M10 16a3 3 0 0 1 6 0",
};

function NavIcon({ view }: { view: View }) {
  return (
    <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor"
      strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d={navIcons[view]} />
    </svg>
  );
}

type Session =
  | { status: "loading" }
  | { status: "guest"; message?: string }
  | { status: "ready"; user: User };

/** 与后端 user.MinPasswordRunes 对齐，用于提交前的即时反馈。 */

/**
 * 探测失败时的兜底：只画表单。
 * 表单是自建部署下唯一进得去的路，而 CAS 未配置时画出按钮只会让人点进 503。
 */
const defaultAuthMethods: AuthMethods = { password: true, cas: false };

interface AppProps {
  api?: ApiClient;
}

function Mark() {
  return (
    <div className="brand">
      <img className="brand-wordmark" src="/lzu-header-wordmark.png" alt="兰州大学" />
    </div>
  );
}

function LoadingScreen() {
  return (
    <main className="session-screen" aria-live="polite">
      <Mark />
      <div className="loading-line"><span /></div>
      <p>正在确认登录状态</p>
    </main>
  );
}

function LoginScreen({
  message,
  methods,
  onLogin,
  onCAS,
}: {
  message?: string;
  methods: AuthMethods;
  onLogin: (username: string, password: string) => Promise<void>;
  onCAS: () => void;
}) {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");
  // error 优先：用户提交失败后，不该被一条更早的外部提示盖回去。
  const notice = error || message || "";

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (submitting) return;
    if (!username.trim() || !password) {
      setError("请填写用户名和密码。");
      return;
    }

    setSubmitting(true);
    setError("");
    try {
      await onLogin(username.trim(), password);
      // 成功时不复位 submitting：本组件马上被卸载，复位只会多一次无意义的重渲染。
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "登录失败，请稍后重试。");
      setSubmitting(false);
    }
  }

  return (
    <main className="login-screen">
      <div className="login-layout">
        <div className="login-card">
          <img className="login-wordmark" src="/lzu-wordmark.png" alt="" />
          <h1 className="login-product-name">{PRODUCT_NAME}</h1>
          {notice && <p className="inline-notice" role="alert">{notice}</p>}

          {methods.password && (
            <form className="login-form" onSubmit={handleSubmit} noValidate>
              <label className="login-field">
                <span className="login-field-label">用户名</span>
                <input
                  name="username"
                  value={username}
                  aria-label="用户名"
                  autoComplete="username"
                  autoFocus
                  disabled={submitting}
                  onChange={(event) => setUsername(event.target.value)}
                />
              </label>
              <label className="login-field">
                <span className="login-field-label">密码</span>
                <input
                  name="password"
                  type="password"
                  value={password}
                  aria-label="密码"
                  autoComplete="current-password"
                  disabled={submitting}
                  onChange={(event) => setPassword(event.target.value)}
                />
              </label>
              <button className="primary-button login-button" type="submit" disabled={submitting}>
                {submitting ? "正在登录…" : "登录"}
                {!submitting && <span aria-hidden="true">→</span>}
              </button>
            </form>
          )}

          {methods.cas && (
            <div className="login-cas">
              <button className="cas-button" type="button" onClick={onCAS} disabled={submitting}>
                使用学校统一身份认证登录
              </button>
              <p className="login-footnote">认证由学校统一身份认证系统完成</p>
            </div>
          )}
        </div>
        <aside className="login-features" aria-labelledby="login-features-title">
          <h2 id="login-features-title">科研协作指南</h2>
          <ul>
            {workbenches.map(({ id, example }) => (
              <li key={id}>
                <NavIcon view={id} />
                <strong>{WORKBENCH_NAMES[id]}</strong>
                <span>{example}</span>
              </li>
            ))}
          </ul>
        </aside>
      </div>
    </main>
  );
}

function ChangePasswordDialog({
  minPasswordLength,
  onClose,
  onSubmit,
}: {
  minPasswordLength: number;
  onClose: () => void;
  onSubmit: (currentPassword: string, newPassword: string) => Promise<void>;
}) {
  const [currentPassword, setCurrentPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (submitting) return;
    if (!currentPassword || !newPassword) {
      setError("请填写当前密码和新密码。");
      return;
    }
    if (newPassword.length < minPasswordLength) {
      setError(`新密码至少 ${minPasswordLength} 位。`);
      return;
    }
    if (newPassword !== confirmPassword) {
      setError("两次输入的新密码不一致。");
      return;
    }

    setSubmitting(true);
    setError("");
    try {
      await onSubmit(currentPassword, newPassword);
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "修改失败，请稍后重试。");
      setSubmitting(false);
    }
  }

  return (
    <ModalDialog className="dialog-card" label="修改密码" onDismiss={submitting ? undefined : onClose}>
      <h2 className="dialog-title">修改密码</h2>
      {error && <p className="inline-notice" role="alert">{error}</p>}
      <form className="login-form" onSubmit={handleSubmit} noValidate>
        <label className="login-field">
          <span className="login-field-label">当前密码</span>
          <input
            type="password"
            value={currentPassword}
            aria-label="当前密码"
            autoComplete="current-password"
            data-initial-focus
            disabled={submitting}
            onChange={(event) => setCurrentPassword(event.target.value)}
          />
        </label>
        <label className="login-field">
          <span className="login-field-label">新密码（至少 {minPasswordLength} 位）</span>
          <input
            type="password"
            value={newPassword}
            aria-label="新密码"
            autoComplete="new-password"
            disabled={submitting}
            onChange={(event) => setNewPassword(event.target.value)}
          />
        </label>
        <label className="login-field">
          <span className="login-field-label">确认新密码</span>
          <input
            type="password"
            value={confirmPassword}
            aria-label="确认新密码"
            autoComplete="new-password"
            disabled={submitting}
            onChange={(event) => setConfirmPassword(event.target.value)}
          />
        </label>
        <p className="dialog-hint">修改成功后当前登录会失效，需要用新密码重新登录。</p>
        <div className="dialog-actions">
          <button className="ghost-button" type="button" onClick={onClose} disabled={submitting}>
            取消
          </button>
          <button className="primary-button" type="submit" disabled={submitting}>
            {submitting ? "正在提交…" : "确认修改"}
          </button>
        </div>
      </form>
    </ModalDialog>
  );
}

export function App({ api = apiClient }: AppProps) {
  const [session, setSession] = useState<Session>({ status: "loading" });
  const [inAdmin, setInAdmin] = useState(() => isAdminPath(window.location.pathname));
  const [view, setView] = useState<View>(() => {
    const section = new URLSearchParams(window.location.search).get("section");
    if (section === "team" && api.recommendTeam) return "team";
    if (section === "channel" && api.searchChannels) return "channel";
    if (section === "projects" && api.searchProjects) return "projects";
    if (section === "proposal" && api.generateProposal) return "proposal";
    return "ask";
  });
  const [teamOpened, setTeamOpened] = useState(view === "team");
  const [documentMode, setDocumentMode] = useState(() =>
    Boolean(api.teacherNotes) && new URLSearchParams(window.location.search).get("section") === "document");
  const [channelOpened, setChannelOpened] = useState(view === "channel");
  const [projectsOpened, setProjectsOpened] = useState(view === "projects");
  const [proposalOpened, setProposalOpened] = useState(view === "proposal");
  const [proposalGuard, setProposalGuard] = useState<"busy" | "dirty" | null>(null);
  const [proposalSeed, setProposalSeed] = useState<{ project: ProjectCard; revision: number }>();
  const [colleges, setColleges] = useState<string[]>([]);
  const [shellMessage, setShellMessage] = useState("");
  // 进入对话后压缩校园横幅，保留板块导航。
  const [conversationActive, setConversationActive] = useState(false);
  const [methods, setMethods] = useState<AuthMethods>(defaultAuthMethods);
  const [passwordOpen, setPasswordOpen] = useState(false);

  useEffect(() => {
    document.title = session.status === "ready" && !inAdmin
      ? WORKBENCH_NAMES[view] + " · " + PRODUCT_NAME
      : PRODUCT_NAME;
  }, [inAdmin, session.status, view]);

  useEffect(() => {
    const syncPath = () => setInAdmin(isAdminPath(window.location.pathname));
    window.addEventListener("popstate", syncPath);
    return () => window.removeEventListener("popstate", syncPath);
  }, []);

  const loadSession = useCallback(async () => {
    setSession({ status: "loading" });
    try {
      const user = await api.currentUser();
      setSession({ status: "ready", user });
    } catch (error) {
      const message = error instanceof ApiError && error.status !== 401 ? error.message : undefined;
      setSession({ status: "guest", message });
    }
  }, [api]);

  useEffect(() => {
    void loadSession();
  }, [loadSession]);

  // 只在未登录时探测登录方式：登录之后这条信息没有任何用途。
  useEffect(() => {
    if (session.status !== "guest" || inAdmin) return;
    let active = true;
    api.authMethods().then(
      (value) => { if (active) setMethods(value); },
      () => { if (active) setMethods(defaultAuthMethods); },
    );
    return () => { active = false; };
  }, [api, session.status, inAdmin]);

  useEffect(() => {
    if (session.status !== "ready" || inAdmin) return;
    let active = true;
    api.listColleges().then(
      (items) => active && setColleges(items),
      (error) => {
        if (active && error instanceof ApiError && error.status === 401) {
          setSession({ status: "guest" });
        }
      },
    );
    return () => { active = false; };
  }, [api, session.status, inAdmin]);

  /**
   * 登录失败时**不切 loading 态** —— 那会卸载登录表单，
   * 用户刚打的用户名密码连同错误提示一起消失，只能从头再输一遍。
   */
  async function handleLogin(username: string, password: string) {
    const user = await api.login(username, password);
    setSession({ status: "ready", user });
  }

  function handleCASLogin() {
    api.loginWithCAS();
  }

  async function handleChangePassword(currentPassword: string, newPassword: string) {
    await api.changePassword(currentPassword, newPassword);
    // 服务端已经作废了这条会话，这里必须回登录页：
    // 留着"已登录"的假象，下一个请求就会以 401 收场，而用户不知道发生了什么。
    setPasswordOpen(false);
    setProposalSeed(undefined);
    setSession({ status: "guest", message: "密码已修改，请用新密码重新登录。" });
  }

  async function handleLogout() {
    setShellMessage("");
    try {
      await api.logout();
      setProposalSeed(undefined);
      setSession({ status: "guest" });
    } catch (error) {
      setShellMessage(error instanceof Error ? error.message : "退出失败，请重试。 ");
    }
  }

  const handleUnauthorized = useCallback(() => {
    setPasswordOpen(false);
    setProposalSeed(undefined);
    setSession({ status: "guest", message: "会话已失效，请重新登录。" });
  }, []);

  function showWorkbench(next: View, documents = documentMode) {
    if (next === "team") setTeamOpened(true);
    if (next === "channel") setChannelOpened(true);
    if (next === "projects") setProjectsOpened(true);
    if (next === "proposal") setProposalOpened(true);
    const address = new URL(window.location.href);
    if (next === "ask" && documents) address.searchParams.set("section", "document");
    else if (next === "projects" || next === "proposal") address.searchParams.set("section", next);
    else if (["projects", "proposal", "document"].includes(address.searchParams.get("section") ?? "")) address.searchParams.delete("section");
    if (address.href !== window.location.href) window.history.replaceState(null, "", address);
    setView(next);
  }

  function draftFromProject(project: ProjectCard) {
    if (proposalGuard === "busy") {
      showWorkbench("proposal");
      return;
    }
    if (proposalGuard === "dirty" && !window.confirm("带入项目会放弃当前方案未保存的修改，确定继续？")) return;
    setProposalSeed(previous => ({ project, revision: (previous?.revision ?? 0) + 1 }));
    showWorkbench("proposal");
  }

  if (session.status === "loading") return <LoadingScreen />;
  if (inAdmin) {
    return (
      <ErrorBoundary title="管理台出错了">
        <Suspense fallback={<LoadingScreen />}>
          {session.status === "guest" ? (
            <AdminLoginScreen message={session.message} onLogin={handleLogin} />
          ) : (
            <>
              {shellMessage && <p className="shell-message" role="alert">{shellMessage}</p>}
              <AdminConsole
                user={session.user}
                onOpenChangePassword={() => setPasswordOpen(true)}
                onLogout={handleLogout}
                onUnauthorized={handleUnauthorized}
              />
              {passwordOpen && (
                <ChangePasswordDialog
                  minPasswordLength={session.user.role === "admin" ? 12 : 6}
                  onClose={() => setPasswordOpen(false)}
                  onSubmit={handleChangePassword}
                />
              )}
            </>
          )}
        </Suspense>
      </ErrorBoundary>
    );
  }
  if (session.status === "guest") {
    return (
      <LoginScreen
        message={session.message}
        methods={methods}
        onLogin={handleLogin}
        onCAS={handleCASLogin}
      />
    );
  }

  const available = {
    ask: true,
    team: Boolean(api.recommendTeam),
    projects: Boolean(api.searchProjects),
    proposal: Boolean(api.generateProposal),
    channel: Boolean(api.searchChannels),
  };
  const askActive = view === "ask";
  const workflowActive = view === "team" || view === "channel" || view === "proposal";
  const shellClass = [
    "app-shell",
    askActive ? "chat-active" : "",
    workflowActive ? "workflow-active" : "",
    askActive && conversationActive ? "chat-expanded" : "",
  ].filter(Boolean).join(" ");

  return (
    <div className={shellClass}>
      <header className="site-header">
        <div className="campus-banner">
          <div className="header-main">
            <Mark />
            <h1 className="product-name">{PRODUCT_NAME}</h1>
            <div className="user-panel">
              <span className="user-name" title={session.user.display_name}>{session.user.display_name}</span>
              <button type="button" onClick={() => setPasswordOpen(true)}>修改密码</button>
              <button type="button" onClick={() => void handleLogout()}>退出登录</button>
            </div>
          </div>
        </div>
        <div className="workbench-bar">
          <nav className="main-nav" aria-label="主要导航">
            {workbenches.map(({ id }) => available[id] && (
              <button key={id} type="button" className="nav-button"
                aria-current={view === id ? "page" : undefined} onClick={() => showWorkbench(id)}>
                <NavIcon view={id} />
                {WORKBENCH_NAMES[id]}
              </button>
            ))}
          </nav>
          <button type="button" className="directory-link" title={WORKBENCH_NAMES.teachers}
            aria-label={WORKBENCH_NAMES.teachers} aria-current={view === "teachers" ? "page" : undefined}
            onClick={() => showWorkbench("teachers")}>
            <NavIcon view="teachers" />
            <span>{WORKBENCH_NAMES.teachers}</span>
          </button>
        </div>
      </header>

      <main className="workspace">
        {session.user.must_change_password && (
          <div className="shell-message warning" role="status">
            <span>当前使用的是管理员分配的初始密码，建议立即修改。</span>
            <button type="button" className="link-button" onClick={() => setPasswordOpen(true)}>
              去修改
            </button>
          </div>
        )}
        {shellMessage && <div className="shell-message" role="alert">{shellMessage}</div>}
        <div className="ask-pane" hidden={view !== "ask"}>
          {api.teacherNotes && (
            <div className="dt-switch" role="group" aria-label="找教师方式">
              {[false, true].map(mode => (
                <button type="button" key={String(mode)} aria-pressed={mode === documentMode}
                  onClick={() => { setDocumentMode(mode); showWorkbench("ask", mode); }}>
                  {mode ? "文档找教师" : "对话找教师"}
                </button>
              ))}
            </div>
          )}
          {api.teacherNotes && <div className="dt-pane" hidden={!documentMode}>
            <ErrorBoundary title="文档标注出错了">
              <DocumentTeachers key={session.user.user_id} api={api} active={askActive && documentMode}
                onUnauthorized={handleUnauthorized} />
            </ErrorBoundary>
          </div>}
          <div className="dt-pane" hidden={documentMode}>
            <ErrorBoundary title="问答区出错了">
              <AskView
                active={askActive && !documentMode}
                api={api}
                colleges={colleges}
                onUnauthorized={handleUnauthorized}
                onConversationChange={setConversationActive}
                userId={session.user.user_id}
              />
            </ErrorBoundary>
          </div>
        </div>
        {view === "teachers" && (
          <ErrorBoundary title="教师目录出错了">
            <TeacherDirectory api={api} colleges={colleges} onUnauthorized={handleUnauthorized} />
          </ErrorBoundary>
        )}
        {api.recommendTeam && teamOpened && (
          <div className="workflow-pane" hidden={view !== "team"}>
            <ErrorBoundary title="组队区出错了">
              <Suspense fallback={<p className="shell-message" role="status">正在打开组团队…</p>}>
                <TeamView api={api} colleges={colleges} onUnauthorized={handleUnauthorized} />
              </Suspense>
            </ErrorBoundary>
          </div>
        )}
        {api.searchChannels && channelOpened && (
          <div className="workflow-pane" hidden={view !== "channel"}>
            <ErrorBoundary title="拓渠道出错了">
              <Suspense fallback={<p className="shell-message" role="status">正在打开拓渠道…</p>}>
                <ChannelView api={api} onUnauthorized={handleUnauthorized} />
              </Suspense>
            </ErrorBoundary>
          </div>
        )}
        {api.searchProjects && projectsOpened && <div hidden={view !== "projects"}>
          <ErrorBoundary title="项目资料区出错了">
            <Suspense fallback={<p className="shell-message" role="status">正在打开接项目…</p>}>
              <ProjectView api={api} onDraft={draftFromProject} onUnauthorized={handleUnauthorized} />
            </Suspense>
          </ErrorBoundary>
        </div>}
        {api.generateProposal && proposalOpened && <div className="workflow-pane" hidden={view !== "proposal"}>
          <ErrorBoundary title="拟方案工作台出错了">
            <Suspense fallback={<p className="shell-message" role="status">正在打开拟方案…</p>}>
              <ProposalView key={proposalSeed?.revision ?? 0} api={api} project={proposalSeed?.project} onGuard={setProposalGuard}
                onUnauthorized={handleUnauthorized} />
            </Suspense>
          </ErrorBoundary>
        </div>}
      </main>

      {passwordOpen && (
        <ChangePasswordDialog
          minPasswordLength={session.user.role === "admin" ? 12 : 6}
          onClose={() => setPasswordOpen(false)}
          onSubmit={handleChangePassword}
        />
      )}
    </div>
  );
}
