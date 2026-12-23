import { useEffect, useId, useMemo, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { ArrowRight, CornerDownLeft, FileCode2, Search, Sparkles } from 'lucide-react';
import { useApp } from '../state/AppContext';
import { NAV_ITEMS, QUICK_QUESTIONS } from '../lib/nav';
import { kindLabel, shortPath } from '../lib/format';
import { Modal, Kbd } from './ui';

interface PaletteItem {
  id: string;
  group: string;
  title: string;
  meta?: string;
  icon?: React.ReactNode;
  to: string;
  keywords?: string;
}

function buildItems(query: string, view: ReturnType<typeof useApp>['view']): PaletteItem[] {
  const q = query.trim();
  const ql = q.toLowerCase();
  const items: PaletteItem[] = [];
  if (q) {
    items.push({
      id: 'ask', group: '检索', title: `在检索中提问：“${q}”`, meta: '返回分层结果、证据与缺口；可附入口 / 构建 / 强度过滤',
      icon: <Search size={15} aria-hidden="true" />, to: `/search?q=${encodeURIComponent(q)}`, keywords: q,
    });
  }
  const pages = NAV_ITEMS.filter((n) => !ql || `${n.label} ${n.en} ${n.keywords}`.toLowerCase().includes(ql));
  for (const n of pages) {
    items.push({ id: `page:${n.to}`, group: '页面', title: `${n.index} · ${n.label}`, meta: n.blurb, icon: n.icon, to: n.to });
  }
  if (!q) {
    for (const question of QUICK_QUESTIONS) {
      items.push({ id: `q:${question.q}`, group: '快捷问题', title: question.label, meta: question.note, icon: <Sparkles size={14} aria-hidden="true" />, to: `/search?q=${encodeURIComponent(question.q)}`, keywords: question.q });
    }
  }
  if (view?.snapshot) {
    const entities = view.snapshot.entities ?? [];
    const matched = entities
      .filter((e) => !['file', 'directory', 'type'].includes(e.kind))
      .filter((e) => {
        if (!ql) return Boolean(e.is_entry_candidate);
        const eff = view.snapshot?.effective_labels?.entities?.[e.id];
        const hay = `${e.name} ${e.qualified_name ?? ''} ${e.path ?? ''} ${e.summary ?? ''} ${e.owner_type ?? ''} ${eff?.display_name ?? ''} ${eff?.display_name_zh ?? ''} ${(eff?.aliases ?? []).join(' ')}`.toLowerCase();
        return hay.includes(ql);
      })
      .sort((a, b) => Number(Boolean(b.is_entry_candidate)) - Number(Boolean(a.is_entry_candidate)))
      .slice(0, q ? 8 : 6);
    for (const e of matched) {
      const eff = view.snapshot?.effective_labels?.entities?.[e.id];
      const candidate = eff?.display_name ? `候选 ${eff.display_name} · 原名 ${e.name}` : e.name;
      items.push({
        id: `entity:${e.id}`, group: '实体', title: e.kind === 'field' ? `${e.owner_type ?? ''}.${e.name}` : candidate,
        meta: `${kindLabel(e.kind)} · ${shortPath(e.path, 36)}${e.build_id ? ` · ${e.build_id}` : ''}${eff?.display_name ? ` · 候选 ${eff.display_name}` : ''}`,
        icon: <FileCode2 size={14} aria-hidden="true" />, to: `/explorer?focus=${encodeURIComponent(e.id)}`, keywords: e.name,
      });
    }
    if (q) {
      const files = (view.snapshot.files ?? []).filter((f) => f.path.toLowerCase().includes(ql)).slice(0, 4);
      for (const f of files) {
        items.push({ id: `file:${f.id}`, group: '文件', title: f.path, meta: `${f.language ?? '文本'} · ${f.lines ?? '?'} 行`, icon: <FileCode2 size={14} aria-hidden="true" />, to: `/explorer?file=${encodeURIComponent(f.path)}` });
      }
    }
  }
  return items;
}

export function CommandPalette({ open, onClose }: { open: boolean; onClose: () => void }) {
  const { view } = useApp();
  const navigate = useNavigate();
  const [query, setQuery] = useState('');
  const [active, setActive] = useState(0);
  const listRef = useRef<HTMLDivElement | null>(null);
  const inputId = useId();
  const listId = useId();

  useEffect(() => {
    if (open) {
      setQuery('');
      setActive(0);
    }
  }, [open]);

  const items = useMemo(() => buildItems(query, view), [query, view]);
  useEffect(() => {
    setActive(0);
  }, [query]);

  useEffect(() => {
    const el = listRef.current?.querySelector<HTMLElement>(`[data-palette-index="${active}"]`);
    el?.scrollIntoView({ block: 'nearest' });
  }, [active]);

  const go = (item: PaletteItem | undefined) => {
    if (!item) return;
    onClose();
    navigate(item.to);
  };

  const groups = useMemo(() => {
    const order: string[] = [];
    const map = new Map<string, { item: PaletteItem; index: number }[]>();
    items.forEach((item, index) => {
      if (!map.has(item.group)) {
        order.push(item.group);
        map.set(item.group, []);
      }
      map.get(item.group)!.push({ item, index });
    });
    return order.map((name) => ({ name, rows: map.get(name)! }));
  }, [items]);

  const onKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      setActive((a) => (items.length ? (a + 1) % items.length : 0));
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      setActive((a) => (items.length ? (a - 1 + items.length) % items.length : 0));
    } else if (e.key === 'Enter') {
      e.preventDefault();
      go(items[active]);
    }
  };

  return (
    <Modal open={open} onClose={onClose} title="命令面板" eyebrow="跳转与检索 · ⌘K" size="lg" className="palette-modal" hideClose>
      <div className="palette" onKeyDown={onKeyDown}>
        <div className="palette__input-row">
          <Search size={19} aria-hidden="true" className="palette__search-icon" />
          <input
            id={inputId}
            data-autofocus
            className="palette__input"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="输入问题、函数名、字段名或文件名…"
            role="combobox"
            aria-expanded="true"
            aria-controls={listId}
            aria-autocomplete="list"
            aria-activedescendant={items[active] ? `palette-opt-${active}` : undefined}
            autoComplete="off"
            spellCheck={false}
          />
          <Kbd>esc</Kbd>
        </div>
        <div className="palette__list" id={listId} role="listbox" aria-label="跳转选项" ref={listRef}>
          {items.length === 0 ? (
            <p className="palette__none">没有匹配的页面或实体。按 Enter 直接在检索页提问。</p>
          ) : (
            groups.map((group) => (
              <div key={group.name} className="palette__group" role="group" aria-label={group.name}>
                <p className="palette__group-title">{group.name}</p>
                {group.rows.map(({ item, index }) => (
                  <div
                    key={item.id}
                    id={`palette-opt-${index}`}
                    data-palette-index={index}
                    role="option"
                    aria-selected={index === active}
                    className={`palette__item${index === active ? ' is-active' : ''}`}
                    onMouseEnter={() => setActive(index)}
                    onMouseDown={(e) => e.preventDefault()}
                    onClick={() => go(item)}
                  >
                    <span className="palette__item-icon" aria-hidden="true">{item.icon ?? <ArrowRight size={14} />}</span>
                    <span className="palette__item-main">
                      <span className="palette__item-title">{item.title}</span>
                      {item.meta ? <span className="palette__item-meta">{item.meta}</span> : null}
                    </span>
                    {index === active ? <CornerDownLeft size={14} aria-hidden="true" className="palette__enter-hint" /> : null}
                  </div>
                ))}
              </div>
            ))
          )}
        </div>
        <div className="palette__foot">
          <span><Kbd>↑</Kbd><Kbd>↓</Kbd> 选择</span>
          <span><Kbd>↵</Kbd> 打开</span>
          <span><Kbd>esc</Kbd> 关闭</span>
          <span className="palette__foot-note">候选名只用于召回；真实数据来自当前快照。</span>
        </div>
      </div>
    </Modal>
  );
}
