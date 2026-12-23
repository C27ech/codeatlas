import { Component, useEffect, useState, type ErrorInfo, type ReactNode } from 'react';
import { BrowserRouter, Link, Route, Routes, useLocation } from 'react-router-dom';
import { AlertCircle, ArrowRight, RefreshCw, Terminal } from 'lucide-react';
import { ApiError, errorMessage, getHealth } from './api';
import { AppProvider, useApp } from './state/AppContext';
import { ToastProvider } from './state/ToastContext';
import { Layout, BrandMark } from './components/Layout';
import { Button } from './components/ui';
import DashboardPage from './pages/DashboardPage';
import SearchPage from './pages/SearchPage';
import ExplorerPage from './pages/ExplorerPage';
import PropagationPage from './pages/PropagationPage';
import EnrichmentPage from './pages/EnrichmentPage';
import ArtifactsPage from './pages/ArtifactsPage';
import VerificationPage from './pages/VerificationPage';
import NotFoundPage from './pages/NotFoundPage';

/* ------------------------------ Error Boundary ------------------------------ */

class ErrorBoundary extends Component<{ children: ReactNode }, { error: Error | null }> {
  state: { error: Error | null } = { error: null };

  static getDerivedStateFromError(error: Error) {
    return { error };
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    // 仅在控制台记录；不把堆栈暴露在主要界面
    console.error('CodeAtlas 页面渲染错误', error, info.componentStack);
  }

  render() {
    if (this.state.error) {
      return (
        <div className="fatal-screen">
          <div className="fatal-screen__panel">
            <BrandMark size={40} />
            <p className="kicker">UNEXPECTED ERROR / 页面异常</p>
            <h1>这个版面遇到了未预期的问题。</h1>
            <p className="fatal-screen__msg">
              页面本身没有崩溃到空白：请重新载入；若仍出现，请把下方错误信息交给工程团队。后端数据不会被修改。
            </p>
            <pre className="fatal-screen__pre mono">{this.state.error.message}</pre>
            <div className="fatal-screen__actions">
              <Button variant="primary" icon={<RefreshCw size={14} />} onClick={() => window.location.reload()}>重新加载页面</Button>
              <Button variant="secondary" icon={<ArrowRight size={14} />} onClick={() => { window.location.href = '/'; }}>回到总览</Button>
            </div>
          </div>
        </div>
      );
    }
    return this.props.children;
  }
}

/* ------------------------------ Boot / Connection ------------------------------ */

function BootScreen() {
  return (
    <div className="boot-screen" role="status" aria-live="polite">
      <div className="boot-screen__top">
        <div className="brand">
          <BrandMark size={36} />
          <span className="brand__text">
            <span className="brand__name">CodeAtlas</span>
            <span className="brand__sub">编辑部级技术观察站</span>
          </span>
        </div>
        <span className="kicker">OPENING / 正在载入</span>
      </div>
      <div className="boot-screen__main">
        <p className="kicker">SNAPSHOT · EVIDENCE · GAPS</p>
        <h1 className="boot-screen__title">正在打开观察站</h1>
        <p className="boot-screen__text">读取当前快照、批注、补义任务与验收矩阵；这一过程不运行任何被分析程序。</p>
        <div className="boot-screen__bar" aria-hidden="true"><span /></div>
        <div className="boot-screen__skeleton" aria-hidden="true">
          <span /><span /><span /><span />
        </div>
      </div>
      <div className="boot-screen__foot mono">GET /api/bootstrap · 同源相对路径</div>
    </div>
  );
}

function ConnectionScreen({ error, loading, onRetry }: { error: ApiError; loading: boolean; onRetry: () => void }) {
  const [health, setHealth] = useState<{ ok: boolean; text: string } | null>(null);
  const [checking, setChecking] = useState(false);
  const check = async () => {
    setChecking(true);
    setHealth(null);
    try {
      const res = await getHealth();
      setHealth({ ok: res.status === 'ok', text: `${res.name ?? 'CodeAtlas'} ${res.version ?? ''} · status=${res.status ?? 'ok'}` });
    } catch (e) {
      setHealth({ ok: false, text: errorMessage(e) });
    } finally {
      setChecking(false);
    }
  };
  return (
    <div className="boot-screen boot-screen--error">
      <div className="boot-screen__top">
        <div className="brand">
          <BrandMark size={36} />
          <span className="brand__text">
            <span className="brand__name">CodeAtlas</span>
            <span className="brand__sub">编辑部级技术观察站</span>
          </span>
        </div>
        <span className="kicker">OFFLINE / 未连接</span>
      </div>
      <div className="boot-screen__main connection">
        <p className="kicker">NO SIGNAL FROM /api</p>
        <h1 className="boot-screen__title">分析服务尚未就位。</h1>
        <p className="boot-screen__text">
          CodeAtlas 前端已加载，但还读不到 <code className="inline-code">/api/bootstrap</code>。这不会影响任何被分析文件——
          只是观察站的数据源暂时离线。请确认后端已启动，然后重试。
        </p>
        <div className="connection__error" role="alert">
          <AlertCircle size={16} aria-hidden="true" />
          <div>
            <p className="connection__error-title">{error.status ? `HTTP ${error.status} · ${error.code}` : error.code}</p>
            <p className="connection__error-msg">{error.message}</p>
          </div>
        </div>
        <div className="connection__steps">
          <div className="connection__step">
            <span className="connection__num mono">01</span>
            <div>
              <p className="connection__step-title">在仓库根目录启动后端</p>
              <pre className="code-block mono"><Terminal size={12} aria-hidden="true" /> python3 -m codeatlas serve</pre>
              <p className="connection__step-note">默认监听 <span className="mono">http://127.0.0.1:8765</span>；静态页面与 API 同源提供。</p>
            </div>
          </div>
          <div className="connection__step">
            <span className="connection__num mono">02</span>
            <div>
              <p className="connection__step-title">确认健康检查可达</p>
              <p className="connection__step-note mono">GET /api/health → {"{"}"status":"ok"{"}"}</p>
              <div className="connection__health">
                <Button variant="secondary" size="sm" onClick={check} loading={checking} icon={<RefreshCw size={13} />}>检查 /api/health</Button>
                {health ? <span className={`connection__health-result mono${health.ok ? ' is-ok' : ' is-bad'}`}>{health.ok ? '✓ ' : '× '}{health.text}</span> : null}
              </div>
            </div>
          </div>
          <div className="connection__step">
            <span className="connection__num mono">03</span>
            <div>
              <p className="connection__step-title">开发预览（可选）</p>
              <p className="connection__step-note">无后端时，只有显式开启 <code className="inline-code">VITE_USE_MOCK=1</code> 才使用内存 mock；生产构建默认走真实 API。</p>
            </div>
          </div>
        </div>
        <div className="connection__actions">
          <Button variant="primary" size="lg" onClick={onRetry} loading={loading} icon={<RefreshCw size={15} />}>重新连接</Button>
          <a className="text-link" href="/api/health" target="_blank" rel="noreferrer">直接访问 /api/health <ArrowRight size={13} aria-hidden="true" /></a>
        </div>
        <p className="connection__meta mono">前端期望：GET /api/bootstrap · 同源相对路径 · {window.location.origin}</p>
      </div>
    </div>
  );
}

/* ------------------------------ Frame ------------------------------ */

function ScrollToTop() {
  const { pathname } = useLocation();
  useEffect(() => {
    window.scrollTo({ top: 0, behavior: 'auto' });
  }, [pathname]);
  return null;
}

function AppFrame() {
  const { bootstrap, loading, error, reload } = useApp();
  if (loading && !bootstrap) return <BootScreen />;
  if (error && !bootstrap) return <ConnectionScreen error={error} loading={loading} onRetry={() => { void reload(); }} />;
  return (
    <>
      <ScrollToTop />
      <Routes>
        <Route element={<Layout />}>
          <Route index element={<DashboardPage />} />
          <Route path="search" element={<SearchPage />} />
          <Route path="explorer" element={<ExplorerPage />} />
          <Route path="propagation" element={<PropagationPage />} />
          <Route path="enrichment" element={<EnrichmentPage />} />
          <Route path="artifacts" element={<ArtifactsPage />} />
          <Route path="verification" element={<VerificationPage />} />
          <Route path="*" element={<NotFoundPage />} />
        </Route>
      </Routes>
    </>
  );
}

export default function App() {
  return (
    <ErrorBoundary>
      <BrowserRouter>
        <ToastProvider>
          <AppProviderWithRoutes />
        </ToastProvider>
      </BrowserRouter>
    </ErrorBoundary>
  );
}


function AppProviderWithRoutes() {
  return (
    <AppProvider>
      <AppFrame />
    </AppProvider>
  );
}

void Link;
