import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { CheckCircle2, Info, TriangleAlert, X, XCircle } from 'lucide-react';

export type ToastTone = 'info' | 'success' | 'error' | 'warning';

export interface ToastInput {
  title: string;
  description?: string;
  tone?: ToastTone;
  durationMs?: number;
}

interface ToastItem extends Required<Pick<ToastInput, 'title' | 'tone'>> {
  id: string;
  description?: string;
}

interface ToastContextValue {
  pushToast: (toast: ToastInput) => string;
  dismissToast: (id: string) => void;
}

const ToastContext = createContext<ToastContextValue | null>(null);

let toastSeq = 0;

export function ToastProvider({ children }: { children: ReactNode }) {
  const [toasts, setToasts] = useState<ToastItem[]>([]);
  const timers = useRef(new Map<string, number>());

  const dismissToast = useCallback((id: string) => {
    setToasts((prev) => prev.filter((t) => t.id !== id));
    const timer = timers.current.get(id);
    if (timer) {
      window.clearTimeout(timer);
      timers.current.delete(id);
    }
  }, []);

  const pushToast = useCallback((toast: ToastInput) => {
    toastSeq += 1;
    const id = `toast_${Date.now()}_${toastSeq}`;
    const item: ToastItem = { id, title: toast.title, description: toast.description, tone: toast.tone ?? 'info' };
    setToasts((prev) => [...prev.slice(-3), item]);
    const duration = toast.durationMs ?? (item.tone === 'error' ? 7000 : 4200);
    const timer = window.setTimeout(() => {
      setToasts((prev) => prev.filter((t) => t.id !== id));
      timers.current.delete(id);
    }, duration);
    timers.current.set(id, timer);
    return id;
  }, []);

  useEffect(() => {
    const map = timers.current;
    return () => {
      map.forEach((timer) => window.clearTimeout(timer));
      map.clear();
    };
  }, []);

  const value = useMemo(() => ({ pushToast, dismissToast }), [pushToast, dismissToast]);
  const icons: Record<ToastTone, ReactNode> = {
    info: <Info size={16} aria-hidden="true" />,
    success: <CheckCircle2 size={16} aria-hidden="true" />,
    error: <XCircle size={16} aria-hidden="true" />,
    warning: <TriangleAlert size={16} aria-hidden="true" />,
  };

  return (
    <ToastContext.Provider value={value}>
      {children}
      <div className="toast-viewport" role="region" aria-label="通知" aria-live="polite">
        {toasts.map((toast) => (
          <div key={toast.id} className={`toast toast--${toast.tone}`} role={toast.tone === 'error' ? 'alert' : 'status'}>
            <span className="toast__icon">{icons[toast.tone]}</span>
            <div className="toast__body">
              <p className="toast__title">{toast.title}</p>
              {toast.description ? <p className="toast__desc">{toast.description}</p> : null}
            </div>
            <button type="button" className="toast__close" aria-label="关闭通知" onClick={() => dismissToast(toast.id)}>
              <X size={14} aria-hidden="true" />
            </button>
          </div>
        ))}
      </div>
    </ToastContext.Provider>
  );
}

export function useToast(): ToastContextValue {
  const ctx = useContext(ToastContext);
  if (!ctx) throw new Error('useToast 必须在 ToastProvider 内使用');
  return ctx;
}
