/**
 * 构建环境修正：DSH 运行时 Node 启用 hardened runtime，无法 dlopen
 * 采用 ad-hoc 签名的 rollup 原生二进制（Team ID 不匹配）。
 * 若 @rollup/wasm-node 可用，则把 vite 解析的 rollup 指向 WASM 版本；
 * 原生 rollup 正常的环境会跳过此步骤（wasm 版构建产物与原生一致）。
 */
import { existsSync, readdirSync, realpathSync, rmSync, symlinkSync, lstatSync } from 'node:fs';
import { dirname, join, relative, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const pnpmDir = join(root, 'node_modules', '.pnpm');
if (!existsSync(pnpmDir)) process.exit(0);

const entries = readdirSync(pnpmDir);
const wasmEntry = entries.find((e) => e.startsWith('@rollup+wasm-node@'));
const wasmDir = wasmEntry ? join(pnpmDir, wasmEntry, 'node_modules', '@rollup', 'wasm-node') : null;

if (!wasmDir || !existsSync(wasmDir)) {
  // 没有 wasm rollup 时保持原生解析，正常 Node 环境可以构建
  process.exit(0);
}

let patched = 0;
for (const entry of entries) {
  if (!entry.startsWith('vite@')) continue;
  const linkPath = join(pnpmDir, entry, 'node_modules', 'rollup');
  try {
    if (!existsSync(linkPath) && !lstatSync(linkPath, { throwIfNoEntry: false })) continue;
    let current = '';
    try { current = realpathSync(linkPath); } catch { current = ''; }
    if (current === realpathSync(wasmDir)) continue;
    rmSync(linkPath, { recursive: true, force: true });
    symlinkSync(relative(dirname(linkPath), wasmDir), linkPath, 'dir');
    patched += 1;
  } catch (err) {
    console.warn('[prepare-build] skip', linkPath, err instanceof Error ? err.message : err);
  }
}
if (patched) console.log(`[prepare-build] 已将 ${patched} 处 vite rollup 解析指向 @rollup/wasm-node（兼容 hardened Node 运行时）`);
