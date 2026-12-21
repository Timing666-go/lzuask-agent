import { useRef, useState, type FormEvent } from "react";
import { ApiError } from "../api/client";
import type {
  ApiClient, ChannelArea, ChannelCompany, ChannelLead, ChannelSearchRequest, ChannelSearchResult, ConversationTurn,
} from "../api/types";
import { WorkflowHistory, WorkflowTurns } from "./workflow/WorkflowHistory";
import { WorkflowDropOverlay, WorkflowMaterials } from "./workflow/WorkflowMaterials";
import { useWorkflowSession } from "./workflow/useWorkflowSession";
import "./channel.css";

const groups: { area: ChannelArea; title: string }[] = [
  { area: "opportunity", title: "科研通道" },
  { area: "industry", title: "行业企业" },
  { area: "regional", title: "区域中试" },
];

type PurposeOption = NonNullable<ChannelSearchRequest["purpose"]> | "";

interface ChannelViewProps {
  api: ApiClient;
  onUnauthorized: () => void;
}

function LeadCard({ lead }: { lead: ChannelLead }) {
  const check = lead.verification;
  // 线索推荐状态和企业风险状态分别来自后端，明确的风险项单独突出显示。
  const flagged = check?.risk_status === "flagged";
  return (
    <article className="channel-card">
      <header className="channel-card-header">
        <h3>{lead.company_name || lead.title}</h3>
        <span className="channel-status" data-state={flagged ? "flagged" : lead.status}>
          {lead.status === "recommended" ? "推荐线索" : "待复核"}
        </span>
      </header>

      {lead.company_name && (
        <>
          <p className="channel-source">{lead.title}</p>
          {lead.parent_group && (
            <p className="channel-source">
              集团归属 {lead.parent_group}
              {lead.parent_evidence_url && (
                <a href={lead.parent_evidence_url} target="_blank" rel="noreferrer">关系出处</a>
              )}
            </p>
          )}
          {lead.parent_evidence_quote && <p className="channel-source">{lead.parent_evidence_quote}</p>}
        </>
      )}

      {lead.fit && <p>{lead.fit}</p>}
      {lead.evidence.quote && (
        <blockquote>
          <small>{lead.evidence.kind === "award_notice" ? "公告原文" : "搜索摘录"}</small>
          {lead.evidence.quote}
        </blockquote>
      )}
      {lead.evidence.project_number && <p><strong>公告项目编号</strong> {lead.evidence.project_number}</p>}
      {lead.deadline_quote && <p><strong>截止时间线索</strong> {lead.deadline_quote}</p>}
      {lead.suggestion && <p><strong>合作切入建议</strong> {lead.suggestion}</p>}

      {check?.credit_code && (
        <dl className="channel-check">
          <dt>统一社会信用代码</dt><dd>{check.credit_code}</dd>
          <dt>登记状态</dt><dd>{check.registration_status || "未返回"}</dd>
          <dt>核心风险</dt>
          <dd data-flagged={flagged}>
            {check.risk_items.length > 0
              ? check.risk_items.join("、")
              : check.risk_status === "clear" ? "已查项目未发现记录" : "待核验"}
          </dd>
        </dl>
      )}
      {lead.note && <p className="channel-note" data-flagged={flagged}>{lead.note}</p>}

      <footer className="channel-source">
        <a href={lead.evidence.url} target="_blank" rel="noreferrer">
          查看来源
          <span className="channel-visually-hidden">（{lead.evidence.title}）</span>
        </a>
        {lead.evidence.published_at && <span>{lead.evidence.published_at.slice(0, 10)}</span>}
      </footer>
    </article>
  );
}

function CompanyList({ companies }: { companies: ChannelCompany[] }) {
  return (
    <section className="channel-companies" aria-labelledby="channel-companies-heading">
      <header className="channel-companies-header">
        <h2 id="channel-companies-heading">潜在合作企业</h2>
        {companies.length > 0 && <span>{companies.length} 家</span>}
      </header>
      {companies.length === 0 ? (
        <p className="channel-empty">本次未找到与该研究方向相关的企业。</p>
      ) : (
        <ul className="channel-company-list">
          {companies.map((company) => (
            <li key={company.company_name} className="channel-company">
              <div>
                <h3>{company.company_name}</h3>
                {company.parent_group && <p className="channel-company-group">{company.parent_group}旗下</p>}
              </div>
              <dl className="channel-company-details">
                <div>
                  <dt>主要业务范围</dt>
                  <dd data-missing={!company.business_scope}>{company.business_scope || "暂无公开信息"}</dd>
                </div>
                <div>
                  <dt>相关研发需求</dt>
                  <dd data-missing={!company.research_need}>{company.research_need || "暂无公开信息"}</dd>
                </div>
              </dl>
              {company.sources.length > 0 && (
                <div className="channel-company-sources">
                  <p>相关来源</p>
                  {company.sources.map(({ title, url }) => (
                    <a key={url} href={url} target="_blank" rel="noreferrer" title={title}>{title}</a>
                  ))}
                </div>
              )}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

export function ChannelView({ api, onUnauthorized }: ChannelViewProps) {
  const [requirement, setRequirement] = useState("");
  const [region, setRegion] = useState("");
  const [purpose, setPurpose] = useState<PurposeOption>("");
  const [searching, setSearching] = useState(false);
  const [result, setResult] = useState<ChannelSearchResult | null>(null);
  const [error, setError] = useState("");
  const activeRequest = useRef(false);
  const session = useWorkflowSession(api, "channel", onUnauthorized, searching);

  async function handleSearch(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (activeRequest.current || session.blocked || !api.searchChannels || requirement.trim().length < 2) return;
    activeRequest.current = true;
    setError("");
    // 开始新查询时清空上一批线索，让页面展示与当前查询对应。
    setResult(null);
    setSearching(true);
    try {
      const input = {
        requirement: requirement.trim(),
        region: region.trim(),
        purpose: purpose || null,
      };
      const request = { ...input, ...await session.requestContext(input) };
      const found = await api.searchChannels(request);
      session.recordTurn(request, found);
      setResult(found);
    } catch (failure) {
      if (failure instanceof ApiError && failure.status === 401) {
        onUnauthorized();
        return;
      }
      setError(failure instanceof Error ? failure.message : "暂时无法搜索，请稍后重试。");
    } finally {
      activeRequest.current = false;
      setSearching(false);
    }
  }

  function showTurn(turn: ConversationTurn | null) {
    session.selectRetry(turn);
    const input = turn?.workflow_input;
    const channelInput = input && "purpose" in input ? input : null;
    const saved = turn?.workflow_result;
    setRequirement(turn?.question ?? "");
    setRegion(channelInput?.region ?? "");
    setPurpose(channelInput?.purpose ?? "");
    setResult(saved && ("companies" in saved || "leads" in saved) ? saved : null);
    setError(turn?.error ?? "");
  }

  return (
    <section className="channel-workspace workflow-workspace" aria-labelledby="channel-heading" {...session.dropHandlers}>
      <WorkflowHistory api={api} module="channel" conversationId={session.conversationId}
        disabled={searching || session.uploading || session.opening} onUnauthorized={onUnauthorized}
        onStartNew={() => { session.startNew(); showTurn(null); }}
        onOpen={async id => showTurn(await session.openConversation(id))}>
        <h1 id="channel-heading">拓渠道</h1>
      </WorkflowHistory>
      <div className="workflow-content">
        <WorkflowTurns turns={session.turns} onSelect={turn => { if (!searching && !session.opening) showTurn(turn); }} />
        <form className="channel-form" onSubmit={handleSearch}>
          <label className="channel-requirement">
            研究方向或领域
            <textarea
              value={requirement}
              onChange={(event) => setRequirement(event.target.value)}
              placeholder="例如，分布式光纤传感在管道泄漏预警中的应用"
              minLength={2}
              maxLength={500}
              required
              rows={3}
            />
          </label>
          <label>
            合作目的（选填）
            <select value={purpose} onChange={(event) => setPurpose(event.target.value as PurposeOption)}>
              <option value="">不限</option>
              <option value="pilot_validation">中试验证</option>
              <option value="joint_application">联合申报</option>
              <option value="technology_transfer">成果转化</option>
            </select>
          </label>
          <label>
            地区（选填）
            <input value={region} onChange={(event) => setRegion(event.target.value)} placeholder="国内不限地区" maxLength={35} />
          </label>
          <button type="submit" disabled={searching || session.blocked || requirement.trim().length < 2} className="channel-submit">
            {searching ? "查找中…" : "查找合作企业"}
          </button>
          <WorkflowMaterials session={session} disabled={searching || session.opening} />
        </form>

        {searching && <p className="channel-feedback" role="status">正在搜索企业的公开业务和研发信息。</p>}
        {error && <p className="channel-feedback channel-error" role="alert">{error}</p>}
        {result && (
          <>
            {"companies" in result && result.expanded_requirement && (
              <p className="channel-feedback"><strong>本次检索方向</strong>　{result.expanded_requirement}</p>
            )}
            {result.warnings.length > 0 && (
              <ul className="channel-feedback channel-warnings">
                {result.warnings.map((warning) => <li key={warning}>{warning}</li>)}
              </ul>
            )}
            {"companies" in result ? <CompanyList companies={result.companies} /> : (
              <div className="channel-results">
                {groups.map(({ area, title }) => {
                  const leads = result.leads.filter((lead) => lead.area === area);
                  return (
                    <section key={area} aria-label={title} className="channel-group">
                      <h2>{title}</h2>
                      {leads.length > 0
                        ? leads.map((lead) => <LeadCard key={lead.evidence.url} lead={lead} />)
                        : <p className="channel-empty">本次未找到匹配的公开线索。</p>}
                    </section>
                  );
                })}
              </div>
            )}
          </>
        )}
      </div>
      {session.dragging && <WorkflowDropOverlay />}
    </section>
  );
}

