import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';

const root = new URL('../../', import.meta.url);
const read = (path) => readFile(new URL(path, root), 'utf8');

// 新工作树里 `.venv` 只在验收入口同步依赖之后才会出现，自动调用方直接写这条
// 解释器路径会立刻退出 1，所以它只允许出现在入口脚本自己的实现里。
const worktreeInterpreter = /\.venv[\\/]Scripts[\\/]python(?:\.exe)?/i;

test('acceptance entry syncs uv, then runs the Node suite and pytest behind one exit code', async () => {
  const script = await read('scripts/run-acceptance.ps1');
  assert.match(script, /Split-Path -Parent \$PSScriptRoot/);
  assert.ok(script.includes('uv sync --locked'));
  assert.ok(script.includes('node --test tests/web-ui tests/test_chat_modules.mjs tests/test_operation_model.mjs'));
  assert.ok(script.includes('uv run --no-sync python -m pytest -q -ra'));
  assert.match(script, /Write-Host "==> \$Name"/);
  assert.match(script, /exit \$code/);
  assert.match(script, /Acceptance regression passed\./);
  assert.doesNotMatch(script, worktreeInterpreter);
});

// 本用例只静态核对仓库内可提交的调用方：README 与 GitHub Actions。
// 本地工作流保存的阶段测试命令（stageTestCommand / test）属于运行时配置，
// 不在仓库内，无法由本用例断言；它必须由工作流维护方配置成
// `powershell -NoProfile -ExecutionPolicy Bypass -File scripts/run-acceptance.ps1`。
test('repository README and GitHub Actions call the entry instead of a pre-built worktree interpreter', async () => {
  for (const file of ['README.md', '.github/workflows/ci.yml']) {
    const text = await read(file);
    assert.match(text, /run-acceptance\.ps1/, `${file} 应调用统一验收入口`);
    assert.doesNotMatch(text, worktreeInterpreter, `${file} 不应直接执行工作树解释器`);
  }
});

test('CI acceptance job starts from a fresh Windows checkout and runs the same script', async () => {
  const ci = await read('.github/workflows/ci.yml');
  assert.match(ci, /^  acceptance:\s*$/m);
  assert.match(ci, /runs-on: windows-latest/);
  assert.match(ci, /shell: pwsh[\s\S]*run-acceptance\.ps1/);
});
