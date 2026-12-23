import { useCallback, useEffect, useState } from 'react';
import { Link, NavLink, Outlet, useLocation } from 'react-router-dom';
import { ArrowLeft, Check, Command, History, RefreshCw, Search, Sparkles } from 'lucide-react';
import { useApp } from '../state/AppContext';
import { useToast } from '../state/ToastContext';
import { NAV_ITEMS } from '../lib/nav';
import { formatShortDate } from '../lib/format';
import { USE_MOCK } from '../api';
import { Button, Kbd, cx } from './ui';
import { CommandPalette } from './CommandPalette';

export function BrandMark({ size = 34 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 38 38" role="img" aria-label="CodeAtlas 标志" className="brand-mark">
      <rect width="38" height="38" fill="#171915" />
      <path d="M8 9.5h22M8 19h9M8 28.5h22" stroke="#F5F2EA" strokeWidth="1.2" strokeLinecap="square" />
      <circle cx="25.5" cy="19" r="6.2" fill="none" stroke="#E06A4A" strokeWidth="1.5" />
      <path d="M25.5 12.2v13.6M18.8 19h13.4" stroke="#E06A4A" strokeWidth="1" />
      <circle cx="25.5" cy="19" r="1.7" fill="#E06A4A" />
    </svg>
  );
}

function SnapshotBanner() {
  const { bootstrap, view, viewedSnapshotId, returnToCurrent, activate, reportError } = useApp();
  const { pushToast } = useToast();
  const [busy, setBusy] = useState<'return' | 'activate' | null>(null);
  const currentId = bootstrap?.current_snapshot_id;
  const isHistory = Boolean(viewedSnapshotId && view?.snapshot && view.snapshot.id !== currentId);
  if (!isHistory || !view?.snapshot) return null;
  const currentSummary = (view.snapshots ?? []).find((s) => s.id === currentId);
  const viewedSeq = view.snapshot.seq ?? '?';
  const currentSeq = currentSummary?.seq ?? '?';
  const onReturn = async () => {
    setBusy('return');
    try {
      await returnToCurrent();
    } finally {
      setBusy(null);
    }
  };
  const onActivate = async () => {
    setBusy('activate');
    try {
      await activate(view.snapshot!.id);
      pushToast({ tone: 'success', title: `快照 S${viewedSeq} 已设为当前`, description: '历史版本保留；新的写入会记在当前快照版本上。' });
    } catch (err) {
      reportError('切换当前快照失败', err);
    } finally {
      setBusy(null);
    }
  };
  return (
    <div className="history-banner" role="status">
      <div className="history-banner__inner">
        <span className="history-banner__icon" aria-hidden="true"><History size={15} /></span>
        <div className="history-banner__text">
          <p className="history-banner__title">
            正在查看历史快照 <span className="mono">S{viewedSeq}</span> · {view.snapshot.label ?? '未命名'}
            <span className="history-banner__tag">只读视图</span>
          </p>
          <p className="history-banner__sub">
            {formatShortDate(view.snapshot.created_at)} 发布 · 当前快照为 S{currentSeq}。历史结论不会自动套用到新版本；批注与标签按 S{viewedSeq} 的生效规则展示。
          </p>
        </div>
        <div className="history-banner__actions">
          <Button size="sm" variant="paper" icon={<ArrowLeft size={13} />} onClick={onReturn} loading={busy === 'return'}>
            返回当前视图
          </Button>
          <Button size="sm" variant="primary" icon={<Check size={13} />} onClick={onActivate} loading={busy === 'activate'}>
            将 S{viewedSeq} 设为当前
          </Button>
        </div>
      </div>
    </div>
  );
}

export function Layout() {
  const { view, bootstrap, refreshing, refresh, reportError, lastUpdatedAt } = useApp();
  const { pushToast } = useToast();
  const location = useLocation();
  const [paletteOpen, setPaletteOpen] = useState(false);

  const openPalette = useCallback(() => setPaletteOpen(true), []);

  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      const target = e.target as HTMLElement | null;
      const typing = target && (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA' || target.tagName === 'SELECT' || target.isContentEditable);
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        setPaletteOpen((open) => !open);
      } else if (e.key === '/' && !typing && !e.metaKey && !e.ctrlKey && !e.altKey) {
        e.preventDefault();
        setPaletteOpen(true);
      }
    };
    window.addEventListener('keydown', handler);
    return () => window.removeEventListener('keydown', handler);
  }, []);

  useEffect(() => {
    setPaletteOpen(false);
  }, [location.pathname]);

  const onRefresh = async () => {
    try {
      await refresh({ silent: false });
      pushToast({ tone: 'success', title: '已刷新当前快照', description: '批注、任务与观察记录已与后端同步。' });
    } catch (err) {
      reportError('刷新失败', err);
    }
  };

  const snapshot = view?.snapshot ?? null;
  const snapshots = view?.snapshots ?? [];
  const currentSummary = snapshots.find((s) => s.id === bootstrap?.current_snapshot_id);
  const isHistory = Boolean(viewedSnapshotIdIsHistory(bootstrap, snapshot));
  const seq = snapshot?.seq ?? currentSummary?.seq ?? '—';
  const modelUsed = view?.llm.budget.used ?? snapshot?.stats?.model_requests ?? 0;
  const modelMax = view?.llm.budget.max ?? 20;
  const workspaceName = snapshot?.workspace?.name ?? 'CodeAtlas 工作区';
  const rootName = snapshot?.workspace?.root_name ?? '代码可读性改良';
  const apiOk = Boolean(bootstrap);

  return (
    <div className="app-shell">
      <a className="skip-link" href="#main">跳到主要内容</a>
      <header className="masthead">
        <div className="masthead__inner">
          <Link to="/" className="brand" aria-label="CodeAtlas 总览">
            <BrandMark />
            <span className="brand__text">
              <span className="brand__name">CodeAtlas</span>
              <span className="brand__sub">编辑部级技术观察站</span>
            </span>
          </Link>
          <div className="masthead__workspace">
            <p className="masthead__kicker">WORKSPACE / 工作区</p>
            <p className="masthead__ws-name">{workspaceName}</p>
            <p className="masthead__ws-sub"><span className="mono">{rootName}</span> · 只读分析 · 不执行输入程序</p>
          </div>
          <div className="masthead__actions">
            <button type="button" className="search-launcher" onClick={openPalette} aria-label="打开命令面板与全局搜索">
              <Search size={15} aria-hidden="true" />
              <span className="search-launcher__text">搜索问题、函数、证据…</span>
              <span className="search-launcher__keys"><Kbd>⌘</Kbd><Kbd>K</Kbd></span>
            </button>
            <button
              type="button"
              className="head-refresh"
              onClick={onRefresh}
              disabled={refreshing}
              aria-label="刷新当前快照数据"
              title={`刷新当前数据${lastUpdatedAt ? ` · 上次同步 ${new Date(lastUpdatedAt).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })}` : ''}`}
            >
              <RefreshCw size={15} className={refreshing ? 'spin' : undefined} aria-hidden="true" />
            </button>
          </div>
        </div>
      </header>

      <div className="index-nav">
        <div className="index-nav__inner">
          <nav className="index-nav__tabs" aria-label="主导航">
            {NAV_ITEMS.map((item) => (
              <NavLink
                key={item.to}
                to={item.to}
                end={item.to === '/'}
                className={({ isActive }) => cx('index-tab', isActive && 'is-active')}
              >
                <span className="index-tab__index">{item.index}</span>
                <span className="index-tab__icon" aria-hidden="true">{item.icon}</span>
                <span className="index-tab__label">{item.label}</span>
              </NavLink>
            ))}
          </nav>
          <div className="index-nav__meta">
            <Link to="/artifacts" className={cx('snap-pill', isHistory && 'snap-pill--history')} title="查看快照历史与构建">
              <span className="status-dot status-dot--cobalt" aria-hidden="true" />
              <span className="mono">S{seq}</span>
              <span className="snap-pill__sep" aria-hidden="true">/</span>
              <span className="snap-pill__label">{isHistory ? '历史快照' : '当前快照'}</span>
            </Link>
            <Link to="/enrichment" className={cx('model-chip', modelUsed > 0 && 'model-chip--used')} title="模型请求预算与 provider">
              <Sparkles size={12} aria-hidden="true" />
              <span>模型请求</span>
              <span className="mono model-chip__num">{modelUsed}</span>
              <span className="model-chip__max">/ {modelMax}</span>
            </Link>
            <span className="api-chip" title={USE_MOCK ? '开发 mock 模式：VITE_USE_MOCK=1；不请求真实后端' : '同源 /api 连接正常'}>
              <span className={cx('status-dot', apiOk ? 'status-dot--pine' : 'status-dot--red')} aria-hidden="true" />
              <span>{USE_MOCK ? 'MOCK' : 'API'}</span>
            </span>
          </div>
        </div>
      </div>

      <SnapshotBanner />

      <main id="main" className="page" tabIndex={-1}>
        <Outlet />
      </main>

      <footer className="site-foot">
        <div className="site-foot__inner">
          <div className="site-foot__brand">
            <BrandMark size={26} />
            <div>
              <p className="site-foot__name">CodeAtlas <span className="site-foot__ver">v{bootstrap?.app?.version ?? '1.0.0'}</span></p>
              <p className="site-foot__tag">把静态语义分析中的证据、条件、候选与缺口，做成可核对的阅读视图。</p>
            </div>
          </div>
          <div className="site-foot__cols">
            <div>
              <p className="site-foot__k">观察范围</p>
              <p>只读源码 / 汇编 / 运行记录；不执行目标程序</p>
              <p>不请求外部 CDN、字体或模型（默认 disabled）</p>
            </div>
            <div>
              <p className="site-foot__k">版本印记</p>
              <p className="mono">分析器 {snapshot?.analysis_version ?? '—'} · 规则 {snapshot?.rules_version ?? '—'}</p>
              <p className="mono">快照 {snapshot?.seq != null ? `S${snapshot.seq}` : '—'} · schema {snapshot?.schema_version ?? '—'} · {snapshot?.id ?? '—'}</p>
            </div>
            <div>
              <p className="site-foot__k">阅读须知</p>
              <p>阅读视图 ≠ 源码；候选 ≠ 事实；已观察 ≠ 全部可能路径</p>
              <p><Link to="/verification">查看能力边界与验收矩阵 →</Link></p>
            </div>
          </div>
        </div>
        <div className="site-foot__rule">
          <span>© 2026 CodeAtlas · 代码可读性改良</span>
          <span>版面：暖纸 / 墨色 / 钴蓝 / 朱红 / 松石绿　·　数字与表达式使用等宽字体</span>
        </div>
      </footer>

      <CommandPalette open={paletteOpen} onClose={() => setPaletteOpen(false)} />
    </div>
  );
}

function viewedSnapshotIdIsHistory(bootstrap: ReturnType<typeof useApp>['bootstrap'], snapshot: ReturnType<typeof useApp>['view'] extends infer V ? (V extends { snapshot: infer S } ? S : null) : null): string | null {
  if (!bootstrap || !snapshot) return null;
  return snapshot.id !== bootstrap.current_snapshot_id ? snapshot.id : null;
}

void Command;
