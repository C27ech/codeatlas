import { Link, useLocation } from 'react-router-dom';
import { ArrowLeft, Compass, Search } from 'lucide-react';
import { useDocumentTitle } from '../lib/hooks';
import { useApp } from '../state/AppContext';
import { Button, Kbd, PageHeader, StrengthBadge } from '../components/ui';
import { NAV_ITEMS } from '../lib/nav';

export default function NotFoundPage() {
  useDocumentTitle('未找到页面');
  const location = useLocation();
  const { view } = useApp();
  const snapshot = view?.snapshot;
  return (
    <div className="page-inner not-found">
      <PageHeader
        index="404"
        kicker="LOST PAGE / 未找到页面"
        title={<>这条路径，<em>没有被分析过。</em></>}
        lede="就像关系图里的未知节点：不补造内容，只说明它不在当前范围内。地址可能已变更，或这条链接从未被发布。"
      />
      <div className="not-found__panel">
        <div className="not-found__path">
          <span className="kicker">REQUESTED PATH / 请求路径</span>
          <code className="mono">{location.pathname}{location.search}</code>
        </div>
        <div className="not-found__grid">
          <div>
            <span className="kicker">WHAT WE KNOW / 已知</span>
            <p>CodeAtlas 只有七个已发布的观察页面；页面之外没有隐藏的分析结果。</p>
            <p className="not-found__scope">
              当前快照 <span className="mono">{snapshot?.id ?? '—'}</span> · S{snapshot?.seq ?? '—'} · {snapshot?.stats?.claims ?? 0} 条结论
            </p>
          </div>
          <div>
            <span className="kicker">WHAT WE DO NOT DO / 不会做</span>
            <p>不猜测你原本想打开的页面，不用模型相似度替换路径，也不把未知显示成“无内容”。</p>
            <p className="not-found__hint"><Kbd>/</Kbd> 或 <Kbd>⌘K</Kbd> 打开命令面板，直接搜索函数、字段或问题。</p>
          </div>
        </div>
        <div className="not-found__actions">
          <Link to="/" className="btn btn--primary btn--md"><span className="btn__icon"><ArrowLeft size={14} aria-hidden="true" /></span><span className="btn__label">回到总览</span></Link>
          <Link to="/search" className="btn btn--secondary btn--md"><span className="btn__icon"><Search size={14} aria-hidden="true" /></span><span className="btn__label">打开检索</span></Link>
          <Link to="/explorer" className="btn btn--secondary btn--md"><span className="btn__icon"><Compass size={14} aria-hidden="true" /></span><span className="btn__label">沿关系阅读</span></Link>
        </div>
        <div className="not-found__nav">
          <span className="kicker">INDEX / 全部页面</span>
          <div className="not-found__nav-list">
            {NAV_ITEMS.map((n) => (
              <Link key={n.to} to={n.to} className="not-found__nav-link">
                <span className="mono">{n.index}</span> {n.label}
              </Link>
            ))}
          </div>
        </div>
        <div className="not-found__foot">
          <StrengthBadge strength="unknown" label="未知路径" />
          <span>404 不是错误结论，只是范围说明。</span>
          <Button size="sm" variant="ghost" onClick={() => window.location.reload()}>重新加载</Button>
        </div>
      </div>
    </div>
  );
}
