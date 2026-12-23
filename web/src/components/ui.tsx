import {
  forwardRef,
  useEffect,
  useId,
  useRef,
  type ButtonHTMLAttributes,
  type InputHTMLAttributes,
  type ReactNode,
  type SelectHTMLAttributes,
  type TextareaHTMLAttributes,
} from 'react';
import { createPortal } from 'react-dom';
import { AlertCircle, Check, ChevronDown, Loader2, RefreshCw, X } from 'lucide-react';
import { strengthMeta, type Tone } from '../lib/format';
import { useBodyScrollLock } from '../lib/hooks';

export function cx(...parts: (string | false | null | undefined)[]): string {
  return parts.filter(Boolean).join(' ');
}

/* ------------------------------ Button ------------------------------ */

type ButtonVariant = 'primary' | 'secondary' | 'ghost' | 'danger' | 'ink' | 'paper';
type ButtonSize = 'sm' | 'md' | 'lg';

export interface ButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: ButtonVariant;
  size?: ButtonSize;
  loading?: boolean;
  icon?: ReactNode;
  iconRight?: ReactNode;
}

export const Button = forwardRef<HTMLButtonElement, ButtonProps>(function Button(
  { variant = 'secondary', size = 'md', loading = false, icon, iconRight, className, children, disabled, type = 'button', ...rest },
  ref,
) {
  return (
    <button
      ref={ref}
      type={type}
      className={cx('btn', `btn--${variant}`, `btn--${size}`, loading && 'is-loading', className)}
      disabled={disabled || loading}
      aria-busy={loading || undefined}
      {...rest}
    >
      {loading ? <Loader2 size={size === 'sm' ? 13 : 15} className="spin" aria-hidden="true" /> : icon ? <span className="btn__icon" aria-hidden="true">{icon}</span> : null}
      <span className="btn__label">{children}</span>
      {iconRight && !loading ? <span className="btn__icon btn__icon--right" aria-hidden="true">{iconRight}</span> : null}
    </button>
  );
});

export interface IconButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  label: string;
  variant?: 'ghost' | 'outline' | 'ink';
  size?: 'sm' | 'md';
}

export const IconButton = forwardRef<HTMLButtonElement, IconButtonProps>(function IconButton(
  { label, variant = 'ghost', size = 'md', className, children, type = 'button', ...rest },
  ref,
) {
  return (
    <button ref={ref} type={type} aria-label={label} title={label} className={cx('icon-btn', `icon-btn--${variant}`, `icon-btn--${size}`, className)} {...rest}>
      {children}
    </button>
  );
});

/* ------------------------------ Badges ------------------------------ */

export function StrengthBadge({
  strength,
  label,
  hint,
  size = 'md',
  className,
}: {
  strength?: string | null;
  label?: string | null;
  hint?: string | null;
  size?: 'sm' | 'md';
  className?: string;
}) {
  const meta = strengthMeta(strength);
  return (
    <span className={cx('strength', `strength--${meta.tone}`, `strength--${size}`, className)} title={hint ?? meta.hint}>
      <span className="strength__glyph" data-shape={meta.shape} aria-hidden="true" />
      <span className="strength__label">{label ?? meta.label}</span>
    </span>
  );
}

export function ToneTag({ tone = 'neutral', children, className, dot = false }: { tone?: Tone | string; children: ReactNode; className?: string; dot?: boolean }) {
  return (
    <span className={cx('tone-tag', `tone-tag--${tone}`, className)}>
      {dot ? <span className="tone-tag__dot" aria-hidden="true" /> : null}
      {children}
    </span>
  );
}

export function Tag({ children, title, className, tone }: { children: ReactNode; title?: string; className?: string; tone?: 'neutral' | 'cobalt' | 'ink' | 'red' | 'pine' }) {
  return (
    <span className={cx('tag', tone && `tag--${tone}`, className)} title={title}>
      {children}
    </span>
  );
}

export function Kbd({ children }: { children: ReactNode }) {
  return <kbd className="kbd">{children}</kbd>;
}

/* ------------------------------ Section / Page headings ------------------------------ */

export function PageHeader({
  kicker,
  index,
  title,
  lede,
  actions,
  aside,
}: {
  kicker: string;
  index?: string;
  title: ReactNode;
  lede?: ReactNode;
  actions?: ReactNode;
  aside?: ReactNode;
}) {
  return (
    <header className="page-head">
      <div className="page-head__main">
        <div className="page-head__eyebrow">
          {index ? <span className="page-head__index">{index}</span> : null}
          <span className="kicker">{kicker}</span>
        </div>
        <h1 className="page-head__title">{title}</h1>
        {lede ? <p className="page-head__lede">{lede}</p> : null}
        {actions ? <div className="page-head__actions">{actions}</div> : null}
      </div>
      {aside ? <div className="page-head__aside">{aside}</div> : null}
    </header>
  );
}

export function SectionHead({
  index,
  kicker,
  title,
  description,
  action,
  compact,
}: {
  index?: string;
  kicker?: string;
  title: ReactNode;
  description?: ReactNode;
  action?: ReactNode;
  compact?: boolean;
}) {
  return (
    <div className={cx('section-head', compact && 'section-head--compact')}>
      <div className="section-head__top">
        <div className="section-head__eyebrow">
          {index ? <span className="section-head__index">{index}</span> : null}
          {kicker ? <span className="kicker">{kicker}</span> : null}
        </div>
        {action ? <div className="section-head__action">{action}</div> : null}
      </div>
      <h2 className="section-head__title">{title}</h2>
      {description ? <p className="section-head__desc">{description}</p> : null}
    </div>
  );
}

/* ------------------------------ Feedback ------------------------------ */

export function Spinner({ size = 16, label = '加载中' }: { size?: number; label?: string }) {
  return (
    <span className="spinner" role="status" aria-label={label}>
      <Loader2 size={size} className="spin" aria-hidden="true" />
    </span>
  );
}

export function Skeleton({ width, height = 14, radius = 2, className, style }: { width?: number | string; height?: number | string; radius?: number; className?: string; style?: React.CSSProperties }) {
  return <span className={cx('skeleton', className)} style={{ width: width ?? '100%', height, borderRadius: radius, ...style }} aria-hidden="true" />;
}

export function SkeletonText({ lines = 3, className }: { lines?: number; className?: string }) {
  return (
    <div className={cx('skeleton-text', className)} aria-hidden="true">
      {Array.from({ length: lines }).map((_, i) => (
        <Skeleton key={i} height={12} width={i === lines - 1 ? '62%' : '100%'} />
      ))}
    </div>
  );
}

export function EmptyState({
  icon,
  title,
  description,
  action,
  children,
  compact,
}: {
  icon?: ReactNode;
  title: string;
  description?: ReactNode;
  action?: ReactNode;
  children?: ReactNode;
  compact?: boolean;
}) {
  return (
    <div className={cx('empty-state', compact && 'empty-state--compact')}>
      {icon ? <div className="empty-state__icon" aria-hidden="true">{icon}</div> : null}
      <p className="empty-state__kicker">EMPTY / 空态</p>
      <h3 className="empty-state__title">{title}</h3>
      {description ? <div className="empty-state__desc">{description}</div> : null}
      {action ? <div className="empty-state__action">{action}</div> : null}
      {children}
    </div>
  );
}

export function ErrorState({
  title = '加载失败',
  message,
  onRetry,
  retryLabel = '重试',
  details,
  icon,
  compact,
}: {
  title?: string;
  message: string;
  onRetry?: () => void;
  retryLabel?: string;
  details?: string | null;
  icon?: ReactNode;
  compact?: boolean;
}) {
  return (
    <div className={cx('error-state', compact && 'error-state--compact')} role="alert">
      <div className="error-state__icon" aria-hidden="true">{icon ?? <AlertCircle size={20} />}</div>
      <div className="error-state__body">
        <p className="error-state__kicker">ERROR / 无法完成</p>
        <h3 className="error-state__title">{title}</h3>
        <p className="error-state__msg">{message}</p>
        {details ? <p className="error-state__details">{details}</p> : null}
        {onRetry ? (
          <div className="error-state__actions">
            <Button variant="secondary" size="sm" icon={<RefreshCw size={13} />} onClick={onRetry}>
              {retryLabel}
            </Button>
          </div>
        ) : null}
      </div>
    </div>
  );
}

export function Callout({
  tone = 'neutral',
  title,
  children,
  icon,
}: {
  tone?: 'neutral' | 'cobalt' | 'red' | 'pine' | 'ink' | 'gold';
  title?: ReactNode;
  children?: ReactNode;
  icon?: ReactNode;
}) {
  return (
    <div className={cx('callout', `callout--${tone}`)}>
      {icon ? <div className="callout__icon" aria-hidden="true">{icon}</div> : null}
      <div className="callout__body">
        {title ? <p className="callout__title">{title}</p> : null}
        {children ? <div className="callout__text">{children}</div> : null}
      </div>
    </div>
  );
}

/* ------------------------------ Form controls ------------------------------ */

export function TextField({
  label,
  hint,
  error,
  value,
  onChange,
  placeholder,
  required,
  maxLength,
  multiline,
  rows = 3,
  disabled,
  name,
  monospace,
  prefix,
  id,
  autoFocus,
  autoComplete,
  inputMode,
}: {
  label: string;
  hint?: ReactNode;
  error?: string | null;
  value: string;
  onChange: (value: string) => void;
  placeholder?: string;
  required?: boolean;
  maxLength?: number;
  multiline?: boolean;
  rows?: number;
  disabled?: boolean;
  name?: string;
  monospace?: boolean;
  prefix?: string;
  id?: string;
  autoFocus?: boolean;
  autoComplete?: string;
  inputMode?: 'text' | 'numeric' | 'decimal';
}) {
  const autoId = useId();
  const fieldId = id ?? autoId;
  const hintId = hint ? `${fieldId}-hint` : undefined;
  const errId = error ? `${fieldId}-error` : undefined;
  const describedBy = [hintId, errId].filter(Boolean).join(' ') || undefined;
  const common = {
    id: fieldId,
    name,
    value,
    placeholder,
    required,
    maxLength,
    disabled,
    'aria-invalid': error ? true : undefined,
    'aria-describedby': describedBy,
    autoFocus,
    autoComplete,
    className: cx('text-input', monospace && 'mono', error && 'has-error'),
  };
  return (
    <div className={cx('field', error && 'field--error', disabled && 'field--disabled')}>
      <div className="field__label-row">
        <label htmlFor={fieldId} className="field__label">
          {label}
          {required ? <span className="field__req" aria-hidden="true"> *</span> : null}
        </label>
        {maxLength ? <span className="field__count">{value.length}/{maxLength}</span> : null}
      </div>
      {prefix ? (
        <div className="field__prefixed">
          <span className="field__prefix mono">{prefix}</span>
          {multiline ? (
            <textarea {...(common as TextareaHTMLAttributes<HTMLTextAreaElement>)} rows={rows} onChange={(e) => onChange(e.target.value)} />
          ) : (
            <input {...(common as InputHTMLAttributes<HTMLInputElement>)} onChange={(e) => onChange(e.target.value)} inputMode={inputMode} />
          )}
        </div>
      ) : multiline ? (
        <textarea {...(common as TextareaHTMLAttributes<HTMLTextAreaElement>)} rows={rows} onChange={(e) => onChange(e.target.value)} />
      ) : (
        <input {...(common as InputHTMLAttributes<HTMLInputElement>)} onChange={(e) => onChange(e.target.value)} inputMode={inputMode} />
      )}
      {hint ? <p id={hintId} className="field__hint">{hint}</p> : null}
      {error ? <p id={errId} className="field__error" role="alert">{error}</p> : null}
    </div>
  );
}

export interface SelectOption {
  value: string;
  label: string;
  disabled?: boolean;
}

export function SelectField({
  label,
  value,
  onChange,
  options,
  hint,
  disabled,
  id,
  ariaLabel,
  inline,
}: {
  label?: string;
  value: string;
  onChange: (value: string) => void;
  options: SelectOption[];
  hint?: string;
  disabled?: boolean;
  id?: string;
  ariaLabel?: string;
  inline?: boolean;
}) {
  const autoId = useId();
  const fieldId = id ?? autoId;
  return (
    <div className={cx('field', 'field--select', inline && 'field--inline')}>
      {label ? <label htmlFor={fieldId} className="field__label">{label}</label> : null}
      <div className="select-wrap">
        <select
          id={fieldId}
          className="select-input"
          value={value}
          onChange={(e) => onChange(e.target.value)}
          disabled={disabled}
          aria-label={ariaLabel ?? label}
        >
          {options.map((opt) => (
            <option key={opt.value} value={opt.value} disabled={opt.disabled}>
              {opt.label}
            </option>
          ))}
        </select>
        <ChevronDown size={14} className="select-wrap__icon" aria-hidden="true" />
      </div>
      {hint ? <p className="field__hint">{hint}</p> : null}
    </div>
  );
}

export function SegmentedControl({
  options,
  value,
  onChange,
  ariaLabel,
  size = 'md',
}: {
  options: { value: string; label: string; title?: string; count?: number }[];
  value: string;
  onChange: (value: string) => void;
  ariaLabel: string;
  size?: 'sm' | 'md';
}) {
  return (
    <div className={cx('segmented', `segmented--${size}`)} role="group" aria-label={ariaLabel}>
      {options.map((opt) => (
        <button
          key={opt.value}
          type="button"
          className={cx('segmented__item', value === opt.value && 'is-active')}
          aria-pressed={value === opt.value}
          title={opt.title}
          onClick={() => onChange(opt.value)}
        >
          {opt.label}
          {typeof opt.count === 'number' ? <span className="segmented__count">{opt.count}</span> : null}
        </button>
      ))}
    </div>
  );
}

export function CheckLine({
  checked,
  onChange,
  children,
  disabled,
}: {
  checked: boolean;
  onChange: (checked: boolean) => void;
  children: ReactNode;
  disabled?: boolean;
}) {
  return (
    <label className={cx('check-line', disabled && 'is-disabled')}>
      <input type="checkbox" checked={checked} onChange={(e) => onChange(e.target.checked)} disabled={disabled} />
      <span className="check-line__box" aria-hidden="true">
        <Check size={11} />
      </span>
      <span className="check-line__text">{children}</span>
    </label>
  );
}

/* ------------------------------ Modal ------------------------------ */

export function Modal({
  open,
  onClose,
  title,
  eyebrow,
  children,
  footer,
  size = 'md',
  className,
  hideClose,
}: {
  open: boolean;
  onClose: () => void;
  title: ReactNode;
  eyebrow?: ReactNode;
  children: ReactNode;
  footer?: ReactNode;
  size?: 'sm' | 'md' | 'lg';
  className?: string;
  hideClose?: boolean;
}) {
  const titleId = useId();
  const panelRef = useRef<HTMLDivElement | null>(null);
  useBodyScrollLock(open);

  useEffect(() => {
    if (!open) return;
    const previousActive = document.activeElement as HTMLElement | null;
    const panel = panelRef.current;
    const focusables = () => Array.from(panel?.querySelectorAll<HTMLElement>('button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])') ?? []).filter((el) => el.offsetParent !== null);
    window.setTimeout(() => {
      const items = focusables();
      const target = panel?.querySelector<HTMLElement>('[data-autofocus]') ?? items[0] ?? panel;
      target?.focus?.();
    }, 30);
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.stopPropagation();
        onClose();
      }
      if (e.key === 'Tab') {
        const items = focusables();
        if (!items.length) return;
        const first = items[0];
        const last = items[items.length - 1];
        if (e.shiftKey && document.activeElement === first) {
          e.preventDefault();
          last.focus();
        } else if (!e.shiftKey && document.activeElement === last) {
          e.preventDefault();
          first.focus();
        }
      }
    };
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('keydown', onKey);
      previousActive?.focus?.();
    };
  }, [open, onClose]);

  if (!open) return null;

  return createPortal(
    <div className="modal-backdrop" onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}>
      <div
        ref={panelRef}
        className={cx('modal', `modal--${size}`, className)}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        tabIndex={-1}
      >
        <header className="modal__head">
          <div>
            {eyebrow ? <p className="kicker modal__eyebrow">{eyebrow}</p> : null}
            <h2 id={titleId} className="modal__title">{title}</h2>
          </div>
          {!hideClose ? (
            <IconButton label="关闭对话框" onClick={onClose} variant="ghost" size="sm">
              <X size={17} aria-hidden="true" />
            </IconButton>
          ) : null}
        </header>
        <div className="modal__body">{children}</div>
        {footer ? <footer className="modal__foot">{footer}</footer> : null}
      </div>
    </div>,
    document.body,
  );
}

export function ConfirmDialog({
  open,
  onClose,
  onConfirm,
  title,
  description,
  confirmLabel = '确认',
  cancelLabel = '取消',
  tone = 'default',
  loading = false,
  children,
}: {
  open: boolean;
  onClose: () => void;
  onConfirm: () => void;
  title: string;
  description?: ReactNode;
  confirmLabel?: string;
  cancelLabel?: string;
  tone?: 'default' | 'danger' | 'primary';
  loading?: boolean;
  children?: ReactNode;
}) {
  return (
    <Modal
      open={open}
      onClose={loading ? () => undefined : onClose}
      title={title}
      eyebrow="请确认"
      size="sm"
      footer={
        <>
          <Button variant="ghost" onClick={onClose} disabled={loading}>{cancelLabel}</Button>
          <Button variant={tone === 'danger' ? 'danger' : 'primary'} onClick={onConfirm} loading={loading}>
            {confirmLabel}
          </Button>
        </>
      }
    >
      {description ? <div className="confirm__desc">{description}</div> : null}
      {children}
    </Modal>
  );
}
