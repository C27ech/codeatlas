import { useEffect, useMemo, useRef, type ReactNode } from 'react';
import { FileCode2, Lock } from 'lucide-react';
import type { SourceFile } from '../types';
import { langLabel, shortHash, strengthMeta, type Tone } from '../lib/format';
import { cx } from './ui';

export interface CodeMarker {
  id: string;
  line: number;
  kind: string;
  strength?: string;
  label?: string;
  tone?: Tone;
}

interface CodeViewerProps {
  file: SourceFile | null;
  highlightLines?: number[];
  activeLine?: number | null;
  focusSpan?: { start_line?: number | null; end_line?: number | null; address_hex?: string | null } | null;
  markers?: CodeMarker[];
  onMarkerClick?: (marker: CodeMarker) => void;
  maxHeight?: number | string;
  showHeader?: boolean;
  headerRight?: ReactNode;
  emptyText?: string;
  scrollToLine?: number | null;
  footerNote?: string;
}

const PY_C_KEYWORDS = new Set([
  'def', 'return', 'if', 'else', 'elif', 'for', 'in', 'while', 'class', 'import', 'from', 'as', 'True', 'False', 'None', 'and', 'or', 'not', 'pass', 'break', 'continue', 'lambda',
  'unsigned', 'static', 'void', 'int', 'const', 'typedef', 'struct', 'char', 'long', 'short', '_Bool', 'signed', 'float', 'double',
]);

function highlightLine(line: string, language?: string | null): ReactNode {
  if (!line) return '\u200b';
  const lang = (language ?? '').toLowerCase();
  if (lang === 'assembly' || lang === 'text' || language === 'ir') {
    const asmRe = /(;.*$)|(^[._A-Za-z][\w.$]*:)|\b(0x[0-9a-fA-F]+|\b\d+\b)|(\b(?:mov|add|sub|mul|lea|leal|leaq|lsl|lsls|asr|cmp|csel|br|blr|bl|b|ret|jmp|jmpq|call|callq|push|pop|adrp|stp|ldp|str|ldr|sxtw|uxtw|b\.\w+|b\.ne)\b)/;
    const parts: ReactNode[] = [];
    let match: RegExpExecArray | null;
    const re = new RegExp(asmRe.source, 'g');
    let last = 0;
    let key = 0;
    while ((match = re.exec(line)) !== null) {
      if (match.index > last) parts.push(line.slice(last, match.index));
      const cls = match[1] ? 'tok-comment' : match[2] ? 'tok-label' : match[3] ? 'tok-num' : 'tok-key';
      parts.push(<span key={key++} className={cls}>{match[0]}</span>);
      last = match.index + match[0].length;
      if (match[0].length === 0) re.lastIndex += 1;
    }
    if (last < line.length) parts.push(line.slice(last));
    return parts;
  }
  // Python / C：轻量词法着色，不改变原文
  const re = /(#.*$|\/\/.*$)|("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')|(\b\d+(?:\.\d+)?u?\b)|(\b[A-Za-z_]\w*\b)/g;
  const parts: ReactNode[] = [];
  let match: RegExpExecArray | null;
  let last = 0;
  let key = 0;
  while ((match = re.exec(line)) !== null) {
    if (match.index > last) parts.push(line.slice(last, match.index));
    let cls = '';
    if (match[1]) cls = 'tok-comment';
    else if (match[2]) cls = 'tok-string';
    else if (match[3]) cls = 'tok-num';
    else if (match[4]) {
      const word = match[4];
      const after = line.slice(match.index + word.length);
      if (PY_C_KEYWORDS.has(word)) cls = 'tok-key';
      else if (/^\s*\(/.test(after) && !PY_C_KEYWORDS.has(word)) cls = 'tok-fn';
      else if (/^\s*:/.test(after) && lang === 'python') cls = 'tok-key';
    }
    parts.push(cls ? <span key={key++} className={cls}>{match[0]}</span> : match[0]);
    last = match.index + match[0].length;
  }
  if (last < line.length) parts.push(line.slice(last));
  return parts;
}

const MARKER_ORDER: Record<string, number> = { proved: 4, conditional: 3, observed: 3, candidate: 2, unknown: 1, conflict: 5 };

function markerTone(marker: CodeMarker): string {
  if (marker.tone) return marker.tone;
  if (marker.kind === 'read') return 'proved';
  if (marker.kind === 'write') return 'conditional';
  if (marker.kind === 'call') return 'cobalt';
  if (marker.kind === 'transfer' || marker.kind === 'select') return 'conditional';
  return strengthMeta(marker.strength).tone;
}

export function CodeViewer({
  file,
  highlightLines,
  activeLine,
  focusSpan,
  markers,
  onMarkerClick,
  maxHeight = 460,
  showHeader = true,
  headerRight,
  emptyText = '该文件在当前快照中没有可显示的原文。',
  scrollToLine,
  footerNote,
}: CodeViewerProps) {
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const rowRefs = useRef(new Map<number, HTMLDivElement>());

  const lines = useMemo(() => {
    if (!file?.content) return [];
    const arr = file.content.replace(/\r\n/g, '\n').split('\n');
    if (arr.length > 1 && arr[arr.length - 1] === '') arr.pop();
    return arr;
  }, [file?.content]);

  const markersByLine = useMemo(() => {
    const map = new Map<number, CodeMarker[]>();
    for (const m of markers ?? []) {
      if (!Number.isFinite(m.line)) continue;
      const list = map.get(m.line) ?? [];
      list.push(m);
      map.set(m.line, list);
    }
    for (const list of map.values()) list.sort((a, b) => (MARKER_ORDER[String(a.strength)] ?? 0) - (MARKER_ORDER[String(b.strength)] ?? 0));
    return map;
  }, [markers]);

  const hitSet = useMemo(() => new Set(highlightLines ?? []), [highlightLines]);

  const targetLine = scrollToLine ?? activeLine ?? (highlightLines && highlightLines.length ? highlightLines[0] : null);

  useEffect(() => {
    if (targetLine == null || !scrollRef.current) return;
    const container = scrollRef.current;
    const row = rowRefs.current.get(targetLine);
    if (!row) return;
    const timer = window.setTimeout(() => {
      const top = row.offsetTop - container.clientHeight / 2 + row.clientHeight / 2;
      container.scrollTo({ top: Math.max(0, top), behavior: 'smooth' });
    }, 60);
    return () => window.clearTimeout(timer);
  }, [targetLine, file?.id]);

  if (!file) {
    return (
      <div className="code-frame code-frame--empty">
        <div className="code-frame__empty-inner">
          <FileCode2 size={22} aria-hidden="true" />
          <p>{emptyText}</p>
        </div>
      </div>
    );
  }

  if (!lines.length) {
    return (
      <div className="code-frame code-frame--empty">
        <div className="code-frame__empty-inner">
          <FileCode2 size={22} aria-hidden="true" />
          <p>{emptyText}</p>
          <p className="code-frame__empty-sub">位置：<span className="mono">{file.path}</span> · {langLabel(file.language)}</p>
        </div>
      </div>
    );
  }

  const spanStart = focusSpan?.start_line ?? null;
  const spanEnd = focusSpan?.end_line ?? spanStart;
  const hasCandidates = Boolean(file.build_ids && file.build_ids.length > 0);

  return (
    <div className="code-frame">
      {showHeader ? (
        <div className="code-frame__bar">
          <div className="code-frame__file">
            <span className="code-frame__dot" aria-hidden="true" />
            <span className="mono code-frame__path">{file.path}</span>
          </div>
          <div className="code-frame__meta">
            <span className="tag">{langLabel(file.language)}</span>
            <span className="code-frame__lines mono">{lines.length} 行</span>
            {file.hash ? <span className="code-frame__hash mono" title={`文件哈希 ${file.hash}`}>{shortHash(file.hash, 10)}</span> : null}
            <span className="code-frame__readonly"><Lock size={11} aria-hidden="true" /> 阅读视图</span>
            {headerRight}
          </div>
        </div>
      ) : null}
      <div className="code-scroll" ref={scrollRef} style={{ maxHeight }} tabIndex={0} aria-label={`${file.path} 只读代码视图，可滚动；行号对应原始文件`}>
        <div className="code-body" role="presentation">
          {lines.map((line, idx) => {
            const no = idx + 1;
            const lineMarkers = markersByLine.get(no) ?? [];
            const isActive = activeLine === no;
            const isHit = hitSet.has(no);
            const inSpan = spanStart != null && spanEnd != null && no >= spanStart && no <= spanEnd;
            return (
              <div
                key={no}
                ref={(el) => {
                  if (el) rowRefs.current.set(no, el);
                  else rowRefs.current.delete(no);
                }}
                className={cx(
                  'code-line',
                  isActive && 'is-active',
                  isHit && 'is-hit',
                  inSpan && 'is-span',
                )}
                data-line={no}
              >
                <span className="code-line__no mono" aria-hidden="true">{no}</span>
                <span className="code-line__rail">
                  {lineMarkers.map((m, i) => (
                    <button
                      key={`${m.id}-${i}`}
                      type="button"
                      className={cx('code-marker', `code-marker--${markerTone(m)}`)}
                      title={`L${no} · ${m.label ?? m.kind}${m.strength ? ` · ${strengthMeta(m.strength).label}` : ''}`}
                      aria-label={`第 ${no} 行操作点：${m.label ?? m.kind}（${strengthMeta(m.strength).label}）。点击查看证据`}
                      onClick={(e) => {
                        e.stopPropagation();
                        onMarkerClick?.(m);
                      }}
                    >
                      <span aria-hidden="true" />
                    </button>
                  ))}
                </span>
                <code className="code-line__code">
                  {highlightLine(line, file.language)}
                  {isActive || isHit ? <span className="code-line__hit-flag" aria-hidden="true" /> : null}
                </code>
              </div>
            );
          })}
        </div>
      </div>
      <div className="code-frame__foot">
        <span className="code-frame__foot-note">
          {footerNote ?? '阅读视图保留原文与行号；标记表示依据 / 操作类型，不修改源码。'}
        </span>
        {hasCandidates ? <span className="code-frame__foot-note mono">builds: {(file.build_ids ?? []).join(' · ')}</span> : null}
        <span className="code-frame__foot-note code-frame__foot-note--end">
          {isFinite(Number(maxHeight)) ? `${lines.length} 行 · 只读` : ''}
        </span>
      </div>
    </div>
  );
}

/** 行内标记的图例（Explorer 用）。 */
export function CodeMarkerLegend() {
  return (
    <div className="marker-legend" aria-label="代码行标记图例">
      <span><i className="marker-dot marker-dot--cobalt" aria-hidden="true" /> 调用</span>
      <span><i className="marker-dot marker-dot--conditional" aria-hidden="true" /> 写入 / 条件操作</span>
      <span><i className="marker-dot marker-dot--proved" aria-hidden="true" /> 读取</span>
      <span><i className="marker-dot marker-dot--unknown" aria-hidden="true" /> 未闭合调用</span>
    </div>
  );
}
